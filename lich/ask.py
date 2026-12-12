"""Talking to the agent when it isn't mid-turn.

While a turn runs, a message from the page goes into the agent's own
conversation (Supervisor.interject). Otherwise (between turns, while Lich
waits for an answer, after the run) the agent model answers here instead:
from the goal, the milestones and the end of the run's chat log, without
tools. Both the question and the answer are added to chat.jsonl, so they
show up in the agent chat and later questions see earlier ones.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Iterator

from .chat import clean_terminal
from .contract import Contract
from .ideas import ThinkSplitter, ollama_stream
from .log import RunLog

SYSTEM = """You are the coding agent that Lich (a supervisor) runs on this project. The user is watching the
run and is asking you about it, usually to find out what is wrong. You can't run tools right now: answer from
the transcript below. Be concrete and honest: what you were doing, what failed and why you think so, what you
were unsure of, and what would help (a hint, a changed check, a fact about their machine). Say plainly when
the transcript doesn't show something instead of guessing. Keep it short."""

TRANSCRIPT_CHARS = 24000   # the end of the run, as text
LINE_CHARS = 1500          # one record at most


def _line(r: dict) -> str:
    role, text = r.get("role", ""), str(r.get("text") or "")
    if role == "tool_call":
        args = r.get("args") or {}
        what = args.get("command") if isinstance(args.get("command"), str) else r.get("summary") or r.get("tool")
        return f"[you called {r.get('tool')}] {what}"
    if role == "tool_result":
        return f"[result of {r.get('tool')}] {clean_terminal(text)[0]}"
    if role == "check":
        state = "passed" if r.get("passed") else f"failed (exit {r.get('exit_code')})"
        out = clean_terminal(text)[0]
        return f"[Lich ran the check `{r.get('command', '')}`: {state}; decision: {r.get('decision', '')} {r.get('reason', '')}]\n{out}"
    if role == "agent":
        return f"[you] {text}"
    if role in ("supervisor", "supervisor_note"):
        return f"[Lich to you] {text}"
    if role == "user_note":
        return f"[the user] {text}"
    if role == "system":
        return f"[note] {text}"
    return ""


def transcript(records: list[dict], limit: int = TRANSCRIPT_CHARS) -> str:
    """The newest records as plain text, fitted to `limit` characters."""
    lines, total = [], 0
    for r in reversed(records):
        line = _line(r)
        if not line:
            continue
        if len(line) > LINE_CHARS:
            line = line[:LINE_CHARS * 2 // 3] + " ... " + line[-LINE_CHARS // 3:]
        total += len(line) + 1
        if total > limit and lines:
            break
        lines.append(line)
    return "\n".join(reversed(lines))


def overview(contract: Contract | None) -> str:
    if contract is None:
        return ""
    rows = [f"Goal: {contract.goal}", "Milestones:"]
    for i, m in enumerate(contract.milestones, 1):
        rows.append(f"  {i}. [{m.status}] {m.title} (check: {m.check})")
    return "\n".join(rows)


def ask(project_dir: Path, text: str, settings, log: RunLog | None = None,
        stream: Callable[[str, dict, float], Iterator[dict]] = ollama_stream) -> Iterator[dict]:
    """Yields {"type": "thinking"|"text", "text"} pieces, then {"type": "done"}
    (or {"type": "error", "text"}). Saves the question and the answer."""
    log = log or RunLog(project_dir, echo=False)
    records = log.read_chat(limit=400)
    try:
        contract = Contract.load(project_dir)
    except (OSError, ValueError):
        contract = None
    log.chat({"role": "user_note", "text": text, "asked": True})
    context = overview(contract) + "\n\nThe end of the run so far:\n" + (transcript(records) or "(nothing yet)")
    payload = {
        "model": settings.model, "stream": True,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": context + "\n\nThe user asks:\n" + text}],
    }
    from .ollama_opts import opts

    payload["options"] = opts(temperature=settings.temperature, num_predict=settings.max_output_tokens)
    answer, thinking, started = "", "", time.monotonic()
    splitter = ThinkSplitter()
    failed = ""
    try:
        gen = stream(settings.ollama_url, payload, settings.llm_timeout)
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
                    else:
                        answer += piece
                    yield {"type": kind, "text": piece}
        finally:
            gen.close()
    except GeneratorExit:  # the page stopped it: keep what was written
        _save(log, answer, thinking, started, stopped=True)
        raise
    except Exception as exc:
        failed = f"The model call failed: {exc}"
    _save(log, answer, thinking, started)
    yield {"type": "error", "text": failed} if failed else {"type": "done"}


def _save(log: RunLog, answer: str, thinking: str, started: float, stopped: bool = False) -> None:
    if not answer.strip() and not thinking.strip():
        return
    rec = {"role": "agent", "text": answer.strip(), "asked": True, "seconds": round(time.monotonic() - started, 1)}
    if thinking.strip():
        rec["thinking"] = thinking.strip()
    if stopped:
        rec["stopped"] = True
    log.chat(rec)
