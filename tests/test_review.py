import pytest

from lich import review
from lich.config import Settings
from lich.contract import Contract
from lich.log import RunLog
from lich.runner import Supervisor

def _sb(ws, project="/nonexistent"):
    """A prepared sandbox around a fake workspace (the fake ignores the wrapper)."""
    from lich.sandbox import Sandbox
    sb = Sandbox(ws, project, "/workspace/project")
    sb.ready = True
    return sb



class Result:
    def __init__(self, ok, out=""):
        self.exit_code = 0 if ok else 1
        self.stdout = out
        self.stderr = ""


class FakeWorkspace:
    """Commands listed in `failing` exit 1; everything else passes."""

    def __init__(self, failing=()):
        self.failing = set(failing)
        self.ran = []

    def execute_command(self, cmd, cwd=None, timeout=None):
        self.ran.append(cmd)
        return Result(not any(f in cmd for f in self.failing), "boom" if any(f in cmd for f in self.failing) else "ok")


def _supervisor(tmp_path, statuses=("done", "done")):
    contract = Contract.from_dict({"goal": "todo app with add and list", "milestones": [
        {"title": f"M{i}", "check": f"check{i}", "status": st} for i, st in enumerate(statuses, 1)]})
    contract.save(tmp_path)
    (tmp_path / "main.rs").write_text("fn main() {}\n")
    return Supervisor(Settings(), tmp_path, contract, RunLog(tmp_path, echo=False))


def _reviewer(monkeypatch, reqs):
    monkeypatch.setattr(review, "ask_reviewer", lambda *a, **k: reqs)


REQS = [
    {"requirement": "add stores a task", "check": "req-add"},
    {"requirement": "list shows tasks", "check": "req-list"},
    {"requirement": "looks nice", "check": ""},
]


def test_all_requirements_pass(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    _reviewer(monkeypatch, REQS)
    assert sup._final_review(_sb(FakeWorkspace()), 1, may_add=True) is False
    report = review.load_report(tmp_path)
    assert report["verdict"] == "pass"
    assert [r["passed"] for r in report["requirements"]] == [True, True, None]
    assert len(sup.contract.milestones) == 2


def test_failing_requirement_becomes_milestone(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    _reviewer(monkeypatch, REQS)
    assert sup._final_review(_sb(FakeWorkspace(failing={"req-list"})), 1, may_add=True) is True
    added = sup.contract.milestones[-1]
    assert added.check == "req-list" and added.status == "pending" and added.source == "review"
    assert "list shows tasks" in added.title
    assert Contract.load(tmp_path).milestones[-1].check == "req-list"  # saved
    # Next round: same failure, but it was already tried as a milestone -> not added twice.
    added.status = "skipped"
    assert sup._final_review(_sb(FakeWorkspace(failing={"req-list"})), 2, may_add=True) is False
    assert len(sup.contract.milestones) == 3
    assert review.load_report(tmp_path)["verdict"] == "fail"


def test_last_round_only_reports(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    _reviewer(monkeypatch, REQS)
    assert sup._final_review(_sb(FakeWorkspace(failing={"req-add"})), 3, may_add=False) is False
    assert len(sup.contract.milestones) == 2
    assert review.load_report(tmp_path)["verdict"] == "fail"


def test_regression_reopens_milestone_and_skips_acceptance(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)

    def no_llm(*a, **k):
        raise AssertionError("fix regressions before reviewing requirements")

    monkeypatch.setattr(review, "ask_reviewer", no_llm)
    assert sup._final_review(_sb(FakeWorkspace(failing={"check1"})), 1, may_add=True) is True
    m1 = sup.contract.milestones[0]
    assert m1.status == "pending" and "broken again" in m1.notes[-1]
    assert review.load_report(tmp_path)["regressions"][0]["milestone"] == 1


def test_reviewer_failure_is_reported_not_raised(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)

    def down(*a, **k):
        raise ConnectionError("ollama unreachable")

    monkeypatch.setattr(review, "ask_reviewer", down)
    assert sup._final_review(_sb(FakeWorkspace()), 1, may_add=True) is False
    report = review.load_report(tmp_path)
    assert report["verdict"] == "error" and "unreachable" in report["error"]


def test_parse_review_tolerates_noise_and_dedupes():
    text = '<think>hmm</think>```json\n{"requirements": [{"requirement": "A", "check": "x"}, {"requirement": "a", "check": "y"}, {"requirement": "", "check": "z"}]}\n```'
    assert review.parse_review(text) == [{"requirement": "A", "check": "x"}]
    with pytest.raises(ValueError):
        review.parse_review('{"requirements": []}')


def test_gather_sources_skips_lockfiles_and_respects_budget(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n")
    (tmp_path / "Cargo.lock").write_text("x" * 100)
    (tmp_path / "big.txt").write_text("y" * 5000)
    tree, sources = review.gather_sources(tmp_path, budget_chars=1000)
    assert "Cargo.lock" in tree and "src/main.rs" in tree
    assert "fn main" in sources and "xxxx" not in sources and "yyyy" not in sources


def test_review_says_what_it_is_doing(tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    seen = []
    sup.log.add_listener(lambda rec: seen.append(rec))

    def reviewer(prompt, url, model, timeout, on_progress=None):
        on_progress({"phase": "reading", "delta": "", "tokens": 0})
        on_progress({"phase": "writing", "delta": '{"requirements":[{"requirement":"add stores a task","ch', "tokens": 9})
        return REQS

    monkeypatch.setattr(review, "ask_reviewer", reviewer)
    sup._final_review(_sb(FakeWorkspace()), 1, may_add=True)
    status = [r["text"] for r in seen if r["kind"] == "review_status"]
    assert any(s.startswith("Step 1/3: re-running milestone checks (1/2)") for s in status)
    assert any("reading the code" in s for s in status)
    assert any("writing requirement 1: add stores a task" in s for s in status)
    assert any(s.startswith("Step 3/3: checking requirement 2/3: list shows tasks") for s in status)
    assert status[-1] == ""  # cleared at the end
    steps = [r for r in seen if r.get("kind") == "chat" and r.get("role") == "review"]
    assert [s["event"] for s in steps] == ["start", "reviewer", "requirements", "result"]
    assert steps[0]["milestones"] == 2
    assert [i["requirement"] for i in steps[2]["items"]] == [r["requirement"] for r in REQS]
    assert steps[2]["items"][2]["checkable"] is False
    assert steps[3]["verdict"] == "pass" and steps[3]["passed"] == 2 and steps[3]["unchecked"] == 1
