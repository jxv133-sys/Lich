"""Turns a plain-language goal into a draft contract with one LLM call.

The user reviews and edits the result before anything runs, so a mediocre plan
from a local model costs a minute of editing, not a failed run.
"""

from __future__ import annotations

from .ollama_opts import opts

import contextlib
import json
import re
import threading
import time
import urllib.request

from .contract import Contract

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "setup": {"type": "array", "items": {"type": "string"}},
        "milestones": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "check": {"type": "string"},
                },
                "required": ["title", "instructions", "check"],
            },
        },
    },
    "required": ["setup", "milestones"],
}

CHECK_RULES = """Rules for checks (they are run after EVERY step, many times, in any order):
- Prefer automated tests: tell the agent in the instructions to write tests for the
  feature (e.g. a Rust test named `test_add`), and make the check run just those tests
  (`cargo test test_add`, `python -m pytest tests/test_add.py -q`). Use `cargo build` only
  for setup milestones.
- A check must be self-contained and repeatable: it must not depend on files or data
  left behind by earlier checks or milestones, and must not change the project's real
  data files. If it needs data, it creates it in a temporary directory itself.
- When a check fails, its output is the ONLY error the agent sees. Never hide it:
  no `grep -q` on its own, no `> /dev/null`, no `--quiet`. If you must grep, keep the
  output visible with tee, exactly like this for Rust (a filter matching zero tests
  would otherwise "pass"):
  `cargo test test_add 2>&1 | tee /dev/stderr | grep -Eq 'test result: ok\\. [1-9]'`
  Do not use `--exact` (tests inside `mod tests` would not match).
  pytest needs no grep: `python -m pytest tests/test_add.py -q` already fails if nothing ran.
- When a check parses a program's output (JSON, exact lines), run the built binary
  directly after building it (`cargo build --release && ./target/release/app report | python3 -c
  'import json,sys; json.load(sys.stdin)'`),
  never `cargo run ... 2>&1 | parser`: build tools print progress on stderr, and merging
  it in breaks the parse for reasons that have nothing to do with the program.
- No user input, no server left running, no GUI.
- Rust: unit tests in `#[cfg(test)] mod tests`; for command-line behaviour, integration
  tests in `tests/*.rs` that run the real binary with
  `std::process::Command::new(env!("CARGO_BIN_EXE_<name>"))` in a fresh temporary
  directory (no extra crates needed). Check: `cargo test <test name>` with the tee/grep above.
- Python: pytest tests in `tests/test_*.py`; use the `tmp_path` fixture for files, and
  `subprocess.run([sys.executable, ...])` for command-line behaviour. Dependencies go in
  pyproject.toml or requirements.txt.
- Tests must check behaviour with real asserts (outputs, files written, error messages),
  not just that the code runs.
"""

WINDOWS_RULES = """- A real Windows PC is available for checks. Where it matters that the program works on
  Windows (a Windows program, or the goal says so), end the check with `&& windows: <command>`:
  the part before runs in the Linux sandbox and must build the Windows binary
  (`cargo build --target x86_64-pc-windows-gnu`); the part after runs in cmd.exe on Windows, in a
  copy of the project folder that includes `target\\x86_64-pc-windows-gnu\\debug\\<name>.exe`
  (backslashes, no bash). Example:
  `cargo build --target x86_64-pc-windows-gnu && windows: target\\x86_64-pc-windows-gnu\\debug\\todo.exe --version`
  Use it only where running on Windows matters (usually one or two milestones, and the last);
  all other checks stay in the sandbox.
- C/C++ built for Windows: the cross-compiler (x86_64-w64-mingw32-gcc) has no third-party
  libraries, and apt has none for it. Plan libraries that live in the project as source
  (e.g. single-file stb_image.h instead of libjpeg), or a milestone that builds the library
  for Windows first.
"""


def check_rules(windows: bool) -> str:
    return CHECK_RULES + (WINDOWS_RULES if windows else "")


LOGGING_RULES = """The program must be easy to debug when the user test-runs it later:
- Debug logging of important steps and of every error, off by default. Rust: the `log` crate
  with `env_logger` (enabled by `RUST_LOG=debug`), plus a `--verbose` flag if it's a CLI.
  Python: the `logging` module, enabled by `--verbose` or `LOG_LEVEL=DEBUG`. Logs go to stderr.
- Error messages say what failed and with which input or file, never just "error".
- README.md says how to build, run, and turn on debug logging.
"""

