"""The consultant: a bigger, slower model for the few calls where being smarter
matters more than being fast (planning, help requests, a milestone that's taking
too long, the final review). It may spill from VRAM into RAM; that's fine for a
handful of calls. Without `consult_model`, or when it fails, the main model answers.
"""
from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")

# What the consultant may be used for: task -> the setting that switches it on.
TASKS = {
    "plan": "consult_plan",        # turning a goal into milestones
    "review": "consult_review",    # the final review's requirements
    "rescue": "consult_rescue",    # help requests nobody answered
    "stuck": "consult_stuck",      # a milestone that's taking too long (consult_after_minutes)
    "goal": "consult_goal",        # "shape with assist" on a new project
    "draft": "consult_draft",      # drafting one new milestone
    "ideas": "consult_ideas",      # the ideas chat
    "takeover": "consult_takeover",  # work on a milestone itself after consult_takeover_after restarts
}


def uses(settings, task: str | None) -> bool:
    """Whether `task` goes to the consultant (one is set and the task is switched on)."""
    if not (settings.consult_model or "").strip():
        return False
    return task is None or bool(getattr(settings, TASKS[task], False))


def consultant(settings, task: str | None = None) -> tuple[str, str, int] | None:
    """(url, model, timeout) of the consultant, or None when none is set
    (or `task` is switched off for it)."""
    if not uses(settings, task):
        return None
    model = settings.consult_model.strip()
    return ((settings.consult_url or "").strip() or settings.ollama_url, model,
            int(settings.consult_timeout or settings.llm_timeout))


def pick(settings, task: str) -> tuple[str, str, int]:
    """(url, model, timeout) to use for `task`: the consultant or the main model."""
    return consultant(settings, task) or (settings.ollama_url, settings.model, settings.llm_timeout)


class Pausable:
    """How a run lets model calls give way to you: `hold()` waits while paused,
    `paused()` says a pause started, `check_stop()` raises when the run stops."""

    def __init__(self, hold: Callable[[], None], paused: Callable[[], bool], check_stop: Callable[[], None],
                 expect: Callable[[str], None] | None = None):
        self.hold, self.paused, self.check_stop = hold, paused, check_stop
        self.expect = expect or (lambda model: None)  # tell the pause watcher a model may be loading


def _call(fn, url, model, timeout, pause: Pausable | None, log):
    """fn once, or, during a run, again after each pause: a pause cuts the call
    short (Ollama stops, the model can be unloaded) and it's asked anew on resume.
    A pause is never a failure, so it never falls back to the other model."""
    from .planner import Interrupted, interruptible

    if pause is None:
        return fn(url, model, timeout)
    while True:
        pause.check_stop()
        pause.hold()  # don't load a big model while you're using the computer
        pause.check_stop()
        stopped = []

        def should_stop() -> bool:
            if pause.paused():
                return True
            try:
                pause.check_stop()
            except BaseException:
                stopped.append(True)
                return True
            return False

        pause.expect(model)
        try:
            with interruptible(should_stop):
                return fn(url, model, timeout)
        except Interrupted:
            if stopped:
                pause.check_stop()  # raises: the run stopped
            if log:
                log(f"Paused while {model} was answering: cancelled the call; it's asked again when you're done.")


def ask(settings, fn: Callable[[str, str, int], T], log: Callable[[str], None] | None = None,
        task: str | None = None, record: Callable[[dict], None] | None = None,
        pause: Pausable | None = None) -> tuple[T, str, float]:
    """fn(url, model, timeout) with the consultant (when it's on for `task`),
    falling back to the main model. Returns (result, the model that answered, seconds).
    `record` gets one dict per call: task, consultant (bool), model, seconds, ok,
    fell_back (the consultant failed and the main model answered).
    `pause` (during a run): calls wait out pauses and are cut short by one."""
    def note(**entry):
        if record:
            try:
                record({"task": task or "other", **entry})
            except Exception:
                pass

    who = consultant(settings, task)
    fell_back = False
    if who is not None:
        started = time.monotonic()
        try:
            out = _call(fn, *who, pause, log)
        except Exception as exc:
            if pause is not None:
                pause.check_stop()  # the run stopping isn't the consultant failing: no fallback
            note(consultant=True, model=who[1], seconds=round(time.monotonic() - started), ok=False)
            fell_back = True
            if log:
                log(f"The consultant {who[1]} failed ({type(exc).__name__}: {str(exc)[:200]}); asking {settings.model} instead.")
        else:
            secs = time.monotonic() - started
            note(consultant=True, model=who[1], seconds=round(secs), ok=True)
            return out, who[1], secs
    started = time.monotonic()
    try:
        out = _call(fn, settings.ollama_url, settings.model, settings.llm_timeout, pause, log)
    except Exception:
        note(consultant=False, model=settings.model, seconds=round(time.monotonic() - started), ok=False,
             fell_back=fell_back)
        raise
    secs = time.monotonic() - started
    note(consultant=False, model=settings.model, seconds=round(secs), ok=True, fell_back=fell_back)
    return out, settings.model, secs
