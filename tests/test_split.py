import json

from lich import planner
from lich.contract import Contract


def plan_with(*titles, check="cargo test x"):
    return Contract.from_dict({"goal": "g", "milestones": [
        {"title": t, "instructions": "Do it.", "check": check} for t in titles]})


def test_looks_compound():
    assert planner.looks_compound("Main integration and Windows build", "x", "cargo build")
    assert planner.looks_compound("Add storage", "x", "cargo test a && cargo test b")
    assert not planner.looks_compound("Add the list command", "Print every task.", "cargo test list")


def test_compound_milestones_are_split_and_others_left_alone(monkeypatch):
    asked = []

    def fake(url, payload, timeout):
        asked.append(payload["messages"][0]["content"])
        return {"message": {"content": json.dumps({"milestones": [
            {"title": "Wire storage into main", "instructions": "a", "check": "cargo test wire"},
            {"title": "Build for Windows", "instructions": "b", "check": "cargo build --target x86_64-pc-windows-gnu"}]})}}

    monkeypatch.setattr(planner, "_post_json", fake)
    c = planner.split_compound(plan_with("Add storage", "Main integration and Windows build", "Write README.md"), "u", "m")
    assert [m.title for m in c.milestones] == ["Add storage", "Wire storage into main", "Build for Windows", "Write README.md"]
    assert len(asked) == 1 and "Main integration and Windows build" in asked[0]


def test_a_failed_or_one_item_split_keeps_the_milestone(monkeypatch):
    monkeypatch.setattr(planner, "_post_json", lambda *a: {"message": {"content": json.dumps({"milestones": [
        {"title": "Add and list tasks", "instructions": "a", "check": "cargo test t"}]})}})
    assert [m.title for m in planner.split_compound(plan_with("Add and list tasks"), "u", "m").milestones] == ["Add and list tasks"]

    def boom(*a):
        raise OSError("down")
    monkeypatch.setattr(planner, "_post_json", boom)
    assert len(planner.split_compound(plan_with("A and B"), "u", "m").milestones) == 1
