"""Measure real progress from the project files on disk (the project folder is
mounted into the sandbox, so the supervisor sees every change directly).

Counting file changes this way works no matter how the agent wrote them:
the file editor tool, `cat > file`, sed, a code generator, anything.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

# Build output, dependencies and our own state: changes here are not "progress".
IGNORED_DIRS = {
    ".git", ".lich", ".supervisor", "target", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cargo", ".idea",
    "CMakeFiles", "obj", ".cache", ".zig-cache", "zig-out",
}
# Compiler output found next to the sources (C/C++ builds put .o files anywhere):
# not progress, and listing them only fills the agent's prompts.
BUILD_SUFFIXES = {
    ".o", ".obj", ".a", ".lib", ".so", ".dll", ".dylib", ".exe", ".pdb", ".ilk", ".exp",
    ".d", ".gch", ".pch", ".class", ".pyc", ".pyo", ".rlib", ".rmeta", ".wasm",
}
# Other people's code copied into the project (libjpeg, sqlite...). The agent can
# still read and build it, but it isn't the project: it stays out of the code map,
# file tree, searches and review, and counts as one entry per library for progress.
VENDOR_DIRS = {
    "third_party", "third-party", "thirdparty", "3rdparty", "vendor", "vendored",
    "external", "extern", "_deps", "submodules",
}
MAX_FILE_BYTES = 2_000_000


def _is_build_dir(name: str) -> bool:
    return name in IGNORED_DIRS or name.startswith("cmake-build-")


def _iter_files(root: Path, build_output: bool = False, vendored: bool = False):
    """Project files, without build folders, dependencies and our own state.
    `build_output` keeps compiled files that sit among the sources (the Files tab
    shows a built .exe, say); progress and the agent's listings leave them out.
    Vendored folders (VENDOR_DIRS) under `root` are skipped unless `vendored`;
    start inside one to walk it."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if not _is_build_dir(entry.name) and (vendored or entry.name not in VENDOR_DIRS):
                    stack.append(entry)
            elif entry.is_file():
                if build_output or entry.suffix.lower() not in BUILD_SUFFIXES:
                    yield entry


def snapshot(root: Path) -> dict[str, str]:
    """Map of relative path -> content hash for every tracked project file."""
    root = Path(root)
    result: dict[str, str] = {}
    for path in _iter_files(root):
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                digest = f"size:{path.stat().st_size}:{path.stat().st_mtime_ns}"
            else:
                digest = hashlib.sha1(path.read_bytes()).hexdigest()
        except OSError:
            continue  # e.g. root-owned file created in the sandbox; skip, don't crash
        result[path.relative_to(root).as_posix()] = digest
    for lib, (count, digest) in vendored_libraries(root).items():
        result[lib + "/"] = digest  # one entry per library: "third_party/sqlite/"
    return result


def vendored_libraries(root: Path) -> dict[str, tuple[int, str]]:
    """Vendored libraries ("third_party/sqlite" -> (files, digest of names, sizes and
    times)), so adding or changing one still shows as progress without hashing it."""
    root = Path(root)
    out: dict[str, tuple[int, str]] = {}
    for vdir in _vendor_dirs(root):
        try:
            libs = sorted(vdir.iterdir())
        except OSError:
            continue
        for lib in libs:
            if lib.is_symlink():
                continue
            h, n = hashlib.sha1(), 0
            files = [lib] if lib.is_file() else _iter_files(lib, build_output=True)
            for f in files:
                try:
                    st = f.stat()
                except OSError:
                    continue
                h.update(f"{f.relative_to(lib).as_posix()}:{st.st_size}:{st.st_mtime_ns}\n".encode())
                n += 1
            if n:
                out[lib.relative_to(root).as_posix()] = (n, h.hexdigest())
    return out


def _vendor_dirs(root: Path):
    """Vendored folders anywhere in the project (not inside build output or each other)."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink() and not _is_build_dir(entry.name):
                if entry.name in VENDOR_DIRS:
                    yield entry
                else:
                    stack.append(entry)


def changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Files added, modified or deleted between two snapshots."""
    keys = set(before) | set(after)
    return sorted(k for k in keys if before.get(k) != after.get(k))


def file_tree(root: Path, limit: int = 80) -> str:
    """Short listing for handoff prompts."""
    libs = vendored_libraries(root)
    files = sorted(f for f in snapshot(root) if not f.endswith("/"))
    files += [f"{lib}/ (vendored library, {n} files)" for lib, (n, _) in sorted(libs.items())]
    shown = files[:limit]
    more = f"\n... and {len(files) - limit} more" if len(files) > limit else ""
    return "\n".join(shown) + more if shown else "(no files yet)"
