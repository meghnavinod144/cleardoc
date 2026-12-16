"""The eval runner must be honest about what it measured."""

from evals.run_evals import score, summarize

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