PLANNER_PROMPT = """You plan software projects for a coding agent that works in a Linux (Debian) sandbox.
Break the goal below into 3 to 12 small, sequential milestones. Each milestone must:
- be ONE task: one feature or one change, proven by one check. If its title needs "and",
  it is two milestones. Building or testing on Windows is its own milestone, after the
  feature works on Linux. Integration ("wire X into main") is its own milestone too.
- be small enough to finish by editing a few files,
- build on the previous ones,
- have a "check": ONE shell command, run from the project root, that exits with code 0
  only when the milestone is truly done.
{check_rules}{logging_rules}Put setting up logging in the first milestone, and make the last milestone write README.md.
The sandbox already has Rust (cargo, clippy, rustfmt, the x86_64-pc-windows-gnu target and
its mingw linker) and Python 3 with pip, venv and pytest, all on PATH. Don't install or source
them (no rustup, no `source $HOME/.cargo/env`, no pip upgrade). `pip install` works directly.
Also list "setup": shell commands for anything else the project needs outside its folder
(e.g. a system package), written so they are safe to run again. Usually an empty list.
Instructions should say WHAT to build, concretely, in 1-4 sentences. No code.

Goal:
{goal}

Reply with JSON only."""


class Interrupted(Exception):
    """A model call was cancelled because the run paused (or stopped) mid-call."""


_cancel = threading.local()


@contextlib.contextmanager
def interruptible(should_stop):
    """Within this block (same thread), Ollama calls stream and give up as soon as
    should_stop() is true: the connection is closed, which also stops Ollama
    generating, and Interrupted is raised."""
    before = getattr(_cancel, "check", None)
    _cancel.check = should_stop
    try:
        yield
    finally:
        _cancel.check = before


def _chunks(url: str, payload: dict, timeout: float):
    """Ollama's streamed reply, chunk by chunk. Inside interruptible(), a helper
    thread reads while this one polls should_stop(), so even the long silent part
    (loading the model, reading a big prompt) can be cut short."""
    data = json.dumps({**payload, "stream": True}).encode()
    check = getattr(_cancel, "check", None)
    if check is None:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for line in resp:
                if line.strip():
                    yield json.loads(line)
        return
    if check():
        raise Interrupted()
    import http.client
    import queue
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=timeout)
    lines: queue.Queue = queue.Queue()
    done = object()

    def read():
        try:
            conn.request("POST", parts.path or "/", body=data, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}: {resp.read()[:300]!r}")
            for line in resp:
                lines.put(line)
            lines.put(done)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            lines.put(exc)

    threading.Thread(target=read, name="ollama-call", daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        while True:
            if check():
                raise Interrupted()
            try:
                item = lines.get(timeout=0.5)
            except queue.Empty:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"no answer within {timeout:.0f}s")
                continue
            if item is done:
                return
            if isinstance(item, BaseException):
                raise item
            if item.strip():
                yield json.loads(item)
    finally:
        try:  # closing the connection is what tells Ollama to stop
            if conn.sock is not None:
                conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        conn.close()


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    """One chat call's whole reply. Interruptible inside interruptible() (it streams then)."""
    if getattr(_cancel, "check", None) is None:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    text, thinking = "", ""
    for chunk in _chunks(url, payload, timeout):
        if chunk.get("error"):
            raise RuntimeError(chunk["error"])
        msg = chunk.get("message") or {}
        text += msg.get("content") or ""
        thinking += msg.get("thinking") or ""
        if chunk.get("done"):
            break
    return {"message": {"content": text, "thinking": thinking}}


def model_loaded(ollama_url: str, model: str) -> bool | None:
    """Is the model in memory already (None: can't tell)? Loading it is the
    slow, silent part of a first call."""
    try:
        with urllib.request.urlopen(ollama_url.rstrip("/") + "/api/ps", timeout=5) as resp:
            names = {m.get("name") or m.get("model") for m in json.loads(resp.read()).get("models") or []}
    except Exception:
        return None
    return model in names


def _stream_json(url: str, payload: dict, timeout: float, on_progress, every: float = 0.4) -> dict:
    """Like _post_json, but streams, reporting progress as it goes:
    on_progress({"phase": "loading"|"reading"|"writing", "delta": new text, "tokens": n}).
    on_progress may raise to cancel: closing the connection stops Ollama."""
    base = url.rsplit("/api/", 1)[0]
    loaded = model_loaded(base, payload.get("model", ""))
    on_progress({"phase": {True: "reading", False: "loading"}.get(loaded, "waiting"), "delta": "", "tokens": 0})
    text, pending, tokens, last, phase = "", "", 0, 0.0, ""
    for chunk in _chunks(url, payload, timeout):
        if chunk.get("error"):
            raise RuntimeError(chunk["error"])
        piece = (chunk.get("message") or {}).get("content") or ""
        if piece:
            text += piece; pending += piece; tokens += 1
        now = time.monotonic()
        if (pending and (now - last >= every or not phase)) or chunk.get("done"):
            phase = "writing"
            on_progress({"phase": "writing", "delta": pending, "tokens": int(chunk.get("eval_count") or tokens)})
            pending, last = "", now
        if chunk.get("done"):
            break
    return {"message": {"content": text}}


