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
SOURCE_SUFFIXES = {".rs", ".py", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".go", ".js", ".ts", ".mjs"}
C_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"}
MANIFESTS = ("Cargo.toml", "pyproject.toml", "requirements.txt", "Makefile", "makefile", "CMakeLists.txt",
             "meson.build", "go.mod", "package.json")
MAP_SHARE = 0.3  # of the brief's budget; the rest is for whole files

RUST_SIG = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|const\s+|unsafe\s+)*"
    r"(fn|struct|enum|trait|impl|mod|type)\b[^;{]*")
PY_SIG = re.compile(r"^\s*(?:async\s+)?(def|class)\s+.*?(?=:\s*(?:#.*)?$|$)")
# C/C++: top-level functions (definitions and prototypes), types and function-like macros.
C_SIG = re.compile(r"^(?:(?:typedef\s+)?(?:struct|enum|union|class)\s+\w+\s*(?:\{|:|$)"
                   r"|#define\s+\w+\("
                   r"|(?!(?:return|if|else|for|while|switch|case|do|goto)\b)[A-Za-z_][\w\s\*&:<>,]*?\b[A-Za-z_]\w*\s*\([^;{]*\)?\s*(?:const\s*)?[;{]?\s*$)")
GO_SIG = re.compile(r"^(?:func|type)\s+[^{]*")
JS_SIG = re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?\s+\w+[^{]*|class\s+\w+[^{]*"
                    r"|(?:const|let)\s+\w+\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>)")
TEST_NAME = re.compile(r"\b(test_\w+|\w+_test)\b")


def signatures(path: Path, text: str) -> list[str]:
    rx = {".rs": RUST_SIG, ".py": PY_SIG, ".go": GO_SIG, ".js": JS_SIG, ".ts": JS_SIG, ".mjs": JS_SIG}.get(
        path.suffix, C_SIG if path.suffix in C_SUFFIXES else PY_SIG)
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        m = rx.match(line)
        if m:
            sig = re.sub(r"\s+", " ", m.group(0)).strip().rstrip("{ ").rstrip()
            indent = "  " if line[:1].isspace() else ""
            out.append(f"  {n:>5}: {indent}{sig}")
    return out


def _sources(root: Path) -> list[str]:
    return sorted(f for f in progress.snapshot(root) if not f.endswith("/") and Path(f).suffix in SOURCE_SUFFIXES)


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
    files = sorted(f for f in progress.snapshot(root) if not f.endswith("/"))  # not vendored libraries
    text = f"{milestone.title}\n{milestone.instructions}\n{milestone.check}"
    picked: list[str] = []

    def add(f):
        if f in files and f not in picked:
            picked.append(f)
            p = Path(f)
            if p.suffix in C_SUFFIXES:  # a C/C++ file comes with its header (or source), right after it
                for other in files:
                    q = Path(other)
                    if q.stem == p.stem and q.suffix in C_SUFFIXES and other not in picked:
                        picked.append(other)

    names: dict[str, int] = {}
    for f in files:
        names[Path(f).name] = names.get(Path(f).name, 0) + 1
    for f in files:  # named in the instructions or the check (by path, or by a file name only one file has)
        name = Path(f).name
        if f in text or (len(name) >= 4 and names[name] == 1 and
                         re.search(rf"(?<![\w./]){re.escape(name)}(?!\w|\.\w)", text)):
            add(f)
    tests = set(TEST_NAME.findall(milestone.check))  # cargo test test_add / pytest -k test_add
    if tests:
        for f in _sources(root):
            try:
                body = (root / f).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if any(re.search(rf"(?m)\b(?:fn|def|func)\s+{re.escape(t)}\b|^[\w \t\*]*\b{re.escape(t)}\s*\([^;]*$", body)
                   for t in tests):
                add(f)
    for f in (prev or {}).get("changed", []):
        if Path(f).suffix in SOURCE_SUFFIXES or Path(f).name in MANIFESTS:
            add(f)
    for f in MANIFESTS:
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


# --- what the sandbox lacks -------------------------------------------------------

INCLUDE = re.compile(r'^\s*#\s*include\s*<([\w./+-]+)>', re.MULTILINE)
# A few common headers -> the Debian package that has them (a hint, not a rule).
HEADER_PACKAGES = {
    "jpeglib.h": "libjpeg-dev", "png.h": "libpng-dev", "zlib.h": "zlib1g-dev", "curl/curl.h": "libcurl4-openssl-dev",
    "openssl/ssl.h": "libssl-dev", "sqlite3.h": "libsqlite3-dev", "ncurses.h": "libncurses-dev",
    "curses.h": "libncurses-dev", "SDL2/SDL.h": "libsdl2-dev", "SDL.h": "libsdl2-dev", "GL/gl.h": "libgl-dev",
    "X11/Xlib.h": "libx11-dev", "readline/readline.h": "libreadline-dev", "yaml.h": "libyaml-dev",
    "uv.h": "libuv1-dev", "ffi.h": "libffi-dev", "lzma.h": "liblzma-dev", "bzlib.h": "libbz2-dev",
    "tiffio.h": "libtiff-dev", "gif_lib.h": "libgif-dev", "webp/decode.h": "libwebp-dev",
}


def includes(root: Path, limit: int = 80) -> list[str]:
    """System headers (#include <...>) the project's C/C++ files use."""
    found: list[str] = []
    # headers the project carries itself (a vendored jpeglib.h, say) aren't missing
    own = {p.name for p in progress._iter_files(root, vendored=True) if p.suffix in C_SUFFIXES}
    for rel in _sources(root):
        if Path(rel).suffix not in C_SUFFIXES:
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for h in INCLUDE.findall(text):
            if h not in found and Path(h).name not in own:
                found.append(h)
                if len(found) >= limit:
                    return found
    return found


def probe_script(headers: list[str], windows: bool) -> str:
    """A shell script printing `missing linux <h>` / `missing windows <h>` for headers the compilers can't find."""
    lines = []
    for h in headers:
        q = h.replace("'", "")
        lines.append(f"printf '#include <{q}>\\n' | cc -E -x c - >/dev/null 2>&1 || echo 'missing linux {q}'")
        if windows:
            lines.append(f"command -v x86_64-w64-mingw32-gcc >/dev/null && {{ printf '#include <{q}>\\n' | "
                         f"x86_64-w64-mingw32-gcc -E -x c - >/dev/null 2>&1 || echo 'missing windows {q}'; }}")
    return "\n".join(lines) + "\ntrue"


def missing_note(output: str) -> str:
    """The probe's output as advice for the brief ("" when nothing is missing)."""
    linux = [l.split(" ", 2)[2] for l in output.splitlines() if l.startswith("missing linux ")]
    windows = [l.split(" ", 2)[2] for l in output.splitlines() if l.startswith("missing windows ")]
    if not linux and not windows:
        return ""
    out = ["What this sandbox lacks (checked by Lich just now; don't spend steps re-checking):"]
    if linux:
        pkgs = sorted({HEADER_PACKAGES[h] for h in linux if h in HEADER_PACKAGES})
        out.append(f"- Headers the code includes but Linux can't find: {', '.join(linux)}."
                   + (f" Install with `apt-get install -y {' '.join(pkgs)}`" if pkgs else
                      " Find the -dev package that has them and install it with apt-get")
                   + ", and put that same command in .lich-setup.sh so a fresh sandbox has it too.")
    if windows:
        out.append(f"- Headers the Windows cross-compiler (x86_64-w64-mingw32-gcc) can't find: {', '.join(windows)}. "
                   "Debian has no MinGW builds of most libraries, so apt won't help here. Either put the library's "
                   "source in the project (e.g. a single-file library such as stb_image.h instead of libjpeg) so it "
                   "compiles for both targets, or build the library from source with the cross-compiler in "
                   ".lich-setup.sh. Decide once, then build.")
    return "\n".join(out)
