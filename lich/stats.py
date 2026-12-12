"""Numbers for the web UI's Stats tab, computed from the run log and contract.

Pure functions over the records in .lich/log.jsonl, so they work for
old logs too: turns logged before durations/tokens were recorded get their
time estimated from timestamps, and tokens simply count as unknown.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

from .contract import Contract

# A gap longer than this between two log records means the run was stopped and
# resumed later (or waited on you); don't count it as working time.
MAX_TURN_GAP = 2 * 3600
TIMELINE_LIMIT = 400
RUNS_LIMIT = 30  # newest first


def _ts(rec: dict) -> float | None:
    try:
        return datetime.strptime(rec.get("ts", ""), "%Y-%m-%dT%H:%M:%S").timestamp()
    except (TypeError, ValueError):
        return None


def reason_group(reason: str) -> str:
    """'error, retrying (2/3): Timeout...' -> 'error, retrying'. Groups decisions
    that differ only in counts and details."""
    text = (reason or "").split(":")[0]
    text = re.sub(r"`[^`]*`", "", text)  # check commands
    text = re.sub(r"\(?\d+(/\d+)?\)?", "", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;")
    return text or "(no reason)"


def _milestone_row(i: int, m) -> dict:
    return {
        "n": i, "title": m.title, "status": m.status, "turns": 0, "actions": 0, "seconds": 0.0,
        "restarts": 0, "escalations": 0, "guidance": 0, "files": 0, "tokens": 0,
        "checks_passed": 0, "first_turn_ts": None, "last_turn_ts": None,
    }


def compute(contract: Contract, records: list[dict]) -> dict:
    milestones = [_milestone_row(i, m) for i, m in enumerate(contract.milestones, 1)]
    by_title = {m["title"]: m for m in milestones}

    def row(n) -> dict | None:
        return milestones[n - 1] if isinstance(n, int) and 1 <= n <= len(milestones) else None

    ends: Counter = Counter()
    decisions: Counter = Counter()
    interventions: Counter = Counter()
    tools: Counter = Counter()
    files: Counter = Counter()
    turns: list[dict] = []
    totals = Counter()
    has_tokens = False
    prev_ts: float | None = None
    max_context = 0
    last_context = 0
    runs: list[dict] = []
    has_run_marks = any(r.get("kind") == "run_start" for r in records)
    run: dict | None = None
    last_ts: float | None = None
    current = None  # milestone row of the latest milestone_start (escalations carry only a title)

    for rec in records:
        kind = rec.get("kind")
        ts = _ts(rec)
        # Runs: bracketed by run_start/run_end; older logs are split at long gaps.
        if kind == "run_start" or run is None or (
                not has_run_marks and ts is not None and last_ts is not None and ts - last_ts > MAX_TURN_GAP):
            run = _run_row(len(runs) + 1, rec)
            runs.append(run)
        if ts is not None:
            last_ts = ts
            run["end_ts"] = rec.get("ts")
        if kind == "run_end":
            run["outcome"] = rec.get("outcome") or ""
            run = None
            continue
        if kind == "resume":
            run["paused_seconds"] += float(rec.get("seconds") or 0)
        elif kind == "pause":
            run["pauses"] += 1
        elif kind == "infra_error":
            run["outcome"] = "sandbox problem"
        elif kind == "auto_resolve":
            run["auto_resolved"] += 1
        if kind == "run_start":
            continue
        if kind in ("milestone_start", "guidance"):
            prev_ts = ts  # the clock for the next turn starts here
            if kind == "milestone_start":
                current = row(rec.get("n"))
                totals["milestone_starts"] += 1
            else:
                totals["guidance"] += 1
                target = by_title.get(rec.get("title")) or current
                if target:
                    target["guidance"] += 1
            continue
        if kind == "escalate":
            totals["escalations"] += 1
            run["escalations"] += 1
            target = by_title.get(rec.get("title")) or current
            if target:
                target["escalations"] += 1
            continue
        if kind == "skip":
            totals["skips"] += 1
            continue
        if kind != "turn":
            continue

        m = row(rec.get("milestone"))
        seconds = None
        if rec.get("duration") is not None:
            seconds = float(rec.get("duration") or 0) + float(rec.get("check_seconds") or 0)
        elif ts is not None and prev_ts is not None and 0 <= ts - prev_ts <= MAX_TURN_GAP:
            seconds = ts - prev_ts
        prev_ts = ts

        actions = int(rec.get("actions") or 0)
        changed = rec.get("changed") or []
        passed = bool(rec.get("check_passed"))
        decision = rec.get("decision") or ""
        tokens = int(rec.get("prompt_tokens") or 0) + int(rec.get("completion_tokens") or 0)
        if "prompt_tokens" in rec:
            has_tokens = True
        max_context = max(max_context, int(rec.get("context_tokens") or 0))
        last_context = int(rec.get("context_tokens") or 0) or last_context

        totals["turns"] += 1
        totals["actions"] += actions
        totals["checks_passed"] += passed
        totals["seconds"] += seconds or 0
        totals["agent_seconds"] += float(rec.get("duration") or 0)
        totals["check_seconds"] += float(rec.get("check_seconds") or 0)
        totals["prompt_tokens"] += int(rec.get("prompt_tokens") or 0)
        totals["completion_tokens"] += int(rec.get("completion_tokens") or 0)
        totals["restarts"] += decision == "restart"
        ends[rec.get("end") or "?"] += 1
        decisions[decision or "?"] += 1
        if decision in ("nudge", "restart", "escalate"):
            interventions[f"{decision}: {reason_group(rec.get('reason', ''))}"] += 1
        for tool, count in (rec.get("tools") or {}).items():
            tools[tool] += int(count or 0)
        for f in changed:
            files[f] += 1

        run["turns"] += 1
        run["seconds"] += seconds or 0
        run["tokens"] += tokens
        run["checks_passed"] += passed
        if decision == "done" and rec.get("milestone") not in run["done"]:
            run["done"].append(rec.get("milestone"))

        if m:
            m["turns"] += 1
            m["actions"] += actions
            m["seconds"] += seconds or 0
            m["restarts"] += decision == "restart"
            m["files"] += len(changed)
            m["tokens"] += tokens
            m["checks_passed"] += passed
            m["first_turn_ts"] = m["first_turn_ts"] or rec.get("ts")
            m["last_turn_ts"] = rec.get("ts")

        turns.append({
            "ts": rec.get("ts"), "milestone": rec.get("milestone"), "actions": actions,
            "changed": len(changed), "passed": passed, "decision": decision, "end": rec.get("end"),
            "reason": rec.get("reason", ""), "seconds": None if seconds is None else round(seconds, 1),
            "tokens": tokens if "prompt_tokens" in rec else None,
        })

    n_turns = totals["turns"]
    return {
        "totals": {
            "turns": n_turns,
            "actions": totals["actions"],
            "seconds": round(totals["seconds"], 1),
            "agent_seconds": round(totals["agent_seconds"], 1),
            "check_seconds": round(totals["check_seconds"], 1),
            "checks_passed": totals["checks_passed"],
            "checks_failed": n_turns - totals["checks_passed"],
            "restarts": totals["restarts"],
            "escalations": totals["escalations"],
            "guidance": totals["guidance"],
            "skips": totals["skips"],
            "files_changed": len(files),
            "prompt_tokens": totals["prompt_tokens"] if has_tokens else None,
            "completion_tokens": totals["completion_tokens"] if has_tokens else None,
            "max_context": max_context or None,
            "last_context": last_context or None,
            "milestones_done": sum(m.status == "done" for m in contract.milestones),
            "milestones_skipped": sum(m.status == "skipped" for m in contract.milestones),
            "milestones_total": len(contract.milestones),
            "actions_per_turn": round(totals["actions"] / n_turns, 1) if n_turns else None,
        },
        "milestones": milestones,
        "ends": ends.most_common(),
        "decisions": decisions.most_common(),
        "interventions": interventions.most_common(12),
        "tools": tools.most_common(12),
        "files": files.most_common(12),
        "turns": turns[-TIMELINE_LIMIT:],
        "turns_omitted": max(0, len(turns) - TIMELINE_LIMIT),
        "runs": [_finish_run(r) for r in runs if r["turns"] or r["outcome"]][-RUNS_LIMIT:][::-1],
        "help": help_summary(help_outcomes(contract, records)),
        "model_calls": model_calls(records),
    }


def _run_row(n: int, rec: dict) -> dict:
    return {"n": n, "start_ts": rec.get("ts"), "end_ts": rec.get("ts"), "model": rec.get("model") or "",
            "outcome": "", "turns": 0, "seconds": 0.0, "paused_seconds": 0.0, "pauses": 0, "tokens": 0,
            "checks_passed": 0, "escalations": 0, "auto_resolved": 0, "done": []}


def _finish_run(r: dict) -> dict:
    start, end = _ts({"ts": r["start_ts"]}), _ts({"ts": r["end_ts"]})
    r = dict(r)
    r["wall_seconds"] = round(end - start, 1) if start is not None and end is not None else None
    r["seconds"] = round(r["seconds"], 1)
    r["paused_seconds"] = round(r["paused_seconds"], 1)
    r["done"] = [n for n in r["done"] if n is not None]
    return r


def add_live(data: dict, live: dict | None) -> dict:
    """Fold the turn in progress (Supervisor.live_turn) into computed stats, so
    the Stats tab moves with every model response instead of once per turn."""
    if not live:
        return data
    data["live"] = live
    tokens = int(live.get("prompt_tokens") or 0) + int(live.get("completion_tokens") or 0)
    seconds, actions = float(live.get("seconds") or 0), int(live.get("actions") or 0)
    t = data["totals"]
    t["actions"] += actions
    t["seconds"] = round(t["seconds"] + seconds, 1)
    t["agent_seconds"] = round(t["agent_seconds"] + seconds, 1)
    if t.get("prompt_tokens") is not None or tokens:
        t["prompt_tokens"] = (t.get("prompt_tokens") or 0) + int(live.get("prompt_tokens") or 0)
        t["completion_tokens"] = (t.get("completion_tokens") or 0) + int(live.get("completion_tokens") or 0)
    n = live.get("milestone")
    if isinstance(n, int) and 1 <= n <= len(data["milestones"]):
        m = data["milestones"][n - 1]
        m["actions"] += actions
        m["seconds"] += seconds
        m["tokens"] += tokens
    tools = Counter(dict(data["tools"]))
    for name, count in (live.get("tools") or {}).items():
        tools[name] += int(count or 0)
    data["tools"] = tools.most_common(12)
    if data["runs"] and not data["runs"][0].get("outcome"):
        run = data["runs"][0]
        run["seconds"] = round(run["seconds"] + seconds, 1)
        run["tokens"] += tokens
    return data


HELP_KINDS = ("consultant", "takeover", "diagnosis", "hint")


def help_outcomes(contract: Contract, records: list[dict]) -> list[dict]:
    """What happened after each bit of help a milestone got:
      consultant  the time-based fresh look (kind "consult")
      takeover    the consultant working on the milestone itself
      diagnosis   a help request nobody answered, diagnosed automatically
      hint        your own hint
    result: "passed" (passed with no more help), "more help" (needed another
    consult, diagnosis, hint or escalation first), "skipped", or "open"; with the
    turns and working minutes until then."""
    n_of = {m.title: i for i, m in enumerate(contract.milestones, 1)}
    open_: dict[int, dict] = {}
    out: list[dict] = []
    auto_titles: set = set()

    def close(n, result):
        item = open_.pop(n, None)
        if item:
            item["result"] = result
            item["minutes"] = round(item.pop("_seconds") / 60, 1)
            out.append(item)

    def start(kind, n):
        if not isinstance(n, int):
            return
        close(n, "more help")
        open_[n] = {"kind": kind, "milestone": n, "turns": 0, "_seconds": 0.0}

    for rec in records:
        kind = rec.get("kind")
        if kind == "consult" and not rec.get("error"):
            start("consultant", rec.get("n"))
        elif kind == "takeover":
            start("takeover", rec.get("n"))
        elif kind == "auto_resolve" and rec.get("outcome") == "guidance":
            auto_titles.add(rec.get("title"))
        elif kind == "guidance":
            title = rec.get("title")
            start("diagnosis" if title in auto_titles else "hint", n_of.get(title))
            auto_titles.discard(title)
        elif kind == "escalate":
            close(n_of.get(rec.get("title")), "more help")
        elif kind == "skip":
            close(n_of.get(rec.get("title")), "skipped")
        elif kind == "turn":
            n = rec.get("milestone")
            item = open_.get(n)
            if item is None:
                continue
            item["turns"] += 1
            item["_seconds"] += float(rec.get("duration") or 0) + float(rec.get("check_seconds") or 0)
            if rec.get("decision") == "done":
                close(n, "passed")
    for n in list(open_):
        close(n, "open")
    return out


def help_summary(items: list[dict]) -> dict:
    """Per kind: how often it came, and how often the milestone then passed
    without any more help (with the median turns and minutes to that pass)."""
    out = {}
    for kind in HELP_KINDS:
        rows = [i for i in items if i["kind"] == kind]
        if not rows:
            continue
        passed = [i for i in rows if i["result"] == "passed"]
        out[kind] = {
            "count": len(rows),
            "then_passed": len(passed),
            "needed_more_help": sum(i["result"] == "more help" for i in rows),
            "skipped": sum(i["result"] == "skipped" for i in rows),
            "still_open": sum(i["result"] == "open" for i in rows),
            "median_turns_to_pass": _median([i["turns"] for i in passed]),
            "median_minutes_to_pass": _median([i["minutes"] for i in passed]),
        }
    return out


def _median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else round((values[mid - 1] + values[mid]) / 2, 1)


def model_calls(records: list[dict]) -> dict:
    """Planning, review, rescue... calls by job: how many, how many went to the
    consultant, how many fell back to the main model, median seconds."""
    by: dict[str, list[dict]] = {}
    for r in records:
        if r.get("kind") == "model_call":
            by.setdefault(r.get("task") or "other", []).append(r)
    return {task: {
        "count": len(rows),
        "consultant": sum(bool(r.get("consultant")) and bool(r.get("ok")) for r in rows),
        "fell_back": sum(bool(r.get("fell_back")) for r in rows),
        "failed": sum(not r.get("ok") for r in rows),
        "median_seconds": _median([r.get("seconds") for r in rows if r.get("ok")]),
    } for task, rows in sorted(by.items())}
