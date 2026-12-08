"""The lite agent's tools: few, plain, and each result bounded in size.

    run(command, stdin?, timeout?)      a command in the sandbox, run exactly as checks run
    read_file(path, from_line?, to_line?)
    write_file(path, content)
    edit_file(path, old, new)           exact text, must occur once
    search(pattern, path?)              grep over the project's files
    run_check()                         this milestone's check, as the supervisor runs it
    finish(summary) / stuck(tried, found, need)   end the turn

Files are read and written in the project folder directly (it is the same
folder the sandbox mounts); paths may be relative or under the sandbox's
mount point, and may never leave the project or touch Lich's own state.
Commands go through Sandbox.run: a fresh login shell in the project folder,
the same wrapper the checks use, so "it passed when I ran it" means the
check would pass too.
"""

from __future__ import annotations

import base64
import difflib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .contract import OLD_STATE_DIR, STATE_DIR
from .progress import _iter_files

RUN_OUTPUT = 4000        # characters of command output the model sees
READ_LINES = 300         # lines per read_file call
READ_CHARS = 20_000
SEARCH_HITS = 60
RUN_TIMEOUT = 300

TOOL_SPECS = [
    ("run", "Run a shell command (bash) in the project folder, in a fresh shell, the same way the check runs. "
            "Returns the exit code and output; long output keeps its start and end.",
     {"command": ("string", "The command, e.g. `cargo build 2>&1` or `python3 -m pytest -x`"),
      "stdin": ("string", "Optional text to send to the command's standard input (to drive an interactive program)"),
      "timeout": ("integer", f"Optional seconds before it is stopped (default {RUN_TIMEOUT})")},
     ["command"]),
    ("read_file", f"Read a file with line numbers, at most {READ_LINES} lines per call.",
     {"path": ("string", "File path, relative to the project folder"),
      "from_line": ("integer", "Optional first line (1-based)"),
      "to_line": ("integer", "Optional last line")},
     ["path"]),
    ("write_file", "Create a file, or replace a whole file, with this content. Creates folders as needed.",
     {"path": ("string", "File path, relative to the project folder"),
      "content": ("string", "The complete new content of the file")},
     ["path", "content"]),
    ("edit_file", "Replace one exact piece of text in a file. `old` must appear exactly once; copy it "
                  "exactly from read_file output (without the line numbers), with a few lines of context.",
     {"path": ("string", "File path, relative to the project folder"),
      "old": ("string", "The exact text to replace"),
      "new": ("string", "The text to put in its place")},
     ["path", "old", "new"]),
    ("search", "Search the project's files for a regular expression; returns file:line: text.",
     {"pattern": ("string", "Regular expression (or plain text)"),
      "path": ("string", "Optional folder or file to search in, relative to the project folder")},
     ["pattern"]),
    ("run_check", "Run this milestone's check command exactly as the supervisor will judge it.", {}, []),
    ("finish", "Call when the check passes and the milestone is done.",
     {"summary": ("string", "One line: what you did")}, ["summary"]),
    ("stuck", "Call when several different approaches failed and you have no new idea. The user will help.",
     {"tried": ("string", "What you tried"), "found": ("string", "What you found out"),
      "need": ("string", "What you need to go on")},
     ["tried", "found", "need"]),
]

END_TOOLS = ("finish", "stuck")


