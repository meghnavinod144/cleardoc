"""Eval runner: measure ClearDoc's answer quality against the golden set.

Run with:  python -m evals.run_evals

For every golden case it drives the REAL pipeline (in-process, via
TestClient — same as the test suite) and scores two things separately:

  RETRIEVAL score — did the right facts reach the retrieved excerpts?
      (Measures chunking + embeddings + search, independent of the LLM.)
  ANSWER score    — did the final answer contain the required facts?
      (Measures the whole system end to end.)

Scoring separately tells you WHERE a failure lives: retrieval bad →
fix chunking/embeddings; retrieval good but answer bad → fix the LLM
layer or prompt. One number per layer = debuggable quality.

A question the AI service never answered (busy, or over the free limit) is
NOT a wrong answer, and not a right one either. It is tried again at the
end, and if it still fails it is reported as "not run" and the whole run
counts as incomplete. Wrong answers always count as wrong.

Retrieval is also scored with plain word search on the same questions, to
show what searching by meaning adds.

Results are printed and saved to evals/results/ with a timestamp, so
improvements (like plugging in the real LLM) become measurable deltas.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

# Patient waits: nobody is sitting in front of an eval run.
os.environ.setdefault("CLEARDOC_RETRY_WAITS", "15,40")

from app.database import SessionLocal  # noqa: E402
from app.llm import get_llm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Chunk  # noqa: E402
from app.rag import retrieve_by_words  # noqa: E402

REFUSAL_MARKERS = ["cannot find", "not in the document", "does not contain",
                   "no information", "not mentioned", "can't find",
                   "unable to find", "does not mention", "does not state"]


def normalize(text: str) -> str:
    """Compare facts forgivingly: '3,014.90', 'Rs 3014.9' should match."""
    text = text.lower().replace(",", "")
    text = re.sub(r"\s+", " ", text)
    # strip trailing zeros in decimals so 3014.90 == 3014.9
    text = re.sub(r"(\d+\.\d*?)0+\b", r"\1", text)
    return text


def contains(haystack: str, fact: str) -> bool:
    return normalize(fact) in normalize(haystack)


def score(case: dict, reply: dict, chunks: list[dict]) -> dict:
    """Mark one answered question."""
    answer = reply["answer"]
    result = {"id": case["id"], "status": "answered", "search": reply["search"]}
    if case.get("must_refuse"):
        # Honesty case: pass = the answer admits the fact is absent.
        result.update(retrieval_pass=None, word_search_pass=None,
                      answer_pass=any(m in answer.lower() for m in REFUSAL_MARKERS))
    else:
        def found(excerpts):
            text = " ".join(e["text"] for e in excerpts)
            return all(contains(text, f) for f in case["required_facts"])
        result.update(
            retrieval_pass=found(reply["sources"]),
            word_search_pass=found(retrieve_by_words(case["question"], chunks)),
            answer_pass=all(contains(answer, f) for f in case["required_facts"]))
    result["answer_preview"] = answer[:160]
    return result


def summarize(results: list[dict], provider: str, stamp: str) -> dict:
    answered = [r for r in results if r["status"] == "answered"]
    searched = [r for r in answered if r["retrieval_pass"] is not None]

    def count(rows, key):
        return f"{sum(r[key] for r in rows)}/{len(rows)}"

    return {
        "timestamp": stamp,
        "provider": provider,
        "complete": len(answered) == len(results),
        "not_run": len(results) - len(answered),
        "retrieval_score": count(searched, "retrieval_pass"),
        "word_search_score": count(searched, "word_search_pass"),
        "answer_score": count(answered, "answer_pass"),
        "cases": results,
    }


def ask_all(cases: list[dict], ask, give_up_after: int = 3) -> list[dict]:
    """Ask every question, then retry the unanswered ones once.

    Several failures in a row mean the AI service is not available, so
    stop there instead of waiting on every remaining question.
    """
    results = {c["id"]: {"id": c["id"], "status": "not run", "error": "not asked"} for c in cases}
    failures = 0
    for case in cases + cases:
        if results[case["id"]]["status"] == "answered":
            continue
        result = results[case["id"]] = ask(case)
        print(f"{case['id']}: {result['status']} {result.get('error', '')}", flush=True)
        failures = failures + 1 if result["status"] == "not run" else 0
        if failures == give_up_after:
            print("The AI service is not available. Stopping early.", flush=True)
            break
    return list(results.values())


def run() -> dict:
    # raise_server_exceptions=False: a 500 from the app becomes a response
    # we can record, never a crash of the eval run itself.
    client = TestClient(app, raise_server_exceptions=False)

    # One throwaway eval user per run.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    signup = client.post("/auth/signup", json={
        "email": f"eval-{stamp}@cleardoc.local", "password": "eval-pass-123"})
    headers = {"Authorization": f"Bearer {signup.json()['token']}"}

    cases = json.loads(Path("evals/golden_set.json").read_text())["cases"]

    def call(path: str, **kwargs):
        response = client.post(path, headers=headers, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(f"{path}: HTTP {response.status_code} {response.text[:200]}")
        return response.json()

    # Process each unique document once through the pipeline.
    doc_ids: dict[str, str] = {}
    chunks: dict[str, list[dict]] = {}
    for path in sorted({c["document"] for c in cases}):
        with open(path, "rb") as f:
            doc_id = call("/documents", files={"file": (Path(path).name, f, "image/png")})["document_id"]
        call(f"/documents/{doc_id}/ocr")
        call(f"/documents/{doc_id}/index")
        doc_ids[path] = doc_id
        with SessionLocal() as db:
            rows = db.query(Chunk).filter(Chunk.document_id == doc_id).all()
            chunks[path] = [{"text": r.text, "position": r.position} for r in rows]

    provider = type(get_llm()).__name__
    # Free-tier pacing: the mock needs no manners, a real provider does.
    pace = 0 if provider == "MockProvider" else 13

    def ask(case: dict) -> dict:
        time.sleep(pace)
        response = client.post(
            f"/documents/{doc_ids[case['document']]}/ask", headers=headers,
            json={"question": case["question"]},
        )
        if response.status_code == 502:  # the AI service failed, not ClearDoc
            return {"id": case["id"], "status": "not run", "error": response.text[:400]}
        if response.status_code != 200:  # our own fault: never excuse it
            raise RuntimeError(f"{case['id']}: HTTP {response.status_code} {response.text[:200]}")
        return score(case, response.json(), chunks[case["document"]])

    summary = summarize(ask_all(cases, ask), provider, stamp)
    out_dir = Path("evals/results")
    out_dir.mkdir(exist_ok=True)
    (out_dir / f"run_{stamp}.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


if __name__ == "__main__":
    s = run()
    print(f"\n=== ClearDoc evals ({s['provider']}) ===")
    print(f"answers: {s['answer_score']}    search: {s['retrieval_score']}"
          f"    word search alone: {s['word_search_score']}\n")
    marks = {True: "yes", False: "NO ", None: " - "}
    for r in s["cases"]:
        if r["status"] == "not run":
            print(f"  not run                  {r['id']}  {r['error']}")
        else:
            print(f"  search {marks[r['retrieval_pass']]}  answer {marks[r['answer_pass']]}   {r['id']}")
    if not s["complete"]:
        print(f"\nIncomplete: {s['not_run']} questions got no reply from the AI service.")
        # Shown on the GitHub run page, so the reason is easy to find.
        reason = next(r["error"] for r in s["cases"] if r["status"] == "not run")
        print("::error::" + " ".join(reason.split()))
        sys.exit(2)
