"""Keep a Windows PC from sleeping while Lich needs it, without keeping the screen on.

Windows counts down to sleep from the last input. SetThreadExecutionState with
ES_SYSTEM_REQUIRED (and not ES_DISPLAY_REQUIRED) resets that countdown for the
system only: the display still turns off on schedule, the PC stays up. A pulse
every half minute is enough; once pulses stop, the normal power plan applies again.
Does nothing on other systems.
"""
from __future__ import annotations

import os
import time

ES_SYSTEM_REQUIRED = 0x00000001
PULSE_EVERY = 30.0     # seconds between pulses
LINGER = 10 * 60.0     # stay awake this long after Lich last used the PC


def pulse() -> bool:
    """Reset the system sleep countdown once (not the display's). True if it worked."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED))
    except Exception:
        return False


class Keeper:
    """Decides when to pulse: while Ollama has a model loaded, or Lich used the PC lately."""

    def __init__(self, linger: float = LINGER, clock=time.monotonic, do_pulse=pulse):
        self.linger = linger
        self.clock = clock
        self.do_pulse = do_pulse
        self.last_used = float("-inf")
        self.last_pulse = float("-inf")
        self.why = ""

    def touch(self) -> None:
        """Lich asked something of this PC (usage check or a test run)."""
        self.last_used = self.clock()

    def tick(self, sample: dict | None = None) -> bool:
        """Call often; pulses at most every PULSE_EVERY seconds while needed. True if awake is held."""
        now = self.clock()
        models = (sample or {}).get("models") or {}
        if models:
            self.why = "Ollama has " + ", ".join(sorted(models)) + " loaded"
        elif now - self.last_used < self.linger:
            self.why = "Lich used this PC in the last %d min" % round(self.linger / 60)
        else:
            self.why = ""
            return False
        if now - self.last_pulse >= PULSE_EVERY:
            self.last_pulse = now
            self.do_pulse()
        return True


class held:
    """While inside, pulse in the background (for Lich itself running on Windows)."""

    def __enter__(self):
        import threading

        self._done = threading.Event()
        if os.name == "nt":
            def loop():
                pulse()
                while not self._done.wait(PULSE_EVERY):
                    pulse()
            threading.Thread(target=loop, name="keep-awake", daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._done.set()
        return False
