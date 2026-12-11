"""An anonymous report for improving Lich: how runs went, in numbers.

Privacy is the point. The report is built only from counts, durations, token
numbers and Lich's own fixed labels (tool names, decision kinds, reason
categories, check kinds). Nothing written by you, the planner or the agent goes
in: no project names, goals, milestone titles, instructions, check commands,
file names, outputs, agent text, diagnoses, URLs or tokens. Every string in the
report comes from a fixed list in this file or from Lich's settings (model names,
backend); anything else is counted as "other". tests/test_report.py plants
secrets everywhere and checks none of them come out.
"""
from __future__ import annotations

import platform
import re
from collections import Counter
from pathlib import Path

from . import consult
from .contract import Contract
from .stats import compute

VERSION = "0.1.0"

TOOLS = {"run", "read_file", "write_file", "edit_file", "search", "run_check", "finish", "stuck",
         "diagnostics", "symbols", "diff", "revert", "run_windows",
         "terminal", "file_editor", "task_tracker"}  # the last three: logs from before Lich's own agent
ENDS = {"finished", "message", "iter_cap", "stuck", "looping", "error", "interrupted"}
DECISIONS = {"done", "nudge", "restart", "escalate"}
OUTCOMES = {"finished", "stopped", "interrupted", "not finished", "sandbox problem", ""}
STATUSES = {"done", "skipped", "pending"}

# Lich's own reasons for stepping in, by keyword -> a fixed category.
REASONS = [
    ("check passes", "check passed"),
    ("asked for help", "agent asked for help"),
    ("question", "agent asked a question"),
    ("repeat", "repeating actions"),
    ("loop", "looping"),
    ("identical check failure", "same check failure again"),
    ("same failure", "same check failure again"),
    ("changed no files", "turn changed no files"),
    ("no progress", "no progress"),
    ("without progress", "no progress"),
    ("stall", "no progress"),
    ("action cap", "action cap reached"),
    ("iteration", "action cap reached"),
    ("claimed done", "claimed done, check fails"),
    ("said finished", "claimed done, check fails"),
    ("stopped without finishing", "stopped without finishing"),
    ("error", "model or tool error"),
    ("timeout", "model or tool error"),
    ("notes", "reminder: notes"),
    ("sandbox", "reminder: sandbox changes"),
    ("user stepped in", "user stepped in"),
]


def reason_category(reason: str) -> str:
    text = (reason or "").lower()
    return next((cat for key, cat in REASONS if key in text), "other")


def check_kind(check: str) -> str:
    """What kind of check a milestone has, never the command itself."""
    c = check or ""
    kinds = []
    if re.search(r"\bcargo\s+test\b", c):
        kinds.append("cargo test")
    elif re.search(r"\bcargo\s+(build|check)\b", c):
        kinds.append("cargo build")
    if re.search(r"\bpytest\b", c):
        kinds.append("pytest")
    if re.search(r"(^|&&\s*)windows:", c):
        kinds.append("windows")
    if re.search(r"\bpython3?\s+-m\s+unittest\b", c):
        kinds.append("unittest")
    if re.search(r"\bgo\s+(test|vet)\b", c):
        kinds.append("go test")
    elif re.search(r"\bgo\s+build\b", c):
        kinds.append("go build")
    if re.search(r"\b(npm|pnpm|yarn)\s+(run\s+)?test\b|\b(jest|vitest)\b", c):
        kinds.append("js test")
    if re.search(r"\bctest\b", c):
        kinds.append("ctest")
    if re.search(r"\bcmake\b", c):
        kinds.append("cmake")
    if re.search(r"(^|[;&|(]\s*)make\b", c):
        kinds.append("make")
    if re.search(r"\b(gcc|g\+\+|clang\+?\+?|cc)\s", c):
        kinds.append("compiler")
    if re.search(r"(^|[;&|(]\s*)(\./|bash\s+|sh\s+)[\w./-]+\.sh\b", c):
        kinds.append("shell script")
    if re.search(r"(^|[;&|(]\s*)\./[\w./-]+", c) and "shell script" not in kinds:
        kinds.append("runs a program")
    if re.search(r"\b(grep|test\s+-[efsdx]|\[\s+-[efsdx])\b", c):
        kinds.append("file/text check")
    if not kinds:
        kinds.append("other")
    if len(re.findall(r"\b(?:cargo\s+test|pytest)\b", c)) >= 2:
        kinds.append("several test runs")
    return " + ".join(kinds)


def language(root: Path) -> str:
    root = Path(root)
    if (root / "Cargo.toml").exists():
        return "rust"
    if (root / "pyproject.toml").exists() or (root / "requirements.txt").exists() or any(root.glob("*.py")):
        return "python"
    if (root / "go.mod").exists():
        return "go"
    if (root / "package.json").exists():
        return "javascript"
    suffixes = {p.suffix.lower() for p in _source_files(root)}
    if suffixes & {".cpp", ".cc", ".cxx", ".hpp", ".hh"}:
        return "c++"
    if suffixes & {".c", ".h"}:
        return "c"
    if suffixes & {".py"}:
        return "python"
    if suffixes & {".js", ".ts", ".mjs"}:
        return "javascript"
    return "other"


def _source_files(root: Path, limit: int = 2000):
    """Files a few levels down (build output and our own state left out)."""
    from .progress import _iter_files

    for i, path in enumerate(_iter_files(root)):
        if i >= limit:
            return
        yield path