def tool_schemas(names=None) -> list[dict]:
    out = []
    for name, desc, params, required in TOOL_SPECS:
        if names is not None and name not in names:
            continue
        props = {k: {"type": t, "description": d} for k, (t, d) in params.items()}
        out.append({"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}})
    return out


@dataclass
class ToolResult:
    text: str
    exit_code: int | None = None
    error: bool = False


def cut_middle(text: str, limit: int) -> str:
    """Keep the start and (more of) the end: errors are usually at the end."""
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    dropped = text[head:len(text) - tail]
    return f"{text[:head]}\n... ({dropped.count(chr(10)) + 1} lines, {len(dropped)} characters cut) ...\n{text[-tail:]}"


class Tools:
    def __init__(self, project_dir: Path, sandbox=None, mount_point: str = "/workspace/project",
                 check: Callable[[], object] | None = None, max_timeout: int = 900):
        self.root = Path(project_dir).resolve()
        self.sandbox = sandbox
        self.mount_point = mount_point.rstrip("/")
        self.check = check
        self.max_timeout = max_timeout

    # --- dispatch -----------------------------------------------------------

    def call(self, name: str, args: dict) -> ToolResult:
        fn = getattr(self, f"t_{name}", None)
        if fn is None or name in END_TOOLS:
            return ToolResult(f"error: unknown tool {name!r}. Tools: run, read_file, write_file, edit_file, "
                              "search, run_check, finish, stuck.", error=True)
        try:
            return fn(**{k: v for k, v in (args or {}).items() if v is not None})
        except TypeError as exc:
            return ToolResult(f"error: bad arguments for {name}: {exc}", error=True)
        except _ToolError as exc:
            return ToolResult(f"error: {exc}", error=True)
        except OSError as exc:
            return ToolResult(f"error: {type(exc).__name__}: {exc}", error=True)

    # --- paths --------------------------------------------------------------

    def _path(self, raw: str, must_exist: bool = True, writing: bool = False) -> Path:
        raw = str(raw or "").strip()
        if not raw:
            raise _ToolError("no path given")
        if raw.startswith(self.mount_point + "/") or raw == self.mount_point:
            raw = raw[len(self.mount_point):].lstrip("/") or "."
        elif raw.startswith("/"):
            raise _ToolError(f"{raw} is outside the project folder; use a path relative to it")
        target = (self.root / raw).resolve()
        if target != self.root and self.root not in target.parents:
            raise _ToolError(f"{raw} is outside the project folder")
        rel = target.relative_to(self.root).parts
        if rel and rel[0] in (STATE_DIR, OLD_STATE_DIR):
            raise _ToolError(f"{rel[0]}/ is the supervisor's own state; leave it alone")
        if writing and rel and rel[0] == ".git":
            raise _ToolError(".git is managed by the supervisor")
        if must_exist and not target.exists():
            hint = self._similar(raw)
            raise _ToolError(f"{raw} does not exist" + (f". Did you mean: {', '.join(hint)}?" if hint else ""))
        return target

    def _similar(self, raw: str) -> list[str]:
        names = [p.relative_to(self.root).as_posix() for p in _iter_files(self.root)]
        return difflib.get_close_matches(raw, names, n=3, cutoff=0.5)

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix() or "."

    # --- tools ----------------------------------------------------------------

    def t_run(self, command: str, stdin: str = "", timeout: int = RUN_TIMEOUT) -> ToolResult:
        if self.sandbox is None:
            raise _ToolError("no sandbox to run commands in")
        command = str(command or "").strip()
        if not command:
            raise _ToolError("empty command")
        try:
            timeout = max(1, min(int(timeout), self.max_timeout))
        except (TypeError, ValueError):
            timeout = RUN_TIMEOUT
        if stdin:
            data = base64.b64encode(str(stdin).encode()).decode()
            command = f"printf %s {data} | base64 -d | {{\n{command}\n}}"
        res = self.sandbox.run(command, timeout, keep=None)
        if getattr(res, "infra", ""):
            return ToolResult(f"error: the sandbox could not run the command: {res.infra}", -1, error=True)
        out = (res.output or "").rstrip()
        head = f"exit code {res.exit_code} ({res.seconds:.1f}s)"
        return ToolResult(f"{head}\n{cut_middle(out, RUN_OUTPUT)}" if out else f"{head}, no output", res.exit_code)

    def t_read_file(self, path: str, from_line: int = 1, to_line: int = 0) -> ToolResult:
        target = self._path(path)
        if target.is_dir():
            return self._listing(target)
        data = target.read_bytes()
        if b"\x00" in data[:4000]:
            return ToolResult(f"{self._rel(target)} is a binary file ({len(data)} bytes)")
        lines = data.decode("utf-8", errors="replace").split("\n")
        start = max(1, int(from_line or 1))
        end = min(len(lines), int(to_line) if to_line else start + READ_LINES - 1, start + READ_LINES - 1)
        body, used = [], 0
        for n in range(start, end + 1):
            line = f"{n:>5}  {lines[n - 1]}"
            if used + len(line) > READ_CHARS:
                end = n - 1
                break
            body.append(line)
            used += len(line) + 1
        more = f"\n(lines {start}-{end} of {len(lines)}; read on with from_line={end + 1})" if end < len(lines) else ""
        return ToolResult("\n".join(body) + more if body else f"{self._rel(target)} is empty")

    def _listing(self, folder: Path) -> ToolResult:
        files = [p for p in _iter_files(self.root) if folder == self.root or folder in p.parents]
        names = sorted(p.relative_to(self.root).as_posix() for p in files)
        shown = names[:200]
        more = f"\n... and {len(names) - 200} more" if len(names) > 200 else ""
        return ToolResult(f"{self._rel(folder)} is a folder:\n" + ("\n".join(shown) or "(empty)") + more)

    def t_write_file(self, path: str, content: str) -> ToolResult:
        target = self._path(path, must_exist=False, writing=True)
        if target.is_dir():
            raise _ToolError(f"{path} is a folder")
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        lines = str(content).count("\n") + (0 if str(content).endswith("\n") or not content else 1)
        return ToolResult(f"{'replaced' if existed else 'created'} {self._rel(target)} ({lines} lines)")

    def t_edit_file(self, path: str, old: str, new: str) -> ToolResult:
        target = self._path(path, writing=True)
        text = target.read_text(encoding="utf-8", errors="replace")
        old, new = str(old), str(new)
        if not old:
            raise _ToolError("`old` is empty; to write a whole file use write_file")
        count = text.count(old)
        if count == 1:
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            line = text[: text.index(old)].count("\n") + 1
            return ToolResult(f"edited {self._rel(target)} at line {line}")
        if count > 1:
            lines = [text[:m.start()].count("\n") + 1 for m in re.finditer(re.escape(old), text)][:10]
            raise _ToolError(f"`old` appears {count} times in {self._rel(target)} (lines {lines}); "
                             "include more surrounding lines so it matches once")
        raise _ToolError(f"`old` was not found in {self._rel(target)}." + _closest(text, old))

    def t_search(self, pattern: str, path: str = ".") -> ToolResult:
        base = self._path(path or ".")
        try:
            rx = re.compile(str(pattern))
        except re.error:
            rx = re.compile(re.escape(str(pattern)))
        files = [base] if base.is_file() else [p for p in _iter_files(self.root) if base == self.root or base in p.parents]
        hits = []
        for f in sorted(files):
            try:
                data = f.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:4000] or len(data) > 2_000_000:
                continue
            for n, line in enumerate(data.decode("utf-8", errors="replace").split("\n"), 1):
                if rx.search(line):
                    hits.append(f"{self._rel(f)}:{n}: {line.strip()[:200]}")
                    if len(hits) > SEARCH_HITS:
                        break
            if len(hits) > SEARCH_HITS:
                break
        if not hits:
            return ToolResult("no matches")
        more = f"\n(more than {SEARCH_HITS} matches; narrow the pattern or path)" if len(hits) > SEARCH_HITS else ""
        return ToolResult("\n".join(hits[:SEARCH_HITS]) + more)

    def t_run_check(self) -> ToolResult:
        if self.check is None:
            raise _ToolError("no check for this task")
        res = self.check()
        if getattr(res, "infra", ""):
            return ToolResult(f"error: the sandbox could not run the check: {res.infra}", -1, error=True)
        verdict = "PASSES" if res.passed else "FAILS"
        out = (res.output or "").rstrip()
        return ToolResult(f"The check {verdict} (exit code {res.exit_code}).\n{cut_middle(out, RUN_OUTPUT)}",
                          res.exit_code)


class _ToolError(Exception):
    pass


def _closest(text: str, old: str) -> str:
    """Where `old` probably was meant to match, so the model can fix its edit."""
    lines, want = text.split("\n"), old.split("\n")
    size = max(1, len(want))
    best, best_at = 0.0, -1
    probe = "\n".join(want)
    for i in range(0, max(1, len(lines) - size + 1)):
        ratio = difflib.SequenceMatcher(None, "\n".join(lines[i:i + size]), probe).quick_ratio()
        if ratio > best:
            best, best_at = ratio, i
    if best_at < 0 or best < 0.5:
        return " Read the file again and copy the text exactly."
    lo, hi = max(0, best_at - 2), min(len(lines), best_at + size + 2)
    snippet = "\n".join(f"{n + 1:>5}  {lines[n]}" for n in range(lo, hi))
    return (f" The closest text is at lines {best_at + 1}-{best_at + size} (check spaces, indentation and "
            f"punctuation):\n{snippet}")
