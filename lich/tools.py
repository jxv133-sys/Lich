"""The lite agent's tools: few, plain, and each result bounded in size.

    run(command, stdin?, timeout?)      a command in the sandbox, run exactly as checks run
    read_file(path, from_line?, to_line?)
    write_file(path, content)
    edit_file(path, old, new)           exact text, must occur once
    search(pattern, path?)              grep over the project's files
    run_check()                         this milestone's check, as the supervisor runs it
    diagnostics(target?)                compiler errors only, one each, with the suggested fix
    symbols(name)                       where a function/type is defined and used
    diff(path?) / revert(path)          changes since the milestone began; undo one file's
    run_windows(command)                a command on the user's Windows PC (when one is set up)
    docs(name)                          docs of a library/package/function installed in the sandbox
    fetch_url(url)                      a public web page as text (when agent_web is on)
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
from .progress import _iter_files, vendored_libraries

RUN_OUTPUT = 4000        # characters of command output the model sees
READ_LINES = 300         # lines per read_file call
READ_CHARS = 20_000
SEARCH_HITS = 60
RUN_TIMEOUT = 300
DOCS_OUTPUT = 6000
WEB_OUTPUT = 6000

# Finds the docs for `$1` in the sandbox: Rust crates in the cargo registry (the
# doc comments above an item, or the crate's README and top-level docs), Python
# through pydoc, npm packages from node_modules, Go through `go doc`.
DOCS_SCRIPT = r"""
name="$1"; lang="$2"
if [ -z "$lang" ]; then
  if [ -f Cargo.toml ]; then lang=rust; elif [ -f package.json ]; then lang=node; elif [ -f go.mod ]; then lang=go; else lang=python; fi
fi
case "$lang" in
rust)
  crate="${name%%::*}"; item=""; [ "$crate" != "$name" ] && item="${name##*::}"
  reg="${CARGO_HOME:-$HOME/.cargo}/registry/src"
  dir=$(ls -d "$reg"/*/"$crate"-[0-9]* "$reg"/*/"${crate//_/-}"-[0-9]* 2>/dev/null | sort -V | tail -1)
  if [ -z "$dir" ]; then
    case "$crate" in std|core|alloc) echo "std docs: run \`rustup doc --path\` or read the source under \$(rustc --print sysroot)/lib/rustlib/src (if rust-src is installed)";; esac
    echo "crate '$crate' is not in the cargo registry here. Add it to Cargo.toml and run \`cargo fetch\` first."; exit 1
  fi
  echo "# $(basename "$dir")"
  if [ -n "$item" ]; then
    grep -rn -B12 -A3 -E "pub (async )?(unsafe )?(fn|struct|enum|trait|type|const|static|mod) +$item\b|macro_rules! +$item\b" "$dir/src" 2>/dev/null | head -150 \
      || { echo "'$item' not found in $(basename "$dir")/src. Public items:"; grep -rhoE "pub (fn|struct|enum|trait) +[A-Za-z_0-9]+" "$dir/src" | sort -u | head -80; }
  else
    for f in "$dir"/README*; do [ -f "$f" ] && { head -80 "$f"; break; }; done
    echo; echo "## top-level docs"; grep -h '^//!' "$dir/src/lib.rs" 2>/dev/null | head -60
    echo; echo "## public items in lib.rs"; grep -hoE "pub (fn|struct|enum|trait|mod|use) +[A-Za-z_0-9:{}, ]+" "$dir/src/lib.rs" 2>/dev/null | head -60
  fi ;;
python)
  python3 -c 'import pydoc,sys
try:
    print(pydoc.render_doc(sys.argv[1], renderer=pydoc.plaintext))
except Exception as e:
    print(f"no Python docs for {sys.argv[1]!r}: {e}. Is it installed (pip install ...)?"); sys.exit(1)' "$name" ;;
