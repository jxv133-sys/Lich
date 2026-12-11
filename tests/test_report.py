"""The shareable report must hold numbers and Lich's own labels only."""

import json

from lich.config import Settings
from lich.contract import Contract
from lich.report import build, check_kind, reason_category

SECRET = "ZEBRAFISH"  # planted in everything the user, planner or agent wrote


def test_nothing_the_user_or_agent_wrote_leaks(tmp_path):
    root = tmp_path / f"{SECRET.lower()}-app"
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text(f'[package]\nname = "{SECRET}"\n')
    (root / "src" / f"{SECRET}.rs").write_text(f"fn {SECRET}() {{}}\n")
    c = Contract.from_dict({"goal": f"Build {SECRET} for my client", "milestones": [
        {"title": f"Add {SECRET} storage", "instructions": f"Store {SECRET} in {SECRET}.json",
         "check": f"cargo test {SECRET} && windows: target\\{SECRET}.exe", "status": "done",
         "notes": [f"use {SECRET}"]},
        {"title": f"Wire {SECRET}", "check": f"./{SECRET}.sh", "status": "skipped"}]})
    recs = [
        {"ts": "2026-01-01T10:00:00", "kind": "run_start", "model": "qwen"},
        {"ts": "2026-01-01T10:00:01", "kind": "milestone_start", "n": 1, "title": f"Add {SECRET}"},
        {"ts": "2026-01-01T10:00:02", "kind": "brief", "files": [f"src/{SECRET}.rs"]},
        {"ts": "2026-01-01T10:05:00", "kind": "turn", "milestone": 1, "end": f"weird-{SECRET}", "actions": 9,
         "tools": {"run": 4, "edit_file": 3, f"{SECRET}_tool": 2}, "changed": [f"src/{SECRET}.rs"],
         "check_passed": False, "check_output": f"error in {SECRET}", "decision": "nudge",
         "reason": f"check `cargo test {SECRET}` failed: {SECRET} not found", "agent_text": SECRET,
         "duration": 250, "check_seconds": 20, "prompt_tokens": 9000, "completion_tokens": 700, "context_tokens": 12000},
        {"ts": "2026-01-01T10:06:00", "kind": "escalate", "title": SECRET, "reason": f"stuck on {SECRET}",
         "detail": SECRET, "check_output": SECRET},
        {"ts": "2026-01-01T10:07:00", "kind": "consult", "n": 1, "model": "big", "seconds": 140,
         "diagnosis": SECRET, "guidance": SECRET, "give_up": False},
        {"ts": "2026-01-01T10:08:00", "kind": "auto_resolve", "title": SECRET, "outcome": "guidance", "diagnosis": SECRET},
        {"ts": "2026-01-01T10:09:00", "kind": "infra_error", "error": SECRET},
        {"ts": "2026-01-01T10:10:00", "kind": "turn", "milestone": 1, "end": "finished", "actions": 2,
         "tools": {"run_check": 1, "finish": 1}, "changed": [], "check_passed": True, "decision": "done",
         "reason": f"check `{SECRET}` passes", "duration": 30, "check_seconds": 10},
        {"ts": "2026-01-01T10:11:00", "kind": "say", "text": SECRET},
        {"ts": "2026-01-01T10:12:00", "kind": "run_end", "outcome": f"{SECRET} exploded", "done": 1, "total": 2},
    ]
    s = Settings()
    s.ollama_url, s.windows_pc, s.windows_pc_token = f"http://{SECRET}:11434", f"http://{SECRET}-pc:8766", SECRET
    report = build(s, [(root, c, recs)])
    text = json.dumps(report)
    assert SECRET.lower() not in text.lower()
    assert "11434" not in text and "8766" not in text
    p = report["projects"][0]
    assert p["language"] == "rust" and p["milestones"][0]["check"] == "cargo test + windows"
    assert p["milestones"][0]["consults"] == 1 and p["consults"]["median_seconds"] == 140
    assert p["tools"]["other"] == 2 and p["turn_ends"]["other"] == 1
    assert p["runs"][0]["outcome"] == "other" and report["setup"]["windows_pc"] is True


def test_labels_are_fixed_categories():
    assert reason_category("agent repeated 3 earlier actions with the same results") == "repeating actions"
    assert reason_category("something brand new about secret.rs") == "other"
    assert check_kind("python -m pytest tests/test_a.py -q") == "pytest"
    assert check_kind("cargo test a && cargo test b") == "cargo test + several test runs"


def test_more_languages_and_check_kinds(tmp_path):
    from lich.report import check_kind, language

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.c").write_text("int main(void){return 0;}")
    (tmp_path / "Makefile").write_text("all:\n")
    assert language(tmp_path) == "c"
    (tmp_path / "src" / "x.cpp").write_text("")
    assert language(tmp_path) == "c++"
    assert check_kind("make && ./build/tests") == "make + runs a program"
    assert check_kind("cmake -B b && cmake --build b && ctest --test-dir b") == "ctest + cmake"
    assert check_kind("bash tests/run.sh") == "shell script"
    assert check_kind("go test ./...") == "go test"
    assert check_kind("npm test") == "js test"
    assert check_kind("test -f out.bin && grep -q ok log.txt") == "file/text check"
    assert check_kind("cargo test") == "cargo test"