def _only(counter_items, allowed: set) -> dict:
    out: Counter = Counter()
    for key, n in counter_items:
        out[key if key in allowed else "other"] += int(n)
    return dict(out.most_common())


def project_report(root: Path, contract: Contract, records: list[dict]) -> dict:
    st = compute(contract, records)
    t = st["totals"]
    per = {m["n"]: m for m in st["milestones"]}
    consults = [r for r in records if r.get("kind") == "consult"]
    auto = [r for r in records if r.get("kind") == "auto_resolve"]
    by_n: Counter = Counter(r.get("n") for r in consults)
    milestones = []
    for i, m in enumerate(contract.milestones, 1):
        row = per.get(i, {})
        milestones.append({
            "n": i,
            "status": m.status if m.status in STATUSES else "other",
            "check": check_kind(m.check),
            "minutes": round((row.get("seconds") or 0) / 60, 1),
            "turns": row.get("turns", 0), "actions": row.get("actions", 0),
            "restarts": row.get("restarts", 0), "escalations": row.get("escalations", 0),
            "hints": row.get("guidance", 0), "consults": by_n.get(i, 0),
            "files_changed": row.get("files", 0), "tokens": row.get("tokens", 0),
            "notes_added": len(m.notes),
        })
    interventions: Counter = Counter()
    for r in records:
        if r.get("kind") == "turn" and r.get("decision") in ("nudge", "restart", "escalate"):
            interventions[f"{r['decision']}: {reason_category(r.get('reason', ''))}"] += 1
    contexts = [int(r.get("context_tokens") or 0) for r in records if r.get("kind") == "turn" and r.get("context_tokens")]
    return {
        "language": language(root),
        "milestones": milestones,
        "totals": {k: t.get(k) for k in (
            "turns", "actions", "seconds", "agent_seconds", "check_seconds", "checks_passed", "checks_failed",
            "restarts", "escalations", "guidance", "skips", "files_changed", "prompt_tokens", "completion_tokens",
            "max_context", "milestones_done", "milestones_skipped", "milestones_total", "actions_per_turn")},
        "context_tokens": {"median": sorted(contexts)[len(contexts) // 2] if contexts else None,
                           "max": max(contexts) if contexts else None},
        "turn_ends": _only(st["ends"], ENDS),
        "decisions": _only(st["decisions"], DECISIONS),
        "interventions": dict(interventions.most_common()),
        "tools": _only(st["tools"], TOOLS),
        "runs": [{"outcome": r["outcome"] if r["outcome"] in OUTCOMES else "other",
                  "minutes": round((r.get("wall_seconds") or 0) / 60, 1),
                  "working_minutes": round(r["seconds"] / 60, 1),
                  "paused_minutes": round(r["paused_seconds"] / 60, 1), "pauses": r["pauses"],
                  "turns": r["turns"], "milestones_done": len(r["done"]), "tokens": r["tokens"]}
                 for r in st.get("runs", [])],
        "consults": {"count": len(consults),
                     "failed": sum(1 for r in consults if r.get("error")),
                     "gave_up": sum(1 for r in consults if r.get("give_up")),
                     "median_seconds": _median([r.get("seconds") for r in consults if r.get("seconds") is not None])},
        "auto_resolves": dict(Counter(str(r.get("outcome")) if r.get("outcome") in ("guidance", "skip", "give_up", "fallback")
                                      else "other" for r in auto)),
        # after each consult / diagnosis / hint: did the milestone then pass without more help?
        "help_outcomes": st.get("help", {}),
        # every planning, review, rescue, slow-milestone... call: how many went to the consultant
        "model_calls": {(k if k in consult.TASKS else "other"): v for k, v in st.get("model_calls", {}).items()},
        "briefs": len([r for r in records if r.get("kind") == "brief"]),
        "sandbox_problems": len([r for r in records if r.get("kind") == "infra_error"]),
    }


def _median(xs):
    xs = sorted(float(x) for x in xs)
    return round(xs[len(xs) // 2]) if xs else None


def setup(settings) -> dict:
    """Lich's own settings that shape how runs go. No URLs, tokens or paths."""
    s = settings
    return {
        "lich": VERSION, "os": platform.system(), "backend": s.backend,
        "model": s.model, "consult_model": s.consult_model or None,
        "num_ctx": s.num_ctx, "max_input_tokens": s.max_input_tokens, "max_output_tokens": s.max_output_tokens,
        "temperature": s.temperature, "iterations_per_turn": s.iterations_per_turn, "brief_share": s.brief_share,
        "consult_after_minutes": s.consult_after_minutes,
        "consult_for": sorted(k for k, key in consult.TASKS.items() if getattr(s, key, False)), "auto_resolve_after": s.auto_resolve_after,
        "windows_pc": bool(s.windows_pc), "pause_on_user": bool(s.pause_on_user),
        "final_review": bool(s.final_review), "test_guard": bool(s.test_guard),
    }


def build(settings, projects: list[tuple[Path, Contract, list[dict]]]) -> dict:
    """The whole report; projects are numbered, never named."""
    return {
        "about": "Anonymous Lich statistics: numbers and Lich's own labels only. No project names, goals, "
                 "milestone titles, commands, file names, code or output.",
        "setup": setup(settings),
        "projects": [{"project": i, **project_report(root, c, recs)} for i, (root, c, recs) in enumerate(projects, 1)],
    }