node)
  pkg="${name%%.*}"; d="node_modules/$pkg"
  [ -d "$d" ] || { echo "no node_modules/$pkg here: npm install it first"; exit 1; }
  for f in "$d"/README*; do [ -f "$f" ] && { head -120 "$f"; break; }; done
  t=$(ls "$d"/index.d.ts "$d"/*.d.ts 2>/dev/null | head -1); [ -n "$t" ] && { echo; echo "## $t"; head -120 "$t"; } ;;
go) go doc "$name" 2>&1 | head -200 ;;
*) echo "unknown language '$lang' (rust, python, node or go)"; exit 1 ;;
esac
"""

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
    ("diagnostics", "Build the project and list only the compiler's errors (each once, with file:line and the "
                    "compiler's suggested fix), then warnings. Cheaper and clearer than reading build output.",
     {"target": ("string", "Optional: `windows` to build for x86_64-pc-windows-gnu (Rust)")}, []),
    ("symbols", "Find where a function, type, trait, class or constant is defined (with its signature) "
                "and where it is used.",
     {"name": ("string", "The name, e.g. `add`, `Store` or `Store::add`")}, ["name"]),
    ("diff", "Show what changed in the project since this milestone began (unified diff).",
     {"path": ("string", "Optional: one file or folder")}, []),
    ("revert", "Undo all changes to one file since this milestone began (a file that was added is deleted).",
     {"path": ("string", "The file to put back")}, ["path"]),
    ("run_windows", "Run a cmd.exe command on the user's real Windows PC, in a fresh copy of the project folder "
                    "(sources plus every .exe/.dll under target\\, not cargo's deps/build dirs). Build first in the sandbox "
                    "with `cargo build --target x86_64-pc-windows-gnu`. Use backslashes, no bash.",
     {"command": ("string", "e.g. `target\\x86_64-pc-windows-gnu\\debug\\todo.exe list`"),
      "timeout": ("integer", f"Optional seconds before it is stopped (default {RUN_TIMEOUT})")},
     ["command"]),
    ("docs", "Look up the documentation of a library, package or function installed in the sandbox, from its "
             "source (Rust crates in the cargo registry, Python via pydoc, npm packages, Go). Check an API here "
             "instead of guessing its signature.",
     {"name": ("string", "e.g. `serde_json`, `serde_json::from_str`, `json.loads`, `express`"),
      "lang": ("string", "Optional: rust, python, node or go (default: from the project's files)")}, ["name"]),
    ("fetch_url", "Read a public web page as plain text (docs, an error message's explanation, a spec). "
                  "Only for what docs can't answer; the sandbox's own tools come first.",
     {"url": ("string", "An http(s) URL, e.g. https://docs.rs/serde_json/latest/serde_json/fn.from_str.html")},
     ["url"]),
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
                 check: Callable[[], object] | None = None, max_timeout: int = 900,
                 baseline: dict[str, bytes] | None = None,
                 windows: Callable[[str, int], object] | None = None, web: bool = False):
        """`baseline`: the project's files when the milestone began (take_baseline), for diff/revert.
        `windows`: runs a command on the Windows PC (command, timeout) -> CheckResult; None = no PC."""
        self.root = Path(project_dir).resolve()
        self.sandbox = sandbox
        self.mount_point = mount_point.rstrip("/")
        self.check = check
        self.max_timeout = max_timeout
        self.baseline = baseline
        self.windows = windows
        self.web = web

    def names(self) -> list[str]:
        """The tools this conversation offers (run_windows only with a Windows PC, diff/revert only with a baseline)."""
        out = []
        for name, *_ in TOOL_SPECS:
            if name == "run_windows" and self.windows is None:
                continue
            if name in ("diff", "revert") and self.baseline is None:
                continue
            if name == "fetch_url" and not self.web:
                continue
            out.append(name)
        return out

    # --- dispatch -----------------------------------------------------------

    def call(self, name: str, args: dict) -> ToolResult:
        fn = getattr(self, f"t_{name}", None)
        if fn is None or name in END_TOOLS or name not in self.names():
            return ToolResult(f"error: unknown tool {name!r}. Tools: {', '.join(self.names())}.", error=True)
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
        names = [p.relative_to(self.root).as_posix() for p in _iter_files(self.root, vendored=True)]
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
        if res.exit_code == 141 and "|" in command:
            head += (" (141 = a command in the pipe was cut off because a later one, like head or grep -q, "
                     "stopped reading: usually harmless; the output below is what you asked for)")
        return ToolResult(f"{head}\n{cut_middle(out, RUN_OUTPUT)}" if out else f"{head}, no output", res.exit_code)

    def t_read_file(self, path: str, from_line: int = 1, to_line: int = 0, **other) -> ToolResult:
        # Names other agents use for the same thing (offset/limit, start_line/end_line...).
        for key in ("offset", "start_line", "line_start", "start", "line"):
            if key in other:
                from_line = other.pop(key)
        for key in ("end_line", "line_end", "end"):
            if key in other:
                to_line = other.pop(key)
        if "limit" in other or "lines" in other:
            count = other.pop("limit", None) or other.pop("lines", None)
            try:
                to_line = max(1, int(from_line or 1)) + int(count) - 1
            except (TypeError, ValueError):
                pass
        if other:
            raise _ToolError(f"read_file takes path, from_line and to_line (not {', '.join(other)})")
        try:
            from_line, to_line = int(from_line or 1), int(to_line or 0)
        except (TypeError, ValueError):
            raise _ToolError("from_line and to_line are line numbers") from None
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
        names = sorted(p.relative_to(self.root).as_posix() for p in _iter_files(folder))
        shown = names[:200]
        more = f"\n... and {len(names) - 200} more" if len(names) > 200 else ""
        libs = [f"{lib}/ (vendored library, {n} files; list it to see them)"
                for lib, (n, _) in sorted(vendored_libraries(self.root).items())
                if folder == self.root or folder in (self.root / lib).parents]
        if libs:
            more += "\n" + "\n".join(libs)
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
        files = [base] if base.is_file() else list(_iter_files(base))  # vendored code only when searched in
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


    # --- diagnostics ----------------------------------------------------------

    def t_diagnostics(self, target: str = "") -> ToolResult:
        if self.sandbox is None:
            raise _ToolError("no sandbox to build in")
        if (self.root / "Cargo.toml").exists():
            flag = " --target x86_64-pc-windows-gnu" if "win" in str(target).lower() else ""
            res = self.sandbox.run(f"cargo build --all-targets --message-format=json{flag} 2>/dev/null", self.max_timeout, keep=None)
            if getattr(res, "infra", ""):
                return ToolResult(f"error: the sandbox could not build: {res.infra}", -1, error=True)
            return ToolResult(rust_diagnostics(res.output or "", res.exit_code), res.exit_code)
        make = next((f for f in ("Makefile", "makefile", "CMakeLists.txt") if (self.root / f).exists()), None)
        if make:
            cmd = ("make -k 2>&1" if make != "CMakeLists.txt"
                   else "cmake -S . -B build >/dev/null 2>&1; cmake --build build -- -k 2>&1")
            res = self.sandbox.run(cmd, self.max_timeout, keep=None)
            if getattr(res, "infra", ""):
                return ToolResult(f"error: the sandbox could not build: {res.infra}", -1, error=True)
            return ToolResult(gcc_diagnostics(res.output or "", res.exit_code, cmd), res.exit_code)
        if any(self.root.glob("*.py")) or any(self.root.glob("*/*.py")) or (self.root / "pyproject.toml").exists():
            res = self.sandbox.run("python3 -m compileall -q -x '/(\\.[^/]+|venv|build|dist|target|node_modules)/' . 2>&1", self.max_timeout, keep=None)
            if getattr(res, "infra", ""):
                return ToolResult(f"error: the sandbox could not run Python: {res.infra}", -1, error=True)
            out = (res.output or "").strip()
            if res.exit_code == 0 and not out:
                return ToolResult("No syntax errors in the Python files. (Python only finds other errors when the code "
                                  "runs: use run_check or run the tests.)", 0)
            return ToolResult(cut_middle(out, RUN_OUTPUT), res.exit_code)
        return ToolResult("No Cargo.toml or Python files: nothing to build. Use run for other build tools.")

    # --- looking things up ------------------------------------------------------

    def t_docs(self, name: str, lang: str = "") -> ToolResult:
        if self.sandbox is None:
            raise _ToolError("no sandbox to look in")
        name, lang = str(name or "").strip(), str(lang or "").strip().lower()
        if not name or not re.fullmatch(r"[A-Za-z0-9_.:@/\-]+", name):
            raise _ToolError("give a library or item name like `serde_json::from_str` or `json.loads`")
        if lang and lang not in ("rust", "python", "node", "go"):
            raise _ToolError("lang must be rust, python, node or go")
        import shlex

        cmd = f"bash -c {shlex.quote(DOCS_SCRIPT)} docs {shlex.quote(name)} {shlex.quote(lang)}"
        res = self.sandbox.run(cmd, 60, keep=None)
        if getattr(res, "infra", ""):
            return ToolResult(f"error: the sandbox could not look it up: {res.infra}", -1, error=True)
        out = (res.output or "").strip() or "(nothing found)"
        return ToolResult(cut_middle(out, DOCS_OUTPUT), res.exit_code)

    def t_fetch_url(self, url: str) -> ToolResult:
        from .ideas import fetch_url

        text = fetch_url(str(url or ""))
        failed = text.startswith("error:")
        return ToolResult(cut_middle(text, WEB_OUTPUT), 1 if failed else 0, error=failed)

    # --- symbols ----------------------------------------------------------------

    def t_symbols(self, name: str) -> ToolResult:
        name = str(name or "").strip()
        parts = [p for p in re.split(r"::|\.", name) if p]
        if not parts or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parts[-1]):
            raise _ToolError("give a plain name, e.g. `add`, `Store` or `Store::add`")
        owner, base = (parts[-2] if len(parts) > 1 else ""), parts[-1]
        word = re.escape(base)
        define = re.compile(rf"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+|extern\s+\"[^\"]*\"\s+)*"
                            rf"(?:fn|struct|enum|trait|type|const|static|mod|union|macro_rules!)\s+{word}\b"
                            rf"|^\s*(?:async\s+)?(?:def|class)\s+{word}\b"
                            rf"|^(?:typedef\s+)?(?:struct|enum|union|class)\s+{word}\b"          # C/C++ types
                            rf"|^\}}\s*{word}\s*;"                                              # } Name; after a typedef
                            rf"|^#define\s+{word}\b"
                            rf"|^(?!(?:return|if|else|for|while|switch|case)\b)[A-Za-z_][\w\s\*&:<>,]*?\b{word}\s*\("  # C functions
                            rf"|^func\s+(?:\([^)]*\)\s*)?{word}\b|^type\s+{word}\b"          # Go
                            rf"|^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?|class)\s+{word}\b"  # JS/TS
                            rf"|^(?:export\s+)?(?:const|let|var)\s+{word}\s*="
                            rf"|^{word}\s*(?::[^=]*)?=(?!=)")  # Python module-level names
        impl = re.compile(rf"^\s*impl\b.*\b{word}\b")
        use = re.compile(rf"\b{word}\b")
        defs, uses = [], []
        for f in sorted(_iter_files(self.root)):
            if f.suffix not in SOURCE_SUFFIXES:
                continue
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").split("\n")
            except OSError:
                continue
            in_owner = ""  # the impl/class block we're in, to tell Store::add from Other::add
            for n, line in enumerate(lines, 1):
                head = re.match(r"^(?:impl\b.*?\b(\w+)\s*(?:<[^{]*)?\{?\s*$|class\s+(\w+))", line)
                if head:
                    in_owner = head.group(1) or head.group(2) or ""
                where = f"{self._rel(f)}:{n}: {line.strip()[:200]}"
                if define.search(line) or impl.search(line):
                    if not owner or in_owner == owner or impl.search(line):
                        defs.append(where)
                elif use.search(line) and len(uses) <= SEARCH_HITS:
                    uses.append(where)
        if not defs and not uses:
            return ToolResult(f"`{name}` is not defined or used in the project's .rs/.py files. "
                              "If it comes from a library, read the library's source or docs with run.")
        out = ["Defined:" if defs else f"No definition of `{name}` in the project (a library's, or not written yet).",
               *defs[:20]]
        if uses:
            out += ["", f"Used ({len(uses) if len(uses) <= SEARCH_HITS else 'more than ' + str(SEARCH_HITS)}):", *uses[:40]]
        return ToolResult("\n".join(out))

    # --- diff / revert ------------------------------------------------------------

    def _now(self) -> dict[str, bytes]:
        return take_baseline(self.root)

    def t_diff(self, path: str = "") -> ToolResult:
        base, now = self.baseline or {}, self._now()
        prefix = ""
        if path:
            target = self._path(path, must_exist=False)
            prefix = self._rel(target)
        keys = sorted(k for k in set(base) | set(now)
                      if base.get(k) != now.get(k) and (not prefix or prefix == "." or k == prefix or k.startswith(prefix + "/")))
        if not keys:
            return ToolResult("No changes since this milestone began." if not path else f"{path}: unchanged since this milestone began.")
        chunks, summary = [], []
        for k in keys:
            old, new = base.get(k), now.get(k)
            state = "added" if old is None else "deleted" if new is None else "changed"
            summary.append(f"{state}: {k}")
            if (old and b"\x00" in old[:4000]) or (new and b"\x00" in new[:4000]):
                chunks.append(f"Binary file {k} {state}")
                continue
            a = (old or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            b = (new or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            chunks.append("".join(difflib.unified_diff(a, b, f"a/{k}" if old is not None else "/dev/null",
                                                       f"b/{k}" if new is not None else "/dev/null", n=2)))
        text = "\n".join(summary) + "\n\n" + "\n".join(c.rstrip("\n") for c in chunks)
        return ToolResult(cut_middle(text, RUN_OUTPUT * 2))

    def t_revert(self, path: str) -> ToolResult:
        target = self._path(path, must_exist=False, writing=True)
        rel = self._rel(target)
        if target.is_dir():
            raise _ToolError(f"{rel} is a folder; revert one file at a time (diff shows which changed)")
        base = self.baseline or {}
        if rel in base:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base[rel])
            return ToolResult(f"{rel} is back as it was when this milestone began.")
        if target.exists():
            target.unlink()
            return ToolResult(f"{rel} did not exist when this milestone began; deleted it.")
        raise _ToolError(f"{rel} didn't exist then and doesn't now")

    # --- the Windows PC -------------------------------------------------------------

    def t_run_windows(self, command: str, timeout: int = RUN_TIMEOUT) -> ToolResult:
        if self.windows is None:
            raise _ToolError("no Windows PC is set up")
        command = str(command or "").strip()
        if not command:
            raise _ToolError("empty command")
        try:
            timeout = max(1, min(int(timeout), self.max_timeout))
        except (TypeError, ValueError):
            timeout = RUN_TIMEOUT
        res = self.windows(command, timeout)
        if getattr(res, "infra", ""):
            return ToolResult(f"error: the Windows PC could not run it: {res.infra}", -1, error=True)
        out = (res.output or "").rstrip()
        head = f"exit code {res.exit_code} on Windows ({res.seconds:.1f}s)"
        return ToolResult(f"{head}\n{cut_middle(out, RUN_OUTPUT)}" if out else f"{head}, no output", res.exit_code)


from .brief import SOURCE_SUFFIXES  # noqa: E402  (the languages the code map knows)
BASELINE_FILE_LIMIT = 2_000_000    # bigger files aren't kept (or diffed)
BASELINE_TOTAL_LIMIT = 100_000_000


def take_baseline(root: Path) -> dict[str, bytes]:
    """The project's files as they are now (for diff/revert): path -> bytes."""
    root = Path(root).resolve()
    out, total = {}, 0
    for f in _iter_files(root):
        rel = f.relative_to(root)
        if rel.parts and rel.parts[0] in (STATE_DIR, OLD_STATE_DIR):
            continue
        try:
            if f.stat().st_size > BASELINE_FILE_LIMIT:
                continue
            data = f.read_bytes()
        except OSError:
            continue
        total += len(data)
        if total > BASELINE_TOTAL_LIMIT:
            break
        out[rel.as_posix()] = data
    return out


_GCC = re.compile(r"^(?P<where>[^\s:][^:]*:\d+(?::\d+)?): (?P<level>(?:fatal )?error|warning): (?P<msg>.*)$")
_LINK = re.compile(r"(undefined reference to .*|cannot find -l\S+|multiple definition of .*)")


def gcc_diagnostics(output: str, exit_code: int | None, cmd: str) -> str:
    """gcc/clang/ld output -> each error once (with the compiler's note/hint lines), then warnings."""
    errors, warnings, seen = [], [], set()
    lines = output.splitlines()
    for i, line in enumerate(lines):
        m = _GCC.match(line.strip())
        link = None if m else _LINK.search(line)
        if not m and not link:
            continue
        if m:
            level = "error" if "error" in m["level"] else "warning"
            text = f"{m['where']}: {m['level']}: {m['msg']}"
            key = (level, m["where"], m["msg"])
        else:
            level, text, key = "error", f"linker: {link.group(1)}", ("link", link.group(1), "")
        if key in seen:
            continue
        seen.add(key)
        for extra in lines[i + 1:i + 4]:  # "note: ..." / "hint" lines right after
            if re.search(r": note: |^\s+\|\s+\^|did you mean", extra):
                text += f"\n    {extra.strip()[:300]}"
        (errors if level == "error" else warnings).append(text)
    if not errors and not warnings:
        if exit_code:
            return f"`{cmd}` failed (exit {exit_code}) without compiler messages. Its output ends:\n" + cut_middle(output.strip(), RUN_OUTPUT // 2)
        return "Builds cleanly: no errors, no warnings."
    out = [f"{len(errors)} error{'s' if len(errors) != 1 else ''}, {len(warnings)} warning{'s' if len(warnings) != 1 else ''} (from `{cmd}`)."]
    if errors:
        out += ["", "Errors (fix the first one first; later ones are often caused by it):", *errors[:15]]
    if warnings:
        out += ["", "Warnings:", *warnings[:8 if errors else 20]]
    if any("No such file or directory" in e and "#include" in e or ".h: No such file" in e for e in errors):
        out += ["", "A header is missing: install the library's -dev package (apt-get install -y ...) and put that "
                "command in .lich-setup.sh so a fresh sandbox has it too."]
    return cut_middle("\n".join(out), RUN_OUTPUT * 2)


def rust_diagnostics(output: str, exit_code: int | None) -> str:
    """cargo's JSON messages -> each error once (file:line, message, the compiler's help and fix), then warnings."""
    import json

    errors, warnings, seen = [], [], set()
    finished = None
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("reason") == "build-finished":
            finished = msg.get("success")
            continue
        if msg.get("reason") != "compiler-message":
            continue
        m = msg.get("message") or {}
        level = m.get("level", "")
        if level not in ("error", "warning") or m.get("message", "").startswith(("aborting due to", "could not compile")):
            continue
        if level == "warning" and re.match(r"\d+ warnings? emitted|.*generated \d+ warnings?", m.get("message", "")):
            continue
        span = next((sp for sp in m.get("spans") or [] if sp.get("is_primary")), (m.get("spans") or [None])[0])
        where = f"{span['file_name']}:{span['line_start']}:{span['column_start']}" if span else "(no location)"
        code = (m.get("code") or {}).get("code") or ""
        key = (level, code, where, m.get("message"))
        if key in seen:
            continue
        seen.add(key)
        text = f"{where}: {level}{f'[{code}]' if code else ''}: {m.get('message', '')}"
        if span and span.get("label"):
            text += f"\n    {span['label']}"
        for child in m.get("children") or []:
            fix = next((sp.get("suggested_replacement") for sp in child.get("spans") or []
                        if sp.get("suggested_replacement") is not None), None)
            note = child.get("message", "")
            if fix is not None:
                sp = next(sp for sp in child["spans"] if sp.get("suggested_replacement") is not None)
                note += f" -> at {sp['file_name']}:{sp['line_start']}: `{fix.strip()[:200]}`"
            if note and child.get("level") in ("help", "note"):
                text += f"\n    {child['level']}: {note[:400]}"
        (errors if level == "error" else warnings).append(text)
    if not errors and not warnings:
        if finished is False or (finished is None and exit_code):
            return ("The build failed without compiler messages (a dependency, Cargo.toml or the linker?). "
                    "Run `cargo build 2>&1` to see why.")
        return "Builds cleanly: no errors, no warnings."
    out = [f"{len(errors)} error{'s' if len(errors) != 1 else ''}, {len(warnings)} warning{'s' if len(warnings) != 1 else ''}."]
    if errors:
        out += ["", "Errors (fix the first one first; later ones are often caused by it):", *errors[:15]]
        if len(errors) > 15:
            out.append(f"... and {len(errors) - 15} more errors")
    if warnings:
        out += ["", "Warnings:", *warnings[:8 if errors else 20]]
        if len(warnings) > (8 if errors else 20):
            out.append(f"... and {len(warnings) - (8 if errors else 20)} more warnings")
    return cut_middle("\n".join(out), RUN_OUTPUT * 2)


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
