"""Windows checks: splitting the check, what's sent to the PC, and a real
round trip through `lich pc`'s server. Off Windows the server runs commands
with bash (LocalExecutor), which is enough to test everything but the
test-user part."""

import io
import threading
import zipfile

import pytest

from lich.config import Settings
from lich.contract import Contract
from lich.log import RunLog
from lich.runner import Supervisor
from lich.sandbox import Sandbox
from lich.winpc import LocalExecutor, Runner, WindowsPC, package, serve, split_check
from test_sandbox import LocalWorkspace


def test_split_check():
    assert split_check("cargo test") == ("cargo test", None)
    assert split_check("windows: app.exe --version") == ("", "app.exe --version")
    assert split_check("cargo build --target x86_64-pc-windows-gnu && windows: a.exe && b.exe") == (
        "cargo build --target x86_64-pc-windows-gnu", "a.exe && b.exe")
    assert split_check("echo windows: is just text") == ("echo windows: is just text", None)


def test_package_sends_sources_and_windows_binaries_only(tmp_path):
    p = tmp_path / "proj"
    for rel in ["src/main.rs", "data/in.txt", ".git/HEAD", ".lich/contract.json", "target/debug/app",
                "target/debug/deps/x.rlib", "target/x86_64-pc-windows-gnu/debug/app.exe",
                "target/x86_64-pc-windows-gnu/debug/deps/app-123.exe", "target/x86_64-pc-windows-gnu/debug/app.d", "target/app.exe"]:
        (p / rel).parent.mkdir(parents=True, exist_ok=True)
        (p / rel).write_text("x")
    names = set(zipfile.ZipFile(io.BytesIO(package(p))).namelist())
    assert names == {"src/main.rs", "data/in.txt", "target/x86_64-pc-windows-gnu/debug/app.exe", "target/app.exe"}


@pytest.fixture
def pc(tmp_path):
    """`lich pc` on a free port, with a token."""
    holder, ready = {}, threading.Event()
    runner = Runner(LocalExecutor(), tmp_path / "runs", None)
    t = threading.Thread(target=serve, args=("127.0.0.1", 0, "http://127.0.0.1:9"),
                         kwargs={"cfg": {"token": "s3cret"}, "runner": runner, "ready": ready, "holder": holder},
                         daemon=True)
    t.start(); ready.wait(5)
    server = holder["server"]
    yield f"http://127.0.0.1:{server.server_address[1]}", runner
    server.shutdown()


def project(tmp_path):
    p = tmp_path / "proj"
    (p / "target/x86_64-pc-windows-gnu/debug").mkdir(parents=True)
    (p / "target/x86_64-pc-windows-gnu/debug/app.exe").write_text("#!/bin/sh\necho hello from the exe\n")
    (p / "notes.txt").write_text("data")
    return p


def test_round_trip_runs_in_a_fresh_folder_that_is_deleted(tmp_path, pc):
    url, runner = pc
    p = project(tmp_path)
    res = WindowsPC(url, "s3cret").run(p, "sh target/x86_64-pc-windows-gnu/debug/app.exe && cat notes.txt && pwd", 60)
    assert res.passed and "hello from the exe" in res.output and "data" in res.output, res.output
    assert str(runner.runs_dir) in res.output and list(runner.runs_dir.iterdir()) == []   # cleaned up
    fail = WindowsPC(url, "s3cret").run(p, "echo broken >&2; exit 3", 60)
    assert not fail.passed and fail.exit_code == 3 and "broken" in fail.output and not fail.infra


def test_timeouts_bad_tokens_and_a_missing_pc_are_reported_plainly(tmp_path, pc):
    url, _ = pc
    p = project(tmp_path)
    slow = WindowsPC(url, "s3cret").run(p, "sleep 30", 1)
    assert not slow.passed and "timed out after 1s on Windows" in slow.output
    bad = WindowsPC(url, "wrong").run(p, "echo hi", 10)
    assert bad.infra and "token" in bad.infra
    gone = WindowsPC("http://127.0.0.1:9", "s3cret").run(p, "echo hi", 10)
    assert gone.infra and "lich pc" in gone.infra


def test_a_check_with_a_windows_part_runs_both_halves(tmp_path, pc):
    url, _ = pc
    p = project(tmp_path)
    s = Settings(); s.test_guard = False; s.windows_pc, s.windows_pc_token = url, "s3cret"
    c = Contract.from_dict({"goal": "g", "milestones": [{"title": "t", "check": "x"}]}); c.save(p)
    sup = Supervisor(s, p, c, RunLog(p, echo=False))
    sb = Sandbox(LocalWorkspace(), p, str(p), watch=[], skip=[]); sb.prepare([])
    both = sup._check(sb, "echo built here && windows: sh target/x86_64-pc-windows-gnu/debug/app.exe")
    assert both.passed and "built here" in both.output and "--- on Windows:" in both.output and "hello from the exe" in both.output
    assert not sup._check(sb, "false && windows: echo never").passed           # Windows part skipped when the build fails
    s.windows_pc = ""
    assert "no Windows PC is set up" in sup._check(sb, "windows: echo hi").infra


def test_agent_and_planner_are_told_about_windows_checks():
    from lich.planner import check_rules
    from lich.prompts import milestone_prompt

    c = Contract.from_dict({"goal": "g", "milestones": [
        {"title": "t", "check": "cargo build --target x86_64-pc-windows-gnu && windows: target\\x86_64-pc-windows-gnu\\debug\\a.exe"}]})
    text = milestone_prompt(c, c.milestones[0])
    assert "runs for real on a Windows PC" in text and "cmd.exe" in text
    plain = Contract.from_dict({"goal": "g", "milestones": [{"title": "t", "check": "cargo test"}]})
    assert "Windows PC" not in milestone_prompt(plain, plain.milestones[0])
    assert "windows:" in check_rules(True) and "windows:" not in check_rules(False)
