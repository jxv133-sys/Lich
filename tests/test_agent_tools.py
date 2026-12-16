"""The agent's extra tools: diagnostics, symbols, diff/revert, run_windows."""

import json

import pytest

from lich.sandbox import Sandbox
from lich.tools import Tools, rust_diagnostics, take_baseline
from lich.watchdog import CheckResult
from test_sandbox import LocalWorkspace


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "project"
    (p / "src").mkdir(parents=True)
    (p / "src" / "store.rs").write_text(
        "pub struct Store {\n    items: Vec<String>,\n}\n\nimpl Store {\n    pub fn add(&mut self, s: &str) {\n"
        "        self.items.push(s.into());\n    }\n}\n\nimpl Other {\n    fn add(&self) {}\n}\n")
    (p / "src" / "main.rs").write_text("mod store;\nfn main() {\n    let mut s = store::Store::default();\n    s.add(\"x\");\n}\n")
    (p / "app.py").write_text("LIMIT = 3\n\nclass Cart:\n    def add(self, x):\n        return x\n")
    (p / ".lich").mkdir()
    (p / ".lich" / "contract.json").write_text("{}")
    return p


def tools(proj, **kw):
    sb = Sandbox(LocalWorkspace(), proj, str(proj), watch=[], skip=[])
    sb.prepare([])
    return Tools(proj, sb, mount_point="/workspace/project", **kw)


def test_extra_tools_only_when_they_can_work(proj):
    assert "run_windows" not in tools(proj).names() and "diff" not in tools(proj).names()
    full = tools(proj, baseline={}, windows=lambda c, t: None).names()
    assert {"run_windows", "diff", "revert", "diagnostics", "symbols"} <= set(full)
    assert "unknown tool" in tools(proj).call("run_windows", {"command": "dir"}).text


def test_symbols_finds_definitions_signatures_and_uses(proj):
    out = tools(proj).call("symbols", {"name": "Store"}).text
    assert "src/store.rs:1: pub struct Store {" in out and "src/store.rs:5: impl Store {" in out
    assert "Used" in out and "src/main.rs:3" in out
    owned = tools(proj).call("symbols", {"name": "Store::add"}).text
    assert "src/store.rs:6" in owned and "src/store.rs:12" not in owned.split("Used")[0]
    assert "app.py:1: LIMIT = 3" in tools(proj).call("symbols", {"name": "LIMIT"}).text
    assert "not defined or used" in tools(proj).call("symbols", {"name": "nothing_here"}).text


def test_diff_and_revert_since_the_milestone_began(proj):
    t = tools(proj, baseline=take_baseline(proj))
    assert ".lich/contract.json" not in t.baseline
    assert "No changes" in t.call("diff", {}).text
    (proj / "app.py").write_text("LIMIT = 4\n")
    (proj / "new.txt").write_text("hello\n")
    out = t.call("diff", {}).text
    assert "changed: app.py" in out and "added: new.txt" in out and "-LIMIT = 3" in out and "+LIMIT = 4" in out
    assert "new.txt" not in t.call("diff", {"path": "app.py"}).text
    assert "back as it was" in t.call("revert", {"path": "app.py"}).text
    assert (proj / "app.py").read_text().startswith("LIMIT = 3")
    assert "deleted it" in t.call("revert", {"path": "new.txt"}).text and not (proj / "new.txt").exists()
    assert t.call("revert", {"path": ".lich/contract.json"}).error


def test_run_windows_reports_exit_and_problems(proj):
    calls = []

    def win(command, timeout):
        calls.append((command, timeout))
        return CheckResult(False, 2, "The system cannot find the path specified.", 1.5)

    out = tools(proj, windows=win).call("run_windows", {"command": r"target\x\todo.exe list"})
    assert out.text.startswith("exit code 2 on Windows") and "cannot find the path" in out.text
    assert calls == [(r"target\x\todo.exe list", 300)]
    down = tools(proj, windows=lambda c, t: CheckResult(False, -1, "", 0, infra="can't reach the Windows PC"))
    assert down.call("run_windows", {"command": "dir"}).error


def msg(level, text, file="src/main.rs", line=3, code=None, children=()):
    return json.dumps({"reason": "compiler-message", "message": {
        "level": level, "message": text, "code": {"code": code} if code else None,
        "spans": [{"file_name": file, "line_start": line, "column_start": 5, "is_primary": True, "label": "not found"}],
        "children": list(children)}})


def test_rust_diagnostics_dedupes_and_shows_the_fix():
    fix = {"level": "help", "message": "a local variable with a similar name exists",
           "spans": [{"file_name": "src/main.rs", "line_start": 3, "suggested_replacement": "store"}]}
    out = "\n".join([
        msg("error", "cannot find value `stor` in this scope", code="E0425", children=[fix]),
        msg("error", "cannot find value `stor` in this scope", code="E0425", children=[fix]),  # duplicate
        msg("warning", "unused variable: `x`", line=9),
        msg("error", "aborting due to 1 previous error"),
        json.dumps({"reason": "build-finished", "success": False})])
    text = rust_diagnostics(out, 101)
    assert text.startswith("1 error, 1 warning.")
    assert "src/main.rs:3:5: error[E0425]: cannot find value `stor`" in text
    assert "-> at src/main.rs:3: `store`" in text and "aborting" not in text
    assert rust_diagnostics(json.dumps({"reason": "build-finished", "success": True}), 0).startswith("Builds cleanly")
    assert "without compiler messages" in rust_diagnostics(json.dumps({"reason": "build-finished", "success": False}), 101)


def test_python_diagnostics_finds_syntax_errors(proj):
    for f in ("src/store.rs", "src/main.rs"):
        (proj / f).unlink()
    (proj / "bad.py").write_text("def broken(:\n    pass\n")
    out = tools(proj).call("diagnostics", {}).text
    assert "bad.py" in out and "SyntaxError" in out
    (proj / "bad.py").write_text("x = 1\n")
    assert "No syntax errors" in tools(proj).call("diagnostics", {}).text


def test_docs_reads_a_crate_from_the_cargo_registry(proj, tmp_path, monkeypatch):
    src = tmp_path / "cargo" / "registry" / "src" / "index.crates.io-x" / "tiny-json-1.2.0" / "src"
    src.mkdir(parents=True)
    (src / "lib.rs").write_text("//! Tiny JSON.\n\n/// Parse a string.\n/// Returns an error on bad input.\npub fn from_str(s: &str) -> Result<Value, Error> {\n    todo!()\n}\n")
    (src.parent / "README.md").write_text("# tiny-json\nA small parser.\n")
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    (proj / "Cargo.toml").write_text("[package]\nname='x'\n")
    t = tools(proj)
    item = t.call("docs", {"name": "tiny_json::from_str"}).text
    assert "tiny-json-1.2.0" in item and "Parse a string." in item and "pub fn from_str" in item
    whole = t.call("docs", {"name": "tiny_json"}).text
    assert "A small parser." in whole and "Tiny JSON." in whole
    missing = t.call("docs", {"name": "nope"})
    assert "cargo fetch" in missing.text and missing.exit_code != 0
    assert t.call("docs", {"name": "x; rm -rf /"}).error


def test_docs_for_python_and_fetch_url_only_when_allowed(proj):
    out = tools(proj).call("docs", {"name": "json.loads", "lang": "python"}).text
    assert "loads" in out and "JSON" in out
    assert "fetch_url" not in tools(proj).names() and "fetch_url" in tools(proj, web=True).names()
    blocked = tools(proj, web=True).call("fetch_url", {"url": "http://127.0.0.1:1/"})
    assert blocked.error and "private network" in blocked.text
