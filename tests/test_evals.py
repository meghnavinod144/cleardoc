"""The eval runner must be honest about what it measured."""

from evals.run_evals import ask_all, score, summarize

CASE = {"id": "a", "question": "How many units?", "required_facts": ["412"]}
CHUNKS = [{"text": "Units Consumed 412 kWh", "position": 0}]


def reply(answer, text="Units Consumed 412 kWh"):
    return {"answer": answer, "search": "meaning", "sources": [{"text": text}]}


def test_wrong_answer_counts_as_wrong():
    result = score(CASE, reply("You used 500 units."), CHUNKS)
    assert result["retrieval_pass"] is True
    assert result["answer_pass"] is False


def test_made_up_answer_fails_the_honesty_case():
    case = {"id": "h", "question": "Bank account?", "required_facts": [], "must_refuse": True}
    assert score(case, reply("It is 12345."), CHUNKS)["answer_pass"] is False
    assert score(case, reply("I cannot find it in the document."), CHUNKS)["answer_pass"] is True


def test_unanswered_question_is_not_right_or_wrong():
    results = [score(CASE, reply("412 units"), CHUNKS),
               {"id": "b", "status": "not run", "error": "busy"}]
    summary = summarize(results, "GeminiProvider", "now")
    assert summary["answer_score"] == "1/1"
    assert summary["not_run"] == 1
    assert summary["complete"] is False


def test_gives_up_when_the_service_is_down():
    asked = []

    def ask(case):
        asked.append(case["id"])
        return {"id": case["id"], "status": "not run", "error": "busy"}

    results = ask_all([{"id": str(n)} for n in range(10)], ask)
    assert len(asked) == 3
    assert len(results) == 10
    assert all(r["status"] == "not run" for r in results)


def test_one_busy_moment_is_retried_at_the_end():
    asked = []

    def ask(case):
        asked.append(case["id"])
        ok = case["id"] != "b" or asked.count("b") == 2
        return {"id": case["id"], "status": "answered" if ok else "not run"}

    results = ask_all([{"id": "a"}, {"id": "b"}, {"id": "c"}], ask)
    assert asked == ["a", "b", "c", "b"]
    assert all(r["status"] == "answered" for r in results)
