"""Lich's agent loop, built for local models with small context windows.

    model reply --tool calls--> run each tool --results--> model reply ... until
    the agent calls finish/stuck, answers in plain text, or hits the step cap.

It talks to Ollama's /api/chat directly (streaming, native tool calling) and
emits events (MessageEvent, ActionEvent,
ObservationEvent, StreamingDeltaEvent, ...), so the supervisor's collector,
live chat, loop guard, stagnation detection and stats work unchanged.

`LiteConversation` is what the runner drives:
send_message, run, interrupt, pause, close, state.execution_status, and
token_usage().

Keeping the context small (the model has ~34K tokens):
  - the model's thinking is never sent back;
  - old tool results are shrunk to a one-line stub once they're a few steps old;
  - if it still doesn't fit, the oldest steps are dropped (in whole
    call/result pairs), with a note saying so; the task message always stays.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterator

from .ideas import ThinkSplitter, ollama_stream
from .tools import END_TOOLS, Tools, tool_schemas

SYSTEM_PROMPT = """You are a careful software engineer working alone on a project in a Linux sandbox.
The project folder is {mount}; every path you use is relative to it.

You work with tools, one small step at a time:
- run: a shell command in a fresh shell in the project folder (the same way the check runs). Nothing you
  `cd` into or `export` carries over to the next command: put it in the same command.
- read_file / write_file / edit_file / search: work with files. Read a file before you edit it.
- diagnostics: build and list just the compiler errors, each once, with the suggested fix. Use it
  instead of reading raw build output.
- symbols: where a function or type is defined (with its signature) and where it is used.
- diff: what you changed since this milestone began. revert: put one file back as it was. When a line of
  fixes made things worse, revert and try a different approach instead of patching on top.
- docs: a library's documentation from its installed source (e.g. `serde_json::from_str`, `json.loads`).
  When you're unsure of an API's name or signature, look it up instead of guessing; fetch_url (if offered)
  reads a public web page for what docs can't answer.
- run_check: the check that decides whether this milestone is done.
- finish: when the check passes. stuck: when several different approaches failed and you have no new idea.

You are root in a throwaway sandbox: `apt-get install -y <package>` works. Anything installed outside the
project folder is gone in a fresh sandbox, so also add that install command to `.lich-setup.sh` (it runs
in every fresh sandbox). Don't explore the system to find out what's installed; try the build and read
the error.

Read error output to the end and fix the first real error. Do not repeat a command whose result you
already have unless you changed something. Keep replies short; let the tools do the work."""

WINDOWS_NOTE = """

