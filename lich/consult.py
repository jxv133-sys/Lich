"""The consultant: a bigger, slower model for the few calls where being smarter
matters more than being fast (planning, help requests, a milestone that's taking
too long, the final review). It may spill from VRAM into RAM; that's fine for a
handful of calls. Without `consult_model`, or when it fails, the main model answers.
"""
from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")


def consultant(settings) -> tuple[str, str, int] | None:
    """(url, model, timeout) of the consultant, or None when none is set."""
    model = (settings.consult_model or "").strip()
    if not model:
        return None
    return ((settings.consult_url or "").strip() or settings.ollama_url, model,
            int(settings.consult_timeout or settings.llm_timeout))


def ask(settings, fn: Callable[[str, str, int], T], log: Callable[[str], None] | None = None) -> tuple[T, str, float]:
    """fn(url, model, timeout) with the consultant, falling back to the main model.
    Returns (result, the model that answered, seconds it took)."""
    who = consultant(settings)
    if who is not None:
        started = time.monotonic()
        try:
            return fn(*who), who[1], time.monotonic() - started
        except Exception as exc:
            if log:
                log(f"The consultant {who[1]} failed ({type(exc).__name__}: {str(exc)[:200]}); asking {settings.model} instead.")
    started = time.monotonic()
    return fn(settings.ollama_url, settings.model, settings.llm_timeout), settings.model, time.monotonic() - started
