"""Search and retry tests. No key and no network: the AI service is faked."""

import io
import json
import urllib.error

import pytest

from app import llm, rag

CHUNKS = ["Units Consumed 412 kWh", "TOTAL AMOUNT PAYABLE Rs 3,014.90", "Due Date 18-Oct-2026"]


class FakeGoogle:
    """Answers embedding calls: texts about power point one way, others another."""

    def __init__(self, failures=()):
        self.failures = list(failures)
        self.sent = []

    def __call__(self, request, timeout=None):
        if self.failures:
            code = self.failures.pop(0)
            code, text = code if isinstance(code, tuple) else (code, b"busy")
            raise urllib.error.HTTPError(request.full_url, code, "no", {}, io.BytesIO(text))
        texts = [r["content"]["parts"][0]["text"] for r in json.loads(request.data)["requests"]]
        self.sent += texts
        vectors = [[2.0, 0.0] if ("kWh" in t or "power" in t) else [0.0, 2.0] for t in texts]
        return io.BytesIO(json.dumps({"embeddings": [{"values": v} for v in vectors]}).encode())


@pytest.fixture
def google(monkeypatch):
    def use(**kwargs):
        fake = FakeGoogle(**kwargs)
        monkeypatch.setattr(llm.urllib.request, "urlopen", fake)
        return fake
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-tests")
    monkeypatch.setenv("CLEARDOC_RETRY_WAITS", "0,0")
    return use


def stored():
    name, vectors = rag.embed_chunks(CHUNKS)
    return [{"text": t, "position": i, "embedding": v, "embedder": name}
            for i, (t, v) in enumerate(zip(CHUNKS, vectors))]


def test_search_by_meaning_finds_an_answer_that_shares_no_words(google):
    fake = google()
    how, found = rag.retrieve("How much power did I use?", stored(), top_k=1)
    assert how == "meaning"
    assert found[0]["text"] == "Units Consumed 412 kWh"
    assert found[0]["score"] == 1.0
    assert fake.sent[0].startswith("title: none | text: ")
    assert fake.sent[-1].startswith("task: question answering | query: ")


def test_without_a_key_search_uses_words(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    how, found = rag.retrieve("What is the due date?", stored(), top_k=1)
    assert how == "words"
    assert found[0]["text"] == "Due Date 18-Oct-2026"


def test_a_failed_question_embedding_falls_back_to_words(google):
    google()
    chunks = stored()
    google(failures=[503, 503, 503])
    how, found = rag.retrieve("What is the due date?", chunks, top_k=1)
    assert how == "words"
    assert found[0]["text"] == "Due Date 18-Oct-2026"


def test_a_document_is_still_indexed_when_the_service_is_down(google):
    google(failures=[503, 503, 503])
    assert {c["embedder"] for c in stored()} == {"words"}


def test_vectors_from_different_embedders_are_never_compared(google):
    google()
    chunks = stored()
    chunks[0]["embedder"] = "words"
    assert rag.retrieve("What is the due date?", chunks)[0] == "words"


def test_busy_service_is_asked_again(google):
    google(failures=[429, 503])
    assert {c["embedder"] for c in stored()} == {"gemini-embedding-2/768"}


def test_a_used_up_daily_limit_is_not_asked_again(google):
    body = b'{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}'
    fake = google(failures=[(429, body), 429])
    with pytest.raises(llm.ProviderError, match="daily limit used up"):
        rag.get_embedder().embed_documents(["x"])
    assert fake.failures == [429]  # asked once only


def test_a_real_refusal_is_not_repeated(google):
    fake = google(failures=[403, 403])
    with pytest.raises(llm.ProviderError) as error:
        rag.get_embedder().embed_documents(["x"])
    assert error.value.code == 403
    assert fake.failures == [403]  # asked once only


def test_word_search_reads_malayalam():
    chunks = [{"text": "വാടക 12,000", "position": 0}, {"text": "കാലാവധി രണ്ടു മാസം", "position": 1}]
    assert rag.retrieve_by_words("വാടക എത്ര?", chunks, top_k=1)[0]["position"] == 0


def test_model_that_refuses_the_thinking_setting_is_asked_without_it(monkeypatch):
    sent = []

    def fake(url, payload, headers, timeout=60):
        sent.append(payload["generationConfig"])
        if "thinkingConfig" in payload["generationConfig"]:
            raise llm.ProviderError("HTTP 400: Request contains an invalid argument.", 400)
        return {"candidates": [{"content": {"parts": [{"text": "412 kWh"}]}}]}

    monkeypatch.setattr(llm, "post_json", fake)
    assert llm.GeminiProvider("test").complete("How many units?") == "412 kWh"
    assert len(sent) == 2
