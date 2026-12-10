"""What a milestone starts with, so the agent doesn't spend its first steps
(and context) exploring: built by Lich from the files and the run log, no
model call.

    code map      every source file's functions, types and classes, one line
                  each with its line number (Aider's "repo map", simplified)
    handoff       what the previous milestone changed, and how its check ended
    files         the files this milestone most likely needs, in full:
                  named in the instructions or check, holding a test the check
                  runs, or changed by the previous milestone

All within a share of the context budget (`brief_share`).
"""

from __future__ import annotations

import re
from pathlib import Path

from . import progress
from .contract import Contract, Milestone

CHARS_PER_TOKEN = 3.2
SOURCE_SUFFIXES = {".rs", ".py"}
MAP_SHARE = 0.3  # of the brief's budget; the rest is for whole files

RUST_SIG = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|const\s+|unsafe\s+)*"
    r"(fn|struct|enum|trait|impl|mod|type)\b[^;{]*")
PY_SIG = re.compile(r"^\s*(?:async\s+)?(def|class)\s+.*?(?=:\s*(?:#.*)?$|$)")
TEST_NAME = re.compile(r"\b(test_\w+|\w+_test)\b")


def signatures(path: Path, text: str) -> list[str]:
    rx = RUST_SIG if path.suffix == ".rs" else PY_SIG
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        m = rx.match(line)
        if m:
            sig = re.sub(r"\s+", " ", m.group(0)).strip().rstrip("{ ").rstrip()
            indent = "  " if line[:1].isspace() else ""
            out.append(f"  {n:>5}: {indent}{sig}")
    return out


def _sources(root: Path) -> list[str]:
    return sorted(f for f in progress.snapshot(root) if Path(f).suffix in SOURCE_SUFFIXES)


def code_map(root: Path, budget: int, first: list[str] = ()) -> str:
    """Signatures of every source file, the files in `first` first, cut to `budget` chars."""
    files = _sources(root)
    order = [f for f in first if f in files] + [f for f in files if f not in first]
    blocks, used, left_out = [], 0, 0
    for rel in order:
        try:
            sigs = signatures(Path(rel), (root / rel).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        block = rel + ("\n" + "\n".join(sigs) if sigs else "  (no functions or types)")
        if used + len(block) > budget:
            if used + len(rel) + 30 < budget and sigs:  # at least the file and how much it holds
                block = f"{rel}  ({len(sigs)} definitions, not shown)"
            else:
                left_out += 1
                continue
        blocks.append(block)
        used += len(block) + 1
    if left_out:
        blocks.append(f"... and {left_out} more source files")
    return "\n".join(blocks)


def previous_milestone(contract: Contract, milestone: Milestone, records: list[dict]) -> dict | None:
    """The milestone worked on just before this one, from the log: its
    number, title, files it changed and its last check."""
    n = contract.index_of(milestone)
    last = None
    for rec in records:
        if rec.get("kind") == "turn" and rec.get("milestone") not in (None, n):
            last = rec.get("milestone")
    if last is None or not (1 <= last <= len(contract.milestones)):
        return None
    turns = [r for r in records if r.get("kind") == "turn" and r.get("milestone") == last]
    changed: list[str] = []
    for r in turns:
        for f in r.get("changed") or []:
            if f not in changed:
                changed.append(f)
    m = contract.milestones[last - 1]
    end = turns[-1] if turns else {}
    return {"n": last, "title": m.title, "status": m.status, "check": m.check, "changed": changed,
            "passed": bool(end.get("check_passed")), "output": str(end.get("check_output") or "")}


def relevant_files(root: Path, milestone: Milestone, prev: dict | None) -> list[str]:
    """Files this milestone most likely needs, most likely first."""
    files = sorted(progress.snapshot(root))
    text = f"{milestone.title}\n{milestone.instructions}\n{milestone.check}"
    picked: list[str] = []

    def add(f):
        if f in files and f not in picked:
            picked.append(f)

    names: dict[str, int] = {}
    for f in files:
        names[Path(f).name] = names.get(Path(f).name, 0) + 1
    for f in files:  # named in the instructions or the check (by path, or by a file name only one file has)
        name = Path(f).name
        if f in text or (len(name) > 4 and names[name] == 1 and
                         re.search(rf"(?<![\w./]){re.escape(name)}(?!\w|\.\w)", text)):
            add(f)
    tests = set(TEST_NAME.findall(milestone.check))  # cargo test test_add / pytest -k test_add
    if tests:
        for f in _sources(root):
            try:
                body = (root / f).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if any(re.search(rf"\b(fn|def)\s+{re.escape(t)}\b", body) for t in tests):
                add(f)
    for f in (prev or {}).get("changed", []):
        if Path(f).suffix in SOURCE_SUFFIXES or Path(f).name in ("Cargo.toml", "pyproject.toml", "requirements.txt"):
            add(f)
    for f in ("Cargo.toml", "pyproject.toml"):
        add(f)
    return picked


def whole_files(root: Path, files: list[str], budget: int) -> tuple[str, list[str]]:
    out, used, shown = [], 0, []
    for rel in files:
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4000]:
            continue
        text = data.decode("utf-8", errors="replace")
        lang = {".rs": "rust", ".py": "python", ".toml": "toml"}.get(Path(rel).suffix, "")
        numbered = "\n".join(f"{i:>5}  {line}" for i, line in enumerate(text.splitlines(), 1))
        block = f"`{rel}`:\n```{lang}\n{numbered}\n```"
        if used + len(block) > budget:
            continue  # too big for what's left; the map still lists it
        out.append(block)
        shown.append(rel)
        used += len(block)
    return "\n\n".join(out), shown


def build(root: Path, contract: Contract, milestone: Milestone, records: list[dict], budget_tokens: int) -> str:
    """The brief for this milestone ("" when there's nothing to say or budget is 0)."""
    budget = int(budget_tokens * CHARS_PER_TOKEN)
    if budget <= 0:
        return ""
    prev = previous_milestone(contract, milestone, records)
    wanted = relevant_files(root, milestone, prev)
    parts = []
    if prev:
        status = {"done": "finished", "skipped": "was skipped"}.get(prev["status"], "stopped")
        lines = [f"Previous milestone ({prev['n']}. {prev['title']}) {status}."]
        if prev["changed"]:
            lines.append("It changed: " + ", ".join(prev["changed"][:20]) + (" ..." if len(prev["changed"]) > 20 else ""))
        if prev["output"].strip():
            lines.append(f"Its check `{prev['check']}` {'passed' if prev['passed'] else 'failed'}; last output:\n"
                         f"```\n{prev['output'].strip()[-1200:]}\n```")
        parts.append("\n".join(lines))
    cmap = code_map(root, int(budget * MAP_SHARE), first=wanted)
    if cmap:
        parts.append("Code map (functions and types in each source file, with line numbers; read_file a range "
                     f"to see more):\n```\n{cmap}\n```")
    used = sum(len(p) for p in parts)
    body, shown = whole_files(root, wanted, budget - used)
    if shown:
        parts.append("The files this milestone most likely needs, as they are now (no need to read_file them "
                     "again):\n\n" + body)
    return "\n\n".join(parts)