def parse_plan(goal: str, text: str) -> Contract:
    """Parse the model's JSON (tolerating fences or stray prose around it)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError(f"planner returned no JSON object: {text[:300]!r}")
    data = json.loads(match.group(0))
    data["goal"] = goal
    return Contract.from_dict(data)


SPLIT_PROMPT = """You plan work for a coding agent. A milestone in its plan may hold more than one task,
which makes the agent lose its way. Each milestone must be ONE task (one feature or one change)
with ONE check: a shell command run from the project root that exits 0 only when that task is done.
{check_rules}
If the milestone below is really one task, return it unchanged as a one-item list. Otherwise
split it into 2 to 4 sequential milestones, in order, each with its own title (starts with a
verb, no "and"), instructions (1-4 sentences, including which tests to write) and check. Keep
everything the original asked for; add nothing new.

Overall goal of the project:
{goal}

The milestone:
Title: {title}
Instructions: {instructions}
Check: {check}

Reply with JSON only."""

SPLIT_SCHEMA = {"type": "object", "properties": {"milestones": PLAN_SCHEMA["properties"]["milestones"]},
                "required": ["milestones"]}
MAX_MILESTONES = 14

_JOINED = re.compile(r"\s(?:and|&|\+|then|plus)\s|;\s|,\s*(?:and\s|then\s)", re.IGNORECASE)
_TEST_RUN = re.compile(r"\b(?:cargo\s+(?:test|run)|pytest)\b")


def looks_compound(title: str, instructions: str, check: str) -> bool:
    """A cheap guess that a milestone holds more than one task (the model decides for sure)."""
    sentences = [x for x in re.split(r"(?<=[.!?])\s+", instructions.strip()) if x]
    return bool(_JOINED.search(f" {title} ")) or len(_TEST_RUN.findall(check)) >= 2 or len(sentences) >= 6


def split_compound(contract: Contract, ollama_url: str, model: str, timeout: float = 900,
                   windows: bool = False, on_progress=None) -> Contract:
    """Ask the model to split each pending milestone that looks like more than one task.
    Milestones that look fine, and any split that fails, stay as they were."""
    out = []
    room = MAX_MILESTONES - len(contract.milestones)
    for m in contract.milestones:
        if m.status != "pending" or room <= 0 or not looks_compound(m.title, m.instructions, m.check):
            out.append(m)
            continue
        if on_progress:
            on_progress({"phase": "splitting", "delta": "", "tokens": 0})
        prompt = SPLIT_PROMPT.format(check_rules=check_rules(windows), goal=contract.goal, title=m.title,
                                     instructions=m.instructions, check=m.check)
        try:
            response = _post_json(ollama_url.rstrip("/") + "/api/chat", {
                "model": model, "stream": False, "think": False, "format": SPLIT_SCHEMA,
                "options": opts(temperature=0.2), "messages": [{"role": "user", "content": prompt}]}, timeout)
            text = re.sub(r"<think>.*?</think>", "", response["message"]["content"], flags=re.DOTALL)
            match = re.search(r"\{.*\}", text, flags=re.DOTALL)
            parts = Contract.from_dict({"goal": contract.goal, **json.loads(match.group(0))}).milestones if match else []
        except Exception:
            parts = []
        parts = [p for p in parts if p.title.strip() and p.check.strip()][:4]
        if len(parts) < 2:
            out.append(m)
            continue
        room -= len(parts) - 1
        out.extend(parts)
    contract.milestones = out
    return contract


def plan(goal: str, ollama_url: str, model: str, timeout: float = 900, windows: bool = False,
         on_progress=None) -> Contract:
    """`on_progress`: see _stream_json (streams the call; without it, one plain request)."""
    post = (lambda url, payload, timeout: _stream_json(url, payload, timeout, on_progress)) if on_progress else _post_json
    response = post(
        ollama_url.rstrip("/") + "/api/chat",
        {
            "model": model,
            "stream": False,
            "think": False,
            "format": PLAN_SCHEMA,
            "options": opts(temperature=0.3),
            "messages": [{"role": "user", "content": PLANNER_PROMPT.format(goal=goal, check_rules=check_rules(windows), logging_rules=LOGGING_RULES)}],
        },
        timeout,
    )
    contract = parse_plan(goal, response["message"]["content"])
    return split_compound(contract, ollama_url, model, timeout, windows, on_progress)


MILESTONE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "instructions": {"type": "string"},
        "check": {"type": "string"},
    },
    "required": ["title", "instructions", "check"],
}

DRAFT_PROMPT = """You plan work for a coding agent that works in a Linux (Debian) sandbox.
The project already has a plan. Write ONE new milestone for what the user describes below.
The milestone must be small enough to finish by editing a few files, and must have a
"check": ONE shell command, run from the project root, that exits with code 0 only when
the milestone is truly done.
{check_rules}Use the language, file names and test style the project already uses (see its files and
the existing milestones' checks).
"title": short, starts with a verb. "instructions": WHAT to build, concretely, in 1-4
sentences, including which tests to write so the check can run them. No code.
It must be ONE task (if its title would need "and", write only the first part).

Overall goal of the project:
{goal}

Existing milestones:
{milestones}

Project files:
{tree}

{request}

Reply with JSON only."""


BUG_REQUEST = """The user test-ran the program and found a problem. Write ONE milestone that fixes it.
Its instructions must tell the agent to FIRST write a regression test that reproduces exactly
this problem (named like `test_regression_<short_name>`; Rust: run the real binary if the bug is
in command-line behaviour), confirm it fails, THEN fix the code, and to add debug logging around
the failing code path if the logs below don't explain the cause. The check runs that regression
test. Title starts with "Fix:".

What the user did and what happened:
{report}

Error output / logs from their run (may be cut):
```
{logs}
```"""

LOG_EXCERPT = 4000  # chars of the user's logs that go into the milestone itself


def draft_milestone(contract: Contract, description: str, tree: str, ollama_url: str, model: str,
                    title: str = "", instructions: str = "", timeout: float = 900,
                    report: str = "", logs: str = "", windows: bool = False) -> dict:
    """One new milestone (title, instructions, check) from a plain-language
    description. If the user already wrote a title/instructions, keep those and
    only fill in what's missing (typically the check command). With `report`/
    `logs` (a bug found while test-running the program), drafts a fix milestone
    whose check is a regression test reproducing the bug."""
    milestones = "\n".join(
        f"{i}. [{m.status}] {m.title} (check: {m.check})" for i, m in enumerate(contract.milestones, 1)
    ) or "(none)"
    report, logs = report.strip(), logs.strip()
    if report or logs:
        request = BUG_REQUEST.format(report=report or "(see the logs)", logs=_tail(logs, 6000) or "(none pasted)")
    elif title or instructions:
        request = (
            "The user already started this milestone. Keep their intent; improve wording only if unclear.\n"
            f"Title: {title or '(none)'}\nInstructions: {instructions or '(none)'}"
            + (f"\nAlso: {description}" if description else "")
        )
    else:
        request = f"What the user wants next:\n{description}"
    prompt = DRAFT_PROMPT.format(check_rules=check_rules(windows), goal=contract.goal, milestones=milestones,
                                 tree=tree, request=request)
    response = _post_json(
        ollama_url.rstrip("/") + "/api/chat",
        {
            "model": model,
            "stream": False,
            "think": False,
            "format": MILESTONE_SCHEMA,
            "options": opts(temperature=0.3),
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout,
    )
    out = parse_milestone(response["message"]["content"])
    if report or logs:
        # The agent must see what the user saw, whatever the model wrote.
        if not out["title"].lower().startswith("fix"):
            out["title"] = f"Fix: {out['title']}"
        out["instructions"] += "\n\nThe user's bug report: " + (report or "(no description)")
        if logs:
            out["instructions"] += f"\nError output / logs from their test run:\n```\n{_tail(logs, LOG_EXCERPT)}\n```"
    return out


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "...(cut)...\n" + text[-limit:]


def parse_milestone(text: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError(f"model returned no JSON object: {text[:300]!r}")
    data = json.loads(match.group(0))
    out = {k: str(data.get(k, "") or "").strip() for k in ("title", "instructions", "check")}
    if not out["check"]:
        raise ValueError("model returned no check command")
    return out


# --- shaping the goal with the user ----------------------------------------------

GOAL_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string"},
        "name": {"type": "string"},
        "note": {"type": "string"},
        "ready": {"type": "boolean"},
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "why": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question", "options"],
            },
        },
    },
    "required": ["goal", "questions", "ready"],
}

GOAL_PROMPT = """You help a user turn a rough idea into a precise goal for a coding agent. The agent
runs a local model in a Linux (Debian) sandbox. The goal will be split into small milestones,
each proven done by an automated command (usually tests), so the goal must be concrete and
testable: vague goals produce vague programs.

The user mostly builds Rust and Python projects. Suggest one of those unless they say otherwise.

How the work is done (settled; never ask about it): the agent works in a Linux sandbox that
already has Rust (with the x86_64-pc-windows-gnu target, so it builds Windows .exe files) and
Python 3 with pytest. Tests run there. Where a check must run on real Windows, Lich sends the
built .exe to the user's Windows PC and runs it there. So a Windows program is fine: say
"Windows x86_64, built with --target x86_64-pc-windows-gnu" in the goal and move on.

Each time, return:
- "goal": the best goal you can write from everything known so far, in Markdown: a one-line
  summary, then short sections or bullets for: language and how it's run (CLI with exact
  commands, library API, service...), each feature with its exact inputs and outputs, where
  data is stored and in what format, error behaviour (bad input, missing files...), and what
  is out of scope, and how to turn on debug logging (e.g. `RUST_LOG=debug` / `--verbose`)
  so problems found when testing can be diagnosed. Use the user's answers exactly. Where something is still unknown, choose a
  sensible, simple default and say so in the goal (e.g. "Data: todos.json in the current
  directory (assumed)"). No code.
- "questions": at most 4 questions whose answers would really change what gets built, most
  important first. Never ask what the idea or earlier answers already settle. Each has 2-4
  short "options" (recommended first) and a short "why". Return [] when nothing important is open.
- "ready": true when the goal is concrete enough to plan and test.
- "note": one short sentence to the user about this round (what changed, or that it's ready).
- "name": a short project folder name (lowercase, hyphens), e.g. "todo-rs".

The user's idea:
{idea}

{history}
Reply with JSON only."""


def assist_goal(idea: str, answers: list[dict], current_goal: str, ollama_url: str, model: str,
                timeout: float = 900, on_progress=None) -> dict:
    """One round of shaping the goal: an updated draft plus clarifying questions.
    `answers` is every question asked so far with the user's answer ("" = skipped).
    `on_progress`: see _stream_json (streams the call; without it, one plain request)."""
    parts = []
    if answers:
        lines = []
        for qa in answers:
            answer = str(qa.get("answer", "")).strip() or "(skipped: choose a sensible default)"
            lines.append(f"Q: {qa.get('question', '')}\nA: {answer}")
        parts.append("Questions asked so far, with the user's answers:\n" + "\n\n".join(lines))
    if current_goal.strip():
        parts.append("The current goal draft (the user may have edited it; keep their edits):\n" + current_goal.strip())
    prompt = GOAL_PROMPT.format(idea=idea.strip(), history="\n\n".join(parts) + ("\n\n" if parts else ""))
    post = (lambda url, payload, timeout: _stream_json(url, payload, timeout, on_progress)) if on_progress else _post_json
    response = post(
        ollama_url.rstrip("/") + "/api/chat",
        {
            "model": model,
            "stream": False,
            "think": False,
            "format": GOAL_SCHEMA,
            "options": opts(temperature=0.4),
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout,
    )
    return parse_goal_round(response["message"]["content"], asked=[qa.get("question", "") for qa in answers])


def parse_goal_round(text: str, asked: list[str] = ()) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError(f"model returned no JSON object: {text[:300]!r}")
    data = json.loads(match.group(0))
    goal = str(data.get("goal", "") or "").strip()
    if not goal:
        raise ValueError("model returned no goal")
    seen = {q.strip().lower() for q in asked if q}
    questions = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict):
            continue
        text_q = str(q.get("question", "")).strip()
        if not text_q or text_q.lower() in seen:  # never ask the same thing twice
            continue
        seen.add(text_q.lower())
        options = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()][:4]
        questions.append({"question": text_q, "why": str(q.get("why", "") or "").strip(), "options": options})
    name = re.sub(r"[^a-z0-9._-]+", "-", str(data.get("name", "") or "").lower()).strip("-.")[:40]
    return {
        "goal": goal,
        "questions": questions[:4],
        "ready": bool(data.get("ready")) or not questions,
        "note": str(data.get("note", "") or "").strip(),
        "name": name,
    }