A real Windows PC is available: run_windows runs a cmd.exe command there, in a fresh copy of the project
(sources plus every .exe/.dll under target\\, not cargo's deps/build dirs). Build first here with `cargo build --target x86_64-pc-windows-gnu`.
When something only fails on Windows, run the program there yourself to see what it does instead of guessing;
if a file seems missing there, look with `dir /s /b target\\*.exe` before theorizing."""

KEEP_FULL_RESULTS = 6       # the newest tool results stay whole
STUB_CHARS = 160            # what an old result shrinks to
CHARS_PER_TOKEN = 3.2       # rough, for budgeting
TRIM_TO = 0.65              # when over budget, drop old steps down to this share of it, so the
                            # prompt's start stays the same for many calls (Ollama reuses its cache)
MAX_TEXT_NUDGES = 2         # replies without a tool call that get "keep going" inside one turn
USER_NOTE = ("Message from the user, who is watching this run:\n\n{text}\n\n"
             "Answer them briefly and honestly: what you are doing, what is going wrong and why, what you "
             "are unsure of. Then carry on with the task unless they told you otherwise.")

CONTINUE_NOTE = ("(Lich) You replied without calling a tool, so nothing happened. If the milestone is done "
                 "and its check passes, call finish. If you can't go on, call stuck. Otherwise make the next "
                 "tool call now.")


# --- events (duck-typed like the SDK's; see collector.py and chat.py) ---------------

@dataclass
class TextContent:
    text: str


@dataclass
class Message:
    content: list
    reasoning_content: str = ""


@dataclass
class MessageEvent:
    source: str                 # "user" (the supervisor) or "agent"
    llm_message: Message
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class ToolAction:
    """An action's arguments, readable like an SDK action (model_dump)."""

    def __init__(self, **args):
        self.__dict__.update(args)

    def model_dump(self, exclude_none: bool = False) -> dict:
        return {k: v for k, v in self.__dict__.items() if not (exclude_none and v is None)}


class FinishAction(ToolAction):  # the collector recognises "finished" by this class name
    pass


@dataclass
class ActionEvent:
    tool_name: str
    action: object
    tool_call_id: str
    thought: str = ""
    reasoning_content: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class Observation:
    text: str
    exit_code: int | None = None
    error: bool = False


@dataclass
class ObservationEvent:
    tool_name: str
    observation: Observation
    tool_call_id: str
    action_id: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class StreamingDeltaEvent:
    content: str | None = None
    reasoning_content: str | None = None


@dataclass
class ConversationErrorEvent:
    code: str
    detail: str


@dataclass
class AgentErrorEvent:
    error: str


@dataclass
class _State:
    execution_status: str = "idle"  # idle | running | finished | paused | stuck | error


# --- the model ------------------------------------------------------------------------

class LiteAgent:
    """Model settings for the agent."""

    def __init__(self, settings, stream: Callable[[str, dict, float], Iterator[dict]] | None = None):
        self.settings = settings
        self.stream = stream if stream is not None else ollama_stream

    def options(self) -> dict:
        s = self.settings
        opts = {"temperature": s.temperature, "num_predict": s.max_output_tokens}
        for key in ("top_p", "top_k"):
            if getattr(s, key, None) is not None:
                opts[key] = getattr(s, key)
        if getattr(s, "presence_penalty", 0):
            opts["presence_penalty"] = s.presence_penalty
        from .ollama_opts import opts as common

        return common(**opts)


class LiteConversation:
    def __init__(self, agent: LiteAgent, tools: Tools, callbacks=(), max_iteration_per_run: int = 40,
                 stuck_detection: bool = True, mount_point: str = "/workspace/project", gate=None,
                 inbox: Callable[[], list[str]] | None = None):
        self.agent = agent
        self.tools = tools
        self.callbacks = list(callbacks)
        self.max_steps = max_iteration_per_run
        self.stuck_detection = stuck_detection
        self.state = _State()
        self.messages: list[dict] = []      # Ollama-format history, without the system prompt
        self._stub_before = 0               # tool results before this index are sent as stubs
        self._dropped = 0                   # messages after the first one left out to fit
        self._cpt = CHARS_PER_TOKEN         # chars per token, corrected from what Ollama counts
        self._nudges = 0
        self._whole: dict[str, tuple[int, str]] = {}  # call -> (message index, output) of its last whole result
        self.system = SYSTEM_PROMPT.format(mount=mount_point)
        if "run_windows" in tools.names():
            self.system += WINDOWS_NOTE
        self._stop = threading.Event()
        self._ids = itertools.count(1)
        self.usage = {"prompt": 0, "completion": 0, "context": 0}
        self._recent: list[tuple[str, str]] = []  # (call, result) of the last steps, for stuck detection
        self.gate = gate  # usage.UsageGate: holds the agent while the user needs the computer
        self._cut_for_pause = False
        self.inbox = inbox  # returns (and clears) messages the user typed to the agent mid-run

    # --- SDK-like API ---------------------------------------------------------

    def send_message(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})
        self._emit(MessageEvent("user", Message([TextContent(text)])))

    def interrupt(self) -> None:
        self._stop.set()

    pause = interrupt

    def close(self) -> None:
        self._stop.set()

    def token_usage(self) -> dict:
        return dict(self.usage)

    def run(self) -> None:
        self._stop.clear()
        self._nudges = 0
        self.state.execution_status = "running"
        try:
            for _ in range(self.max_steps):
                if self._stop.is_set():
                    self.state.execution_status = "paused"
                    return
                ended = self._step()
                if ended:
                    return
            self._emit(ConversationErrorEvent("MaxIterationsReached",
                                              f"Stopped after the maximum iterations per turn ({self.max_steps})."))
            self.state.execution_status = "paused"
        except Exception as exc:
            self.state.execution_status = "error"
            self._emit(ConversationErrorEvent("LLMError", f"{type(exc).__name__}: {exc}"))
            raise

    # --- one model call and its tool calls ----------------------------------------

    def _step(self) -> bool:
        """Returns True when the turn is over."""
        while True:
            self._hold()
            if self._stop.is_set():
                self.state.execution_status = "paused"
                return True
            self._read_inbox()
            text, thinking, calls = self._ask_model()
            if not self._cut_for_pause or self._stop.is_set():
                break
            # The user needed the computer mid-reply: that reply is dropped and asked again.
        if self._stop.is_set():
            if text or thinking:
                self.messages.append({"role": "assistant", "content": text})
                self._emit(MessageEvent("agent", Message([TextContent(text or "(cut off)")], thinking)))
            self.state.execution_status = "paused"
            return True
        if not calls:
            calls = _text_tool_calls(text)  # tool calls written as text (the template's parser missed them)
            if calls:
                text = _TOOL_CALL_TEXT.sub("", text).strip()
        if not calls:
            self.messages.append({"role": "assistant", "content": text})
            self._emit(MessageEvent("agent", Message([TextContent(text)], thinking)))
            if self._nudges < MAX_TEXT_NUDGES and not self._stop.is_set():
                # Stopping mid-task with a plain reply is the commonest turn end; a check
                # and a new turn cost more than reminding it right here.
                self._nudges += 1
                self.send_message(CONTINUE_NOTE)
                return False
            self.state.execution_status = "finished"
            return True

        parsed = [(fn.get("name", ""), _args(fn.get("arguments"))) for fn in (c.get("function") or {} for c in calls)]
        self.messages.append({"role": "assistant", "content": text,
                              "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in parsed]})
        for i, (name, args) in enumerate(parsed):
            call_id = f"call_{next(self._ids)}"
            thought = text if i == 0 else ""
            reasoning = thinking if i == 0 else ""
            if name in END_TOOLS:
                return self._end(name, args, call_id, thought, reasoning)
            self._hold()
            if self._stop.is_set():  # stopped while waiting: every call gets an answer
                for skipped, _ in parsed[i:]:
                    self.messages.append({"role": "tool", "tool_name": skipped, "content": "(not run: the run was stopped)"})
                self.state.execution_status = "paused"
                return True
            action = ActionEvent(name, ToolAction(**args), call_id, thought, reasoning)
            self._emit(action)
            result = self.tools.call(name, args)
            self.messages.append({"role": "tool", "tool_name": name, "content": self._same_as_before(name, args, result.text)})
            self._emit(ObservationEvent(name, Observation(result.text, result.exit_code, result.error), call_id, action.id))
            if self.stuck_detection and self._is_stuck(name, args, result.text):
                self.state.execution_status = "stuck"
                return True
            if self._stop.is_set():
                self.state.execution_status = "paused"
                return True
        return False

    def _same_as_before(self, name: str, args: dict, text: str) -> str:
        """The output to keep: when an identical call gave the identical output and
        that is still whole in the prompt (re-reading an unchanged file, say),
        point back to it instead of sending it twice."""
        sig = f"{name}:{json.dumps(args, sort_keys=True)}"
        here = len(self.messages)
        prev = self._whole.get(sig)
        if (prev and prev[1] == text and len(text) > 400 and prev[0] >= self._stub_before
                and prev[0] > self._dropped):
            return (f"(Same output as your identical {name} call a few steps up, which is still in the "
                    "conversation: nothing has changed since. Use what it showed, or try something different.)")
        self._whole[sig] = (here, text)
        return text

    def _end(self, name, args, call_id, thought, reasoning) -> bool:
        if name == "finish":
            summary = str(args.get("summary") or args.get("message") or "done")
            self._emit(ActionEvent("finish", FinishAction(message=summary), call_id, thought, reasoning))
            self.messages.append({"role": "tool", "tool_name": "finish", "content": "ok"})
            self.state.execution_status = "finished"
            return True
        text = ("STUCK: " + "\n".join(f"{k.capitalize()}: {str(args.get(k, '')).strip()}"
                                      for k in ("tried", "found", "need") if str(args.get(k, "")).strip()))
        self.messages.append({"role": "tool", "tool_name": "stuck", "content": "sent to the user"})
        self._emit(MessageEvent("agent", Message([TextContent(text)], reasoning)))
        self.state.execution_status = "finished"
        return True

    def _is_stuck(self, name: str, args: dict, result: str) -> bool:
        """The same call with the same result three times in a row."""
        self._recent.append((f"{name}:{json.dumps(args, sort_keys=True)}", result))
        self._recent = self._recent[-3:]
        return len(self._recent) == 3 and len(set(self._recent)) == 1

    def _ask_model(self) -> tuple[str, str, list]:
        s = self.agent.settings
        payload = {
            "model": s.model, "stream": True, "options": self.agent.options(),
            "messages": [{"role": "system", "content": self.system}] + self._request_messages(),
            "tools": tool_schemas(self.tools.names()),
        }
        sent_chars = _size(payload["messages"]) + len(json.dumps(payload["tools"]))
        expect = getattr(self.gate, "expect", None)
        if expect is not None:  # after a pause the model loads again: that memory isn't a game's
            expect(s.model)
        text, thinking, calls = "", "", []
        self._cut_for_pause = False
        splitter = ThinkSplitter()
        gen = self.agent.stream(s.ollama_url, payload, s.llm_timeout)
        try:
            for chunk in gen:
                if chunk.get("error"):
                    raise RuntimeError(chunk["error"])
                msg = chunk.get("message") or {}
                pieces = [("thinking", msg["thinking"])] if msg.get("thinking") else []
                if msg.get("content"):
                    pieces += splitter.feed(msg["content"])
                for kind, piece in pieces:
                    if kind == "thinking":
                        thinking += piece
                        self._emit(StreamingDeltaEvent(None, piece))
                    else:
                        text += piece
                        self._emit(StreamingDeltaEvent(piece, None))
                calls += msg.get("tool_calls") or []
                if chunk.get("done"):
                    p, c = int(chunk.get("prompt_eval_count") or 0), int(chunk.get("eval_count") or 0)
                    self.usage["prompt"] += p
                    self.usage["completion"] += c
                    self.usage["context"] = p + c
                    if p > 1000 and sent_chars / p < self._cpt:
                        # The rough ratio overshot (code and JSON pack fewer chars per token): budget by
                        # what Ollama counted. Only ever tightens; a cached prompt reports fewer tokens.
                        self._cpt = max(2.0, sent_chars / p)
                if self._stop.is_set():
                    break
                if self.gate is not None and self.gate.paused:
                    self._cut_for_pause = True
                    break
        finally:
            gen.close()  # stops Ollama generating if we left early
        return text.strip(), thinking.strip(), calls

    def _read_inbox(self) -> None:
        """The user's messages arrive between steps (the page shows them already)."""
        for note in (self.inbox() if self.inbox is not None else []):
            self.messages.append({"role": "user", "content": USER_NOTE.format(text=note)})
            self._nudges = 0  # a plain-text answer to them is fine: then it's reminded to go on

    def _hold(self) -> None:
        """Wait while the user needs the computer (returns at once if not, or on stop)."""
        if self.gate is not None:
            self.gate.wait(self._stop)

    # --- context ---------------------------------------------------------------------

    def _request_messages(self) -> list[dict]:
        """The history to send, fitted to max_input_tokens. Ollama reuses its cache
        for the part of the prompt that didn't change, so old results are stubbed
        and old steps dropped in batches: the prompt's start then stays the same
        for many calls instead of shifting (and being re-read whole) on every one."""
        overhead = len(self.system) + len(json.dumps(tool_schemas(self.tools.names())))
        budget = int(self.agent.settings.max_input_tokens * self._cpt) - overhead
        tool_idx = [i for i, m in enumerate(self.messages) if m["role"] == "tool"]
        full = [i for i in tool_idx if i >= self._stub_before]
        if len(full) > 2 * KEEP_FULL_RESULTS:  # stub a batch, keeping the newest few whole
            self._stub_before = full[-KEEP_FULL_RESULTS]
        msgs = [dict(m) for m in self.messages]
        for i in tool_idx:
            if i >= self._stub_before:
                break
            content = msgs[i]["content"]
            if len(content) > STUB_CHARS:
                first = content.split("\n", 1)[0][:STUB_CHARS]
                msgs[i]["content"] = f"{first}\n[older output trimmed; run it again if you need it]"
        head, rest = msgs[:1], msgs[1 + self._dropped:]
        if _size(head + rest) > budget:  # drop the oldest steps, down to TRIM_TO of the budget
            while rest and (_size(head + rest) > budget * TRIM_TO or rest[0]["role"] == "tool"):
                rest.pop(0)  # (never start with an orphaned tool result)
                self._dropped += 1
        if not self._dropped:
            return head + rest
        note = {"role": "user", "content": f"({self._dropped} earlier messages were dropped to fit the context "
                                           "window. The files on disk are current; read them if you need to.)"}
        return head + [note] + rest

    def _emit(self, event) -> None:
        for cb in self.callbacks:
            cb(event)


def _args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return {}


_TOOL_CALL_TEXT = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def _text_tool_calls(text: str) -> list[dict]:
    """Tool calls the model wrote into its reply as <tool_call>{...}</tool_call>."""
    calls = []
    for raw in _TOOL_CALL_TEXT.findall(text or ""):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            calls.append({"function": {"name": obj["name"], "arguments": obj.get("arguments") or {}}})
    return calls


def _size(msgs: list[dict]) -> int:
    return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls", ""))) for m in msgs)
