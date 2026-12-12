"""The lite engine: tools with real bash and files, and the agent loop with a
scripted model standing in for Ollama."""

import json

import pytest

from lich.collector import TurnCollector
from lich.config import Settings
from lich.harness import LiteAgent, LiteConversation
from lich.sandbox import Sandbox
from lich.tools import Tools
from lich.watchdog import CheckResult, TurnEnd
from test_sandbox import LocalWorkspace


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "project"
    p.mkdir()
    (p / "main.py").write_text('def hello():\n    return "hi"\n')
    (p / ".lich").mkdir()
    (p / ".lich" / "contract.json").write_text("{}")
    return p


def tools(proj, check=None):
    sb = Sandbox(LocalWorkspace(), proj, str(proj), watch=[], skip=[])
    sb.prepare([])
    return Tools(proj, sb, mount_point="/workspace/project", check=check)


# --- tools -------------------------------------------------------------------------

def test_run_is_a_fresh_shell_in_the_project_with_stdin(proj):
    t = tools(proj)
    r = t.call("run", {"command": "pwd; ls"})
    assert r.exit_code == 0 and str(proj) in r.text and "main.py" in r.text
    t.call("run", {"command": "export X=1; cd /"})
    assert "X=[]" in t.call("run", {"command": 'echo "X=[$X]"; pwd'}).text            # nothing carries over
    assert "got: hello there" in t.call("run", {"command": 'read l; echo "got: $l"', "stdin": "hello there\n"}).text
    r = t.call("run", {"command": "echo boom >&2; exit 3"})
    assert r.exit_code == 3 and "exit code 3" in r.text and "boom" in r.text


def test_long_output_keeps_start_and_end(proj):
    r = tools(proj).call("run", {"command": "seq 1 20000; echo 'error: the real problem'"})
    assert r.text.startswith("exit code 0") and "\n1\n" in r.text and "the real problem" in r.text
    assert "characters cut" in r.text and len(r.text) < 4500


def test_files_read_write_edit(proj):
    t = tools(proj)
    assert "created src/lib.rs" in t.call("write_file", {"path": "src/lib.rs", "content": "fn a() {}\nfn b() {}\n"}).text
    assert "    2  fn b() {}" in t.call("read_file", {"path": "/workspace/project/src/lib.rs"}).text
    assert "edited src/lib.rs at line 2" in t.call("edit_file", {"path": "src/lib.rs", "old": "fn b() {}", "new": "fn b() { a() }"}).text
    assert (proj / "src/lib.rs").read_text() == "fn a() {}\nfn b() { a() }\n"
    miss = t.call("edit_file", {"path": "src/lib.rs", "old": "fn b() {a()}", "new": "x"})
    assert miss.error and "closest text is at lines 2-2" in miss.text
    (proj / "dup.txt").write_text("x\nx\n")
    assert "appears 2 times" in t.call("edit_file", {"path": "dup.txt", "old": "x", "new": "y"}).text
    assert "main.py" in t.call("read_file", {"path": "."}).text                       # a folder lists files


def test_paths_stay_inside_the_project(proj):
    t = tools(proj)
    for bad in ("../outside.txt", "/etc/passwd", "src/../../x"):
        r = t.call("write_file", {"path": bad, "content": "x"})
        assert r.error and "outside the project" in r.text
    r = t.call("write_file", {"path": ".lich/contract.json", "content": "{}"})
    assert r.error and "state" in r.text
    assert "Did you mean: main.py" in t.call("read_file", {"path": "mian.py"}).text


def test_read_is_paged(proj):
    (proj / "big.txt").write_text("\n".join(f"line {i}" for i in range(1, 1001)))
    t = tools(proj)
    first = t.call("read_file", {"path": "big.txt"}).text
    assert "  300  line 300" in first and "line 301" not in first and "from_line=301" in first
    assert "  999  line 999" in t.call("read_file", {"path": "big.txt", "from_line": 990}).text


def test_search_and_run_check(proj):
    t = tools(proj, check=lambda: CheckResult(False, 1, "AssertionError: 'bye' != 'hi'"))
    assert "main.py:2:" in t.call("search", {"pattern": r"return\s+\"hi\""}).text
    assert t.call("search", {"pattern": "nothing-here"}).text == "no matches"
    assert t.call("search", {"pattern": "hello("}).text.startswith("main.py:1:")      # bad regex: plain text
    r = t.call("run_check", {})
    assert "The check FAILS (exit code 1)" in r.text and "'bye'" in r.text


