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


def ask(settings, fn: Callable[[str, str, int], T], log: Callable[[str], None] | None = None,
        task: str | None = None) -> tuple[T, str, float]:
    """fn(url, model, timeout) with the consultant (when it's on for `task`),
    falling back to the main model. Returns (result, the model that answered, seconds)."""
    who = consultant(settings, task)
    if who is not None:
        started = time.monotonic()
        try:
            return fn(*who), who[1], time.monotonic() - started
        except Exception as exc:
            if log:
                log(f"The consultant {who[1]} failed ({type(exc).__name__}: {str(exc)[:200]}); asking {settings.model} instead.")
    started = time.monotonic()
    return fn(settings.ollama_url, settings.model, settings.llm_timeout), settings.model, time.monotonic() - started
