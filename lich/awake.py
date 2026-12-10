"""Keep a Windows PC from sleeping while Lich needs it, without keeping the screen on.

SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) asks Windows not to
sleep for as long as the request stands; the display still turns off on the
power plan's schedule. One-off ES_SYSTEM_REQUIRED pulses don't work for this:
they only hold sleep off while they keep coming, and once they stop Windows
sleeps on its original idle schedule (seen: asleep 12 s after the last pulse).

The request belongs to the thread that made it, so one long-lived thread owns it
(Hold), and is released by that thread or when the process ends.
Does nothing on other systems.
"""
from __future__ import annotations

import os
import threading
import time

ES_SYSTEM_REQUIRED = 0x00000001
ES_CONTINUOUS = 0x80000000
LINGER = 30 * 60.0  # stay up this long after the last need: the homelab's next step or a retry


def _set_state(on: bool) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


class Hold:
    """A standing 'don't sleep' request, switched on and off from any thread."""

    def __init__(self, set_state=_set_state):
        self._set_state = set_state
        self._want = False
        self._changed = threading.Event()
        self.on = False
        threading.Thread(target=self._own, name="keep-awake", daemon=True).start()

    def set(self, on: bool) -> None:
        if on != self._want:
            self._want = on
            self._changed.set()

    def _own(self) -> None:  # the one thread that holds the request
        while True:
            self._changed.wait()
            self._changed.clear()
            want = self._want
            if want != self.on:
                self._set_state(want)
                self.on = want


class Keeper:
    """Holds the PC awake while Ollama has a model loaded or Lich uses the PC,
    and for LINGER after the last of either."""

    def __init__(self, linger: float = LINGER, clock=time.monotonic, hold=None):
        self.linger = linger
        self.clock = clock
        self.hold = hold if hold is not None else Hold()
        self.last_needed = float("-inf")
        self.why = ""

    def touch(self) -> None:
        """Lich asked something of this PC (usage check or a test run)."""
        self.last_needed = self.clock()

    def tick(self, sample: dict | None = None) -> bool:
        """Call often (every few seconds). True while the PC is held awake."""
        now = self.clock()
        models = (sample or {}).get("models") or {}
        if models:
            self.last_needed = now
            self.why = "Ollama has " + ", ".join(sorted(models)) + " loaded"
        elif now - self.last_needed < self.linger:
            left = (self.linger - (now - self.last_needed)) / 60
            self.why = f"Lich or Ollama needed this PC lately; may sleep in {max(1, round(left))} min"
        else:
            self.why = ""
        awake = bool(self.why)
        self.hold.set(awake)
        return awake


class held:
    """While inside, hold the PC awake (for Lich itself running on Windows)."""

    def __enter__(self):
        self._hold = Hold() if os.name == "nt" else None
        if self._hold:
            self._hold.set(True)
        return self

    def __exit__(self, *exc):
        if self._hold:
            self._hold.set(False)
        return False