# --- the loop, with a scripted model -------------------------------------------------

def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


class Script:
    """Stands in for ollama_stream: each model call pops the next reply."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.payloads = []

    def __call__(self, url, payload, timeout):
        self.payloads.append(json.loads(json.dumps(payload)))
        text, calls = self.replies.pop(0)
        for piece in ([text[: len(text) // 2], text[len(text) // 2:]] if text else []):
            yield {"message": {"content": piece}}
        yield {"message": {"content": "", "tool_calls": calls}, "done": True,
               "prompt_eval_count": 1000, "eval_count": 50}


def convo(proj, script, check=None, **kw):
    s = Settings()
    events = []
    c = TurnCollector()
    conv = LiteConversation(LiteAgent(s, stream=script), tools(proj, check), callbacks=[events.append, c.on_event], **kw)
    return conv, events, c


def test_a_turn_runs_tools_and_finishes(proj):
    script = Script(
        ("Let me look.", [call("read_file", path="main.py")]),
        ("", [call("edit_file", path="main.py", old='return "hi"', new='return "hello"')]),
        ("", [call("run_check")]),
        ("Done.", [call("finish", summary="greeting changed")]),
    )
    conv, events, coll = convo(proj, script, check=lambda: CheckResult(True, 0, "1 passed"))
    conv.send_message("Change the greeting.")
    conv.run()
    report = coll.report(conv.state.execution_status)
    assert report.end == TurnEnd.FINISHED and report.agent_text == "greeting changed" and report.actions == 4
    assert 'return "hello"' in (proj / "main.py").read_text()
    kinds = [type(e).__name__ for e in events]
    assert kinds[0] == "MessageEvent" and "StreamingDeltaEvent" in kinds and kinds.count("ObservationEvent") == 3
    assert conv.token_usage() == {"prompt": 4000, "completion": 200, "context": 1050}
    sent = script.payloads[-1]
    assert sent["messages"][0]["role"] == "system" and {t["function"]["name"] for t in sent["tools"]} >= {"run", "finish", "stuck"}


def test_stuck_tool_asks_the_user(proj):
    conv, _, coll = convo(proj, Script(("", [call("stuck", tried="A and B", found="both fail", need="the format")])))
    conv.send_message("x"); conv.run()
    r = coll.report(conv.state.execution_status)
    assert r.end == TurnEnd.MESSAGE and r.agent_text.startswith("STUCK:") and "Need: the format" in r.agent_text


def test_plain_answer_ends_the_turn_and_step_cap(proj):
    conv, _, coll = convo(proj, Script(*[("Should I continue?", [])] * 3))
    conv.send_message("x"); conv.run()
    assert coll.report(conv.state.execution_status).end == TurnEnd.MESSAGE
    # two "keep going" reminders inside the turn first, then the turn ends
    assert sum(m["content"].startswith("(Lich) You replied without") for m in conv.messages if m["role"] == "user") == 2

    many = Script(*[("", [call("run", command=f"echo {i}")]) for i in range(5)])
    conv, _, coll = convo(proj, many, max_iteration_per_run=3)
    conv.send_message("x"); conv.run()
    assert coll.report(conv.state.execution_status).end == TurnEnd.ITER_CAP


def test_same_call_same_result_three_times_is_stuck(proj):
    conv, _, coll = convo(proj, Script(*[("", [call("run", command="echo same")])] * 5))
    conv.send_message("x"); conv.run()
    assert conv.state.execution_status == "stuck" and coll.report("stuck").end == TurnEnd.STUCK


def test_interrupt_stops_mid_turn(proj):
    script = Script(("", [call("run", command="echo 1")]), ("", [call("run", command="echo 2")]))
    holder = {}

    def cb(event):
        if type(event).__name__ == "ObservationEvent":
            holder["c"].interrupt()

    conv, _, _ = convo(proj, script)
    holder["c"] = conv
    conv.callbacks.append(cb)
    conv.send_message("x"); conv.run()
    assert conv.state.execution_status == "paused" and len(script.replies) == 1


def test_model_error_is_reported(proj):
    def broken(url, payload, timeout):
        yield {"error": "model 'qwen' not found"}

    conv, events, coll = convo(proj, broken)
    conv.send_message("x")
    with pytest.raises(RuntimeError):
        conv.run()
    assert conv.state.execution_status == "error"
    assert any(type(e).__name__ == "ConversationErrorEvent" for e in events)


def test_context_stays_within_budget(proj):
    conv, _, _ = convo(proj, Script())
    conv.agent.settings.max_input_tokens = 3000                         # ~9.6K characters
    conv.send_message("THE TASK")
    for i in range(30):
        conv.messages.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "run", "arguments": {"command": f"c{i}"}}}]})
        conv.messages.append({"role": "tool", "tool_name": "run", "content": f"exit code 0\n" + "x" * 1500})
    sent = conv._request_messages()
    assert sent[0]["content"] == "THE TASK"                              # the task always stays
    assert "dropped to fit" in sent[1]["content"]
    assert sent[2]["role"] == "assistant"                                # no orphaned tool result
    assert sum(len(m.get("content") or "") for m in sent) < 9600


def test_old_tool_output_shrinks_first(proj):
    conv, _, _ = convo(proj, Script())
    conv.send_message("THE TASK")
    def add(i):
        conv.messages.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "run", "arguments": {"command": f"c{i}"}}}]})
        conv.messages.append({"role": "tool", "tool_name": "run", "content": f"exit code {i}\n" + "x" * 600})
    for i in range(12):
        add(i)
    assert all("trimmed" not in m["content"] for m in conv._request_messages() if m["role"] == "tool")  # up to 12 stay whole
    add(12)
    sent = [m for m in conv._request_messages() if m["role"] == "tool"]
    assert len(sent) == 13                                                # nothing dropped
    assert sent[0]["content"].startswith("exit code 0\n[older output trimmed")   # first line kept
    assert all("trimmed" not in m["content"] for m in sent[-6:])
    # stubbed in a batch: the next result doesn't change what was sent before it
    first = conv._request_messages()
    add(13)
    assert conv._request_messages()[:len(first)] == first
    assert all("trimmed" not in m["content"] for m in conv.messages if m["role"] == "tool")  # history itself intact


def test_dropping_old_steps_happens_in_batches(proj):
    conv, _, _ = convo(proj, Script())
    conv.agent.settings.max_input_tokens = 3000
    conv.send_message("THE TASK")
    sends = []
    for i in range(60):
        conv.messages.append({"role": "assistant", "content": f"step {i} " + "y" * 300})
        sends.append(conv._request_messages())
    assert sends[-1][0]["content"] == "THE TASK"
    # the prompt's start changes only now and then, not on every call
    changes = sum(a[1]["content"] != b[1]["content"] for a, b in zip(sends, sends[1:]))
    assert 0 < changes < 20


def test_tool_calls_written_as_text_still_run(proj):
    reply = 'Let me look.\n<tool_call>\n{"name": "run", "arguments": {"command": "echo hi"}}\n</tool_call>'
    conv, _, _ = convo(proj, Script((reply, []), ("", [call("finish", summary="ok")])))
    conv.send_message("x"); conv.run()
    results = [m for m in conv.messages if m["role"] == "tool"]
    assert results[0]["tool_name"] == "run" and "hi" in results[0]["content"]
    assert conv.state.execution_status == "finished"


def test_identical_output_is_not_sent_twice(proj):
    (proj / "big.txt").write_text("line\n" * 300)
    script = Script(("", [call("read_file", path="big.txt")]), ("", [call("read_file", path="big.txt")]),
                    ("", [call("finish", summary="ok")]))
    conv, _, _ = convo(proj, script)
    conv.send_message("x"); conv.run()
    results = [m["content"] for m in conv.messages if m["role"] == "tool" and m["tool_name"] == "read_file"]
    assert "line" in results[0] and results[1].startswith("(Same output as your identical read_file call")


def test_user_message_mid_run_is_read_at_the_next_step(proj):
    inbox = [[], ["why is the check failing?"], []]
    script = Script(
        ("", [call("run", command="echo a")]),
        ("It fails because main.py says hi.", []),       # answers the user in plain text...
        ("", [call("finish", summary="ok")]),             # ...is reminded to go on, and does
    )
    conv, _, coll = convo(proj, script, inbox=lambda: inbox.pop(0) if inbox else [])
    conv.send_message("x"); conv.run()
    assert coll.report(conv.state.execution_status).end == TurnEnd.FINISHED
    sent = script.payloads[1]["messages"]
    assert sent[-1]["role"] == "user" and "why is the check failing?" in sent[-1]["content"]
