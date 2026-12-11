from lich.contract import Contract
from lich.stats import compute, reason_group


def _contract():
    return Contract.from_dict({"goal": "g", "milestones": [
        {"title": "A", "check": "true", "status": "done"},
        {"title": "B", "check": "true"}]})


def turn(ts, n, **kw):
    rec = {"ts": ts, "kind": "turn", "milestone": n, "end": "message", "actions": 3, "changed": ["a.rs"],
           "check_passed": False, "decision": "nudge", "reason": "agent stopped without finishing",
           "tools": {"terminal": 2, "file_editor": 1}}
    rec.update(kw)
    return rec


def test_compute_totals_and_milestones():
    records = [
        {"ts": "2026-01-01T10:00:00", "kind": "milestone_start", "n": 1, "title": "A"},
        turn("2026-01-01T10:01:00", 1),  # old record: time estimated from timestamps
        turn("2026-01-01T10:02:00", 1, check_passed=True, decision="done", end="finished",
             duration=30, check_seconds=5, prompt_tokens=1000, completion_tokens=200, context_tokens=9000),
        {"ts": "2026-01-01T10:03:00", "kind": "milestone_start", "n": 2, "title": "B"},
        turn("2026-01-01T13:30:00", 2, decision="restart", reason="identical check failure for 3 turns"),
        {"ts": "2026-01-01T13:31:00", "kind": "escalate", "title": "B", "reason": "x"},
        {"ts": "2026-01-01T13:35:00", "kind": "guidance", "title": "B", "note": "hint"},
    ]
    s = compute(_contract(), records)
    t = s["totals"]
    assert t["turns"] == 3 and t["actions"] == 9
    assert t["seconds"] == 60 + 35  # 3.5h gap is a resume, not work
    assert t["checks_passed"] == 1 and t["checks_failed"] == 2
    assert t["restarts"] == 1 and t["escalations"] == 1 and t["guidance"] == 1
    assert t["prompt_tokens"] == 1000 and t["max_context"] == 9000
    assert t["files_changed"] == 1
    a, b = s["milestones"]
    assert (a["turns"], a["checks_passed"], b["escalations"], b["restarts"]) == (2, 1, 1, 1)
    assert dict(s["tools"]) == {"terminal": 6, "file_editor": 3}
    assert ("restart: identical check failure for turns", 1) in s["interventions"]


def test_compute_without_token_data_reports_unknown():
    s = compute(_contract(), [turn("2026-01-01T10:01:00", 1)])
    assert s["totals"]["prompt_tokens"] is None
    assert s["turns"][0]["tokens"] is None


def test_reason_group_drops_counts_and_details():
    assert reason_group("error, retrying (2/3): Timeout talking to model") == "error, retrying"
    assert reason_group("check `cargo build` passes") == "check passes"


def test_runs_are_listed_newest_first_with_outcome_and_pauses():
    records = [
        {"kind": "run_start", "ts": "2026-01-01T10:00:00", "model": "qwen"},
        turn("2026-01-01T10:05:00", 1, decision="done", duration=200),
        {"kind": "pause", "ts": "2026-01-01T10:06:00"},
        {"kind": "resume", "ts": "2026-01-01T10:16:00", "seconds": 600},
        {"kind": "run_end", "ts": "2026-01-01T10:20:00", "outcome": "stopped"},
        {"kind": "run_start", "ts": "2026-01-02T09:00:00", "model": "qwen"},
        turn("2026-01-02T09:03:00", 2, duration=100),
    ]
    runs = compute(_contract(), records)["runs"]
    assert [r["n"] for r in runs] == [2, 1]
    first = runs[1]
    assert first["outcome"] == "stopped" and first["done"] == [1] and first["pauses"] == 1
    assert first["paused_seconds"] == 600 and first["wall_seconds"] == 1200
    assert runs[0]["outcome"] == "" and runs[0]["turns"] == 1


def test_old_logs_split_into_runs_at_long_gaps():
    records = [turn("2026-01-01T10:00:00", 1), turn("2026-01-01T20:00:00", 1)]
    assert len(compute(_contract(), records)["runs"]) == 2


def test_live_turn_folds_into_stats():
    from lich import stats

    data = {"totals": {"actions": 3, "seconds": 10.0, "agent_seconds": 8.0, "prompt_tokens": 100, "completion_tokens": 20},
            "milestones": [{"actions": 3, "seconds": 10.0, "tokens": 120}],
            "tools": [("bash", 3)],
            "runs": [{"outcome": "", "seconds": 10.0, "tokens": 120}]}
    live = {"milestone": 1, "seconds": 5.0, "actions": 2, "tools": {"bash": 1, "read_file": 1},
            "prompt_tokens": 50, "completion_tokens": 10}
    out = stats.add_live(data, live)
    assert out["live"] is live
    assert out["totals"]["actions"] == 5 and out["totals"]["seconds"] == 15.0
    assert out["totals"]["prompt_tokens"] == 150 and out["totals"]["completion_tokens"] == 30
    assert out["milestones"][0]["tokens"] == 180
    assert dict(out["tools"]) == {"bash": 4, "read_file": 1}
    assert out["runs"][0]["tokens"] == 180
    assert stats.add_live({"x": 1}, None) == {"x": 1}


def test_help_outcomes_and_model_calls():
    from lich.contract import Contract, Milestone
    from lich import stats

    c = Contract(goal="g", milestones=[Milestone(title="A", instructions="", check="true"),
                                       Milestone(title="B", instructions="", check="true")])
    recs = [
        {"kind": "consult", "n": 1, "ts": "2026-01-01T00:00:00"},
        {"kind": "turn", "milestone": 1, "decision": "nudge", "duration": 60},
        {"kind": "turn", "milestone": 1, "decision": "done", "duration": 120},
        {"kind": "consult", "n": 2},
        {"kind": "escalate", "title": "B"},
        {"kind": "auto_resolve", "title": "B", "outcome": "guidance"},
        {"kind": "guidance", "title": "B", "note": "x"},
        {"kind": "turn", "milestone": 2, "decision": "restart", "duration": 30},
        {"kind": "model_call", "task": "plan", "consultant": True, "ok": True, "seconds": 100},
        {"kind": "model_call", "task": "rescue", "consultant": False, "ok": True, "fell_back": True, "seconds": 20},
    ]
    items = stats.help_outcomes(c, recs)
    assert [(i["kind"], i["milestone"], i["result"]) for i in items] == [
        ("consultant", 1, "passed"), ("consultant", 2, "more help"), ("diagnosis", 2, "open")]
    assert items[0]["turns"] == 2 and items[0]["minutes"] == 3.0
    s = stats.help_summary(items)
    assert s["consultant"]["count"] == 2 and s["consultant"]["then_passed"] == 1
    calls = stats.model_calls(recs)
    assert calls["plan"]["consultant"] == 1 and calls["rescue"]["fell_back"] == 1
