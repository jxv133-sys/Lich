"""The lite engine end to end, and its command back ends.

The full run uses the real Supervisor, sandbox, tools and checks with real
bash (backend = local); only the model is scripted. The WSL and Docker back
ends are driven through stand-in `wsl.exe` / `docker` scripts that record
their arguments and run the command locally, so the exact command lines Lich
issues are tested without Windows or Docker.
"""

import json
import stat

import pytest

from lich import harness
from lich.backends import DockerBackend, LocalBackend, WSLBackend, open_backend, wsl_mount_point
from lich.config import Settings
from lich.contract import DONE, Contract
from lich.log import RunLog
from lich.runner import Supervisor
from lich.sandbox import Sandbox


def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


def scripted(*replies):
    replies = list(replies)
    sent = []

    def stream(url, payload, timeout):
        sent.append(payload)
        text, calls = replies.pop(0)
        yield {"message": {"content": text, "tool_calls": calls}, "done": True,
               "prompt_eval_count": 2000, "eval_count": 100}

    stream.sent, stream.left = sent, replies
    return stream


def lite_settings(**kw):
    s = Settings()
    s.backend, s.final_review, s.notes, s.pause_on_user = "local", False, False, False
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def project(tmp_path, check):
    p = tmp_path / "greet"
    p.mkdir()
    (p / "main.py").write_text('def hello():\n    return "hi"\n')
    Contract.from_dict({"goal": "a greeter", "milestones": [{"title": "Say hello", "check": check}]}).save(p)
    return p


CHECK = "python3 -c 'import main; assert main.hello() == \"hello\", main.hello()'"


def test_a_whole_run_with_the_lite_engine(tmp_path, monkeypatch):
    p = project(tmp_path, CHECK)
    model = scripted(
        ("", [call("run_check")]),
        ("The greeting is wrong.", [call("edit_file", path="main.py", old='return "hi"', new='return "hello"')]),
        ("", [call("run_check")]),
        ("", [call("finish", summary="hello() returns hello")]),
    )
    monkeypatch.setattr(harness, "ollama_stream", model)
    sup = Supervisor(lite_settings(), p, Contract.load(p), RunLog(p, echo=False), on_escalate="stop")
    assert sup.run() is True
    assert Contract.load(p).milestones[0].status == DONE and not model.left
    task = model.sent[0]["messages"][1]["content"]
    assert "Say hello" in task and str(p) in task                                    # prompt names the real folder
    log = RunLog(p, echo=False)
    turn = next(r for r in log.read_all() if r["kind"] == "turn")
    assert turn["end"] == "finished" and turn["check_passed"] and turn["prompt_tokens"] == 8000
    chat = log.read_chat(100)
    summaries = [r.get("summary") for r in chat if r.get("role") == "tool_call"]
    assert "edit main.py" in summaries and "run the milestone check" in summaries


def test_a_failing_check_is_not_accepted_from_finish(tmp_path, monkeypatch):
    p = project(tmp_path, CHECK)
    model = scripted(("", [call("finish", summary="done!")]), *[("", [call("stuck", tried="x", found="y", need="z")])])
    monkeypatch.setattr(harness, "ollama_stream", model)
    sup = Supervisor(lite_settings(), p, Contract.load(p), RunLog(p, echo=False), on_escalate="stop")
    assert sup.run() is False                                      # stuck -> escalate -> stop
    turns = [r for r in RunLog(p, echo=False).read_all() if r["kind"] == "turn"]
    assert turns[0]["decision"] == "nudge" and not turns[0]["check_passed"]
    assert turns[1]["decision"] == "escalate" and "asked for help" in turns[1]["reason"]


def test_sandbox_that_cannot_start_is_an_infra_error(tmp_path, monkeypatch):
    p = project(tmp_path, CHECK)
    s = lite_settings(backend="wsl", wsl_base=str(tmp_path / "missing.tar"))
    sup = Supervisor(s, p, Contract.load(p), RunLog(p, echo=False), on_escalate="stop")
    assert sup.run() is False and "missing.tar does not exist" in sup.infra_error


# --- back ends ------------------------------------------------------------------------

FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
log = os.environ["FAKE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[1:]
if "--exec" in args:                       # wsl.exe -d D -u U --exec CMD...
    sys.exit(subprocess.call(args[args.index("--exec") + 1:]))
if args[:1] == ["exec"]:                   # docker exec NAME CMD...
    sys.exit(subprocess.call(args[2:]))
if args[:1] == ["run"]:
    print("container-id")
sys.exit(0)
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    exe = tmp_path / "fake-cli"
    exe.write_text(FAKE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    return str(exe), lambda: [json.loads(line) for line in log.read_text().splitlines()]


def test_wsl_backend_commands(tmp_path, fake):
    exe, calls = fake
    proj = tmp_path / "todo"; proj.mkdir()
    base = tmp_path / "base.tar"; base.write_text("tar")
    b = WSLBackend("lich-sandbox", "agent", str(proj), base=str(base), wsl=exe)
    with b:
        sb = Sandbox(b, proj, str(proj), watch=[], skip=[]); sb.prepare([])
        res = sb.run("echo from-the-sandbox", 30)
        assert res.passed and "from-the-sandbox" in res.output
        assert sb.run("sleep 5", 1).exit_code == 124                         # timeout kills it
    argv = calls()
    assert argv[0] == ["--unregister", "lich-sandbox"]
    assert argv[1] == ["--import", "lich-sandbox", str(tmp_path / "base-live"), str(base), "--version", "2"]
    assert argv[2][:6] == ["-d", "lich-sandbox", "-u", "agent", "--exec", "timeout"]
    assert argv[-1] == ["--terminate", "lich-sandbox"]


def test_docker_backend_commands(tmp_path, fake):
    exe, calls = fake
    proj = tmp_path / "todo"; proj.mkdir()
    b = DockerBackend("lich-sandbox:latest", "/host/projects/todo", mount_point=str(proj), docker=exe)
    with b:
        sb = Sandbox(b, proj, str(proj), watch=[], skip=[]); sb.prepare([])
        assert "ok" in sb.run("echo ok", 30).output
    argv = calls()
    assert argv[0][:2] == ["run", "-d"] and f"/host/projects/todo:{proj}" in argv[0] and "lich-sandbox:latest" in argv[0]
    assert argv[1][:2] == ["exec", b.container] and argv[1][2] == "timeout"
    assert argv[-1] == ["rm", "-f", b.container]


def test_local_backend_and_choice(tmp_path):
    with LocalBackend(tmp_path) as b:
        assert b.execute_command("echo hi").stdout.strip() == "hi"
        assert b.execute_command("exit 4").exit_code == 4
    assert isinstance(open_backend(lite_settings(), tmp_path), LocalBackend)
    assert wsl_mount_point(tmp_path / "todo-rs", "/lich/projects") == "/lich/projects/todo-rs"
    with pytest.raises(ValueError):
        Settings().apply({"agent": {"backend": "vm"}})
