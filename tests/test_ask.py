import json

from lich.ask import ask, transcript
from lich.config import Settings
from lich.contract import Contract, Milestone
from lich.log import RunLog


def test_transcript_keeps_the_newest_records_within_the_limit():
    recs = [{"role": "agent", "text": f"step {i}"} for i in range(100)]
    text = transcript(recs, limit=60)
    assert "step 99" in text and "step 0" not in text and len(text) <= 80


def test_ask_answers_from_the_log_and_saves_both(tmp_path):
    Contract(goal="a todo app", milestones=[Milestone(title="list", instructions="", check="make test")]).save(tmp_path)
    log = RunLog(tmp_path, echo=False)
    log.chat({"role": "check", "command": "make test", "passed": False, "exit_code": 2, "text": "no rule to make target"})
    seen = []

    def stream(url, payload, timeout):
        seen.append(payload)
        yield {"message": {"content": "The Makefile has no test target."}}
        yield {"message": {"content": ""}, "done": True}

    events = list(ask(tmp_path, "what's wrong?", Settings(), log=log, stream=stream))
    assert events[-1] == {"type": "done"} and "".join(e["text"] for e in events if e["type"] == "text")
    prompt = seen[0]["messages"][-1]["content"]
    assert "a todo app" in prompt and "no rule to make target" in prompt and "what's wrong?" in prompt
    roles = [(r["role"], r.get("asked")) for r in log.read_chat()]
    assert roles[-2:] == [("user_note", True), ("agent", True)]
