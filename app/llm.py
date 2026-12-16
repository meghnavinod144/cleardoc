"""The LLM layer — ClearDoc's rented brain, behind our own abstraction.

KEY DESIGN DECISION: no other file in this project is allowed to know
WHICH LLM provider we use. They all call `get_llm().complete(...)`.
Why? Providers change prices and models constantly; with this one-file
abstraction, switching Claude → GPT → Gemini means editing ONE class —
the rest of ClearDoc never notices. (Same trick as database.py.)

The API key is read from the environment (.env), NEVER written in code.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

# Busy or over the free limit: worth waiting and asking again.
BUSY = {429, 500, 502, 503, 504}


def retry_waits() -> list[float]:
    """Seconds to wait before each new try.

    A person waiting for an answer gets short waits. The eval runner sets
    CLEARDOC_RETRY_WAITS to longer ones, because it can afford patience.
    """
    raw = os.environ.get("CLEARDOC_RETRY_WAITS", "2,6")
    return [float(w) for w in raw.split(",") if w.strip()]


class ProviderError(RuntimeError):
    """The AI service could not do the work. `code` is its HTTP status,
    or None when the network failed."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def post_json(url: str, payload: dict, headers: dict, timeout: int = 60) -> dict:
    """POST JSON and read JSON back, waiting politely when the service is busy."""
    waits = retry_waits()
    for attempt in range(len(waits) + 1):
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={**headers, "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            body = error.read().decode(errors="replace")
            # Google names the limit that was hit. A daily one will not
            # clear in a minute, so waiting and asking again is pointless.
            used_up = error.code == 429 and "PerDay" in body
            reason = "daily limit used up" if used_up else body[:300]
            failure = ProviderError(f"HTTP {error.code}: {reason}", error.code)
            if used_up or error.code not in BUSY:
                raise failure from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            failure = ProviderError(f"network problem: {error}")
        if attempt < len(waits):
            time.sleep(waits[attempt])
    raise failure


class AnthropicProvider:
    """Talks to the real Claude API over HTTPS.

    One API call = one HTTPS POST to api.anthropic.com with:
      - our API key in a header (proves who is paying)
      - the prompt as JSON
    and the model's reply comes back as JSON. That's all an "LLM API" is.
    """

    API_URL = "https://api.anthropic.com/v1/messages"
    MODEL = "claude-haiku-4-5"  # small+cheap tier: extraction doesn't need the giant model

    def __init__(self, api_key: str):
        self.api_key = api_key

    def complete(self, prompt: str, max_tokens: int = 1024) -> str:
        payload = {
            "model": self.MODEL,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        body = post_json(self.API_URL, payload, {
            "x-api-key": self.api_key, "anthropic-version": "2023-06-01"})
        return body["content"][0]["text"]


class GeminiProvider:
    """Talks to Google's Gemini API — the free-tier brain.

    Same shape as AnthropicProvider: HTTPS POST, key in a header,
    prompt in, text out. Different provider, same socket.
    """

    API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

    def _discover_model(self) -> str:
        """Ask Google which models THIS key can use, pick a flash one.

        Model names change often; discovering beats hard-coding. A failure
        here also reveals key problems precisely (the list call's error)."""
        request = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": self.api_key},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.load(response)
        usable = [m["name"].split("/")[-1] for m in body.get("models", [])
                  if "generateContent" in m.get("supportedGenerationMethods", [])]
        preferred = [m for m in usable if "flash" in m
                     and not any(x in m for x in ("image", "live", "tts", "audio"))]
        if not (preferred or usable):
            raise RuntimeError("Key valid but no usable Gemini models listed.")
        return (preferred or usable)[0]

    def complete(self, prompt: str, max_tokens: int = 2048) -> str:
        def call(config: dict) -> dict:
            return post_json(
                self.API_URL.format(model=self.model),
                {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config},
                {"x-goog-api-key": self.api_key},
                timeout=120,  # free-tier requests can queue
            )

        # thinkingBudget 0 asks the model to answer directly instead of
        # "thinking" first: extraction and grounded Q&A don't need it.
        config = {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingBudget": 0}}
        try:
            body = call(config)
        except ProviderError as error:
            if error.code == 404:  # model unknown: find one this key can use
                self.model = self._discover_model()
                body = call(config)
            elif error.code == 400:  # some models refuse thinkingBudget 0
                body = call({"maxOutputTokens": max_tokens})
            else:
                raise

        # Tolerant reply parsing: thinking models may return several parts.
        parts = body["candidates"][0]["content"].get("parts", [])
        texts = [p["text"] for p in parts if "text" in p]
        if not texts:
            raise RuntimeError(f"Gemini returned no text: {json.dumps(body)[:200]}")
        return "\n".join(texts)


class MockProvider:
    """A PRETEND LLM for offline development — no API key, no cost.

    It only knows how to do one trick: find bill fields in OCR text with
    simple pattern matching. Good enough to build and test the pipeline's
    SHAPE; the real provider plugs in later with zero code changes.
    (This is also how automated tests will run without paying per test.)
    """

    def complete(self, prompt: str, max_tokens: int = 1024) -> str:
        # Crude Q&A mode: when the prompt is a RAG answer-prompt, reply by
        # pointing at the most relevant excerpt (a real LLM writes prose).
        if "DOCUMENT EXCERPTS:" in prompt and "QUESTION:" in prompt:
            excerpts_part = prompt.split("DOCUMENT EXCERPTS:")[1].split("QUESTION:")[0]
            first_excerpt = excerpts_part.strip().split("---")[0].strip()
            return (
                "Based on your document, the most relevant information is:\n"
                f"{first_excerpt}\n"
                "(MockProvider: plug in a real API key for a proper answer.)"
            )

        text = prompt  # extraction mode: the OCR text is embedded in the prompt

        def find(pattern):
            match = re.search(pattern, text)
            return match.group(1).strip() if match else None

        def number(value):
            return float(value.replace(",", "")) if value else None

        # Lab-report extraction (the prompt carries the module's instructions)
        if "medical lab report" in text:
            tests = []
            row = re.compile(
                r"^([A-Za-z][A-Za-z ()/-]+?)\s+([\d.]+)\s+(\S+)\s+Ref:\s*([\d.]+\s*-\s*[\d.]+)\s*(LOW|HIGH|NORMAL)?",
                re.MULTILINE,
            )
            for m in row.finditer(text):
                tests.append({
                    "name": m.group(1).strip(), "value": float(m.group(2)),
                    "unit": m.group(3), "reference_range": m.group(4).replace(" ", ""),
                    "flag": m.group(5),
                })
            fields = {
                "patient_name": find(r"Patient Name\s*:?\s+(.+)"),
                "report_date": find(r"Report Date\s*:?\s+(.+)"),
                "lab_name": find(r"^([A-Z][A-Za-z ]+LABORATOR\w*)"),
                "tests": tests,
            }
            return json.dumps(fields)

        # Utility-bill extraction
        fields = {
            "consumer_number": find(r"Consumer Number\s*:?\s*\n?\s*(\d+)"),
            "billing_period": find(r"Billing Period\s*:?\s+(.+)"),
            "due_date": find(r"Due Date\s*:?\s+(.+)"),
            "units_consumed_kwh": number(find(r"Units Consumed\s*:?\s+([\d,]+)")),
            "total_amount_rs": number(find(r"TOTAL AMOUNT PAYABLE\s*:?\s+Rs\s*([\d,.]+)")),
        }
        return json.dumps(fields)


def get_llm():
    """Factory: pick the provider based on configuration.

    Real key in the environment → real Claude. Otherwise → mock,
    so development never blocks on a key or a network.
    """
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_key:
        return AnthropicProvider(anthropic_key)
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        return GeminiProvider(gemini_key)
    return MockProvider()
