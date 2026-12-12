"""Step aside while you use the computer.

Lich shares the PC with you: the model fills the GPU, builds use CPU and RAM.
When you need the machine (a game or editor takes VRAM, or you're at the
keyboard and memory is tight), the gate pauses the agent between steps (a
reply being written is cut off and redone later), unloads the model so its
VRAM is yours, and picks up once the machine has been free for a while.

What counts as "you" is everything except Ollama: its share of VRAM and RAM
(from /api/ps) is subtracted, so Lich never pauses because of itself.

Measured on the machine Ollama runs on: here, when Ollama is local, or by
`lich pc` running on that machine (set `windows_pc`).

    VRAM  other programs use >= pause_vram_mb and the model no longer fits
          next to them (NVIDIA, via nvidia-smi). Applies even if you're on a
          controller, which doesn't count as input.
    RAM   you're active (input in the last pause_idle_seconds; always "active"
          where idle time can't be read) and less than pause_ram_free_mb
          would be free without Ollama.
    CPU   you're active and the CPU is above pause_cpu_percent (0 = off: the
          agent's own builds count here, since they can't be told apart).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from urllib.parse import urlparse

MB = 1024 * 1024
ROOM_MB = 512  # spare VRAM the model needs beyond its own size


# --- measuring ---------------------------------------------------------------------

def _gpu() -> dict:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, "--query-gpu=memory.total,memory.used,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5,
                             **({"creationflags": 0x08000000} if os.name == "nt" else {}))  # no console window
        total, used, util = (float(x) for x in out.stdout.splitlines()[0].split(","))
    except Exception:
        return {}
    return {"vram_total_mb": total, "vram_used_mb": used, "gpu_percent": util}


def _ollama(url: str) -> dict:
    """What Ollama itself holds: VRAM and RAM of its loaded models, and the largest one."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/ps", timeout=5) as resp:
            models = json.loads(resp.read()).get("models") or []
    except Exception:
        return {}
    vram = sum(int(m.get("size_vram") or 0) for m in models) / MB
    ram = sum(max(0, int(m.get("size") or 0) - int(m.get("size_vram") or 0)) for m in models) / MB
    return {"ollama_vram_mb": vram, "ollama_ram_mb": ram,
            "models": {m.get("name") or m.get("model", ""): int(m.get("size_vram") or 0) / MB for m in models}}


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _MEM(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    def _ram() -> dict:
        m = _MEM(); m.dwLength = ctypes.sizeof(_MEM)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return {}
        return {"ram_total_mb": m.ullTotalPhys / MB, "ram_free_mb": m.ullAvailPhys / MB}

    def _cpu_times() -> tuple[float, float] | None:
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        val = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime  # noqa: E731
        return float(val(idle)), float(val(kernel) + val(user))  # kernel time includes idle time

    _NO_WINDOW = 0x08000000

    def _pids_named(names: set[str]) -> set[int]:
        try:
            out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10,
                                 creationflags=_NO_WINDOW).stdout
        except Exception:
            return set()
        import csv
        import io
        return {int(r[1]) for r in csv.reader(io.StringIO(out)) if len(r) > 1 and r[0].lower() in names and r[1].isdigit()}

    def _gpu3d() -> float | None:
        """How busy the GPU's 3D engine is, from everything but Ollama and the
        desktop compositor: games and 3D apps. Ollama's model runner can show up
        on the 3D engine too (llama-server.exe on newer Ollama), so every Ollama
        process is left out. English counter names."""
        try:
            out = subprocess.run(["typeperf", r"\GPU Engine(*engtype_3D)\Utilization Percentage", "-sc", "2", "-si", "1"],
                                 capture_output=True, text=True, timeout=15, creationflags=_NO_WINDOW).stdout
        except Exception:
            return None
        return parse_gpu3d(out, _pids_named(NOT_GAMES))

    def _idle_seconds() -> float | None:
        info = _INPUT(); info.cbSize = ctypes.sizeof(_INPUT)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
else:
    def _ram() -> dict:
        try:
            info = dict(line.split(":", 1) for line in open("/proc/meminfo", encoding="ascii"))
            kb = lambda k: int(info[k].split()[0]) / 1024  # noqa: E731
            return {"ram_total_mb": kb("MemTotal"), "ram_free_mb": kb("MemAvailable")}
        except Exception:
            return {}

    def _cpu_times() -> tuple[float, float] | None:
        try:
            fields = [float(x) for x in open("/proc/stat", encoding="ascii").readline().split()[1:]]
        except Exception:
            return None
        return fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)

    def _idle_seconds() -> float | None:
        return None  # no portable way on Linux without a desktop session

    def _gpu3d() -> float | None:
        return None


# Processes whose GPU use is never "the user is gaming": the desktop compositor
# and Ollama's own processes (the model runner is llama-server.exe on newer
# Ollama, ollama_llama_server.exe on older; it can load the 3D engine).
NOT_GAMES = frozenset({"dwm.exe", "ollama.exe", "ollama app.exe", "ollama_llama_server.exe", "llama-server.exe"})


def parse_gpu3d(out: str, skip_pids: set[int]) -> float | None:
    """typeperf's CSV for the GPU Engine 3D counters -> total % over the last
    sample, leaving out `skip_pids` (Ollama, the desktop compositor)."""
    import csv
    import io
    import re

    rows = [r for r in csv.reader(io.StringIO(out)) if len(r) > 1]
    if len(rows) < 2 or not rows[0][0].startswith("(PDH-CSV"):
        return None
    # Only rows shaped like the header are samples: typeperf ends with
    # "Exiting, please wait..." (whose comma makes it look like a 2-column row).
    header = rows[0]
    data = [r for r in rows[1:] if len(r) == len(header)]
    if not data:
        return None
    last = data[-1]
    total = 0.0
    for name, value in zip(header[1:], last[1:]):
        m = re.search(r"pid_(\d+)_", name)
        if m and int(m.group(1)) in skip_pids:
            continue
        try:
            total += float(value or 0)
        except ValueError:
            pass
    return round(min(100.0, total), 1)


class Meter:
    """Samples this machine. CPU % is measured between two calls."""

    def __init__(self, ollama_url: str):
        self.ollama_url = ollama_url
        self._last_cpu = _cpu_times()

    def sample(self) -> dict:
        s: dict = {"at": time.time()}
        s.update(_gpu())
        s.update(_ollama(self.ollama_url))
        s.update(_ram())
        now = _cpu_times()
        if now and self._last_cpu and now[1] > self._last_cpu[1]:
            idle, total = now[0] - self._last_cpu[0], now[1] - self._last_cpu[1]
            s["cpu_percent"] = round(100 * (1 - idle / total), 1)
        self._last_cpu = now
        s["idle_seconds"] = _idle_seconds()
        g3d = _gpu3d()
        if g3d is not None:
            s["gpu3d_percent"] = g3d
        return s


def fetch_probe(url: str, timeout: float = 5) -> dict:
    with urllib.request.urlopen(url.rstrip("/") + "/usage", timeout=timeout) as resp:
        return json.loads(resp.read())


def _own_addresses() -> set[str]:
    import socket

    names = {"localhost", "127.0.0.1", "::1", "0.0.0.0", socket.gethostname().lower()}
    try:
        names.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:  # the address this machine uses on the LAN (no packet is sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            names.add(s.getsockname()[0])
    except OSError:
        pass
    return names


def is_local(url: str) -> bool:
    """Does `url` point at this machine (by name, loopback or one of its own addresses)?"""
    host = (urlparse(url).hostname or "").lower()
    return host in _own_addresses()


# --- deciding -------------------------------------------------------------------------

LOAD_GRACE = 15 * 60   # longest a model may take to load (a big one spilling into RAM is slow)
SETTLE = 20            # seconds after it shows up in Ollama before memory counts again


def busy_reasons(s: dict, settings, model_mb: float, loading: bool = False) -> list[str]:
    """Why the machine is busy with your work right now ([] = it isn't).
    `loading`: Lich is loading a model right now. Until Ollama lists it, the
    memory it takes looks like another program's, so VRAM and RAM don't count."""
    reasons = []
    if s.get("vram_total_mb") and settings.pause_vram_mb and not loading:
        others = max(0.0, s["vram_used_mb"] - s.get("ollama_vram_mb", 0))
        fits = s["vram_total_mb"] - others >= model_mb + ROOM_MB if model_mb else False
        if others >= settings.pause_vram_mb and not fits:
            reasons.append(f"other programs use {others / 1024:.1f} GB of VRAM")
    if settings.pause_gpu_percent and s.get("gpu3d_percent") is not None and s["gpu3d_percent"] >= settings.pause_gpu_percent:
        reasons.append(f"a game or 3D app keeps the GPU {s['gpu3d_percent']:.0f}% busy")
    idle = s.get("idle_seconds")
    active = idle is None or idle < settings.pause_idle_seconds
    if active and s.get("ram_total_mb") and settings.pause_ram_free_mb and not loading:
        free = s["ram_free_mb"] + s.get("ollama_ram_mb", 0)  # as if Ollama weren't there
        if free < settings.pause_ram_free_mb:
            reasons.append(f"only {free / 1024:.1f} GB of RAM free")
    if active and settings.pause_cpu_percent and s.get("cpu_percent", 0) >= settings.pause_cpu_percent:
        reasons.append(f"CPU at {s['cpu_percent']:.0f}%")
    return reasons


def describe(s: dict, model_mb: float = 0.0) -> str:
    """What the gate sees, in one line."""
    if not s:
        return "no readings yet"
    parts = []
    if s.get("gpu3d_percent") is not None:
        parts.append(f"GPU 3D {s['gpu3d_percent']:.0f}%")
    if s.get("vram_total_mb"):
        others = max(0.0, s["vram_used_mb"] - s.get("ollama_vram_mb", 0))
        parts.append(f"VRAM {s['vram_used_mb'] / 1024:.1f}/{s['vram_total_mb'] / 1024:.1f} GB "
                     f"(Ollama {s.get('ollama_vram_mb', 0) / 1024:.1f}, others {others / 1024:.1f})")
    else:
        parts.append("VRAM unknown (no nvidia-smi)")
    if s.get("ram_total_mb"):
        parts.append(f"RAM free {s['ram_free_mb'] / 1024:.1f} GB")
    if s.get("cpu_percent") is not None:
        parts.append(f"CPU {s['cpu_percent']:.0f}%")
    idle = s.get("idle_seconds")
    parts.append("last input " + (f"{idle:.0f} s ago" if idle is not None else "unknown"))
    if model_mb:
        parts.append(f"model needs {model_mb / 1024:.1f} GB")
    if s.get("awake"):
        parts.append("PC kept awake (screen may sleep)")
    return " · ".join(parts)


def unload_model(ollama_url: str, model: str) -> None:
    """Ask Ollama to free the model's memory now (it reloads on the next call)."""
    req = urllib.request.Request(ollama_url.rstrip("/") + "/api/generate",
                                 data=json.dumps({"model": model, "keep_alive": 0}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def unload_models(settings) -> None:
    """Free the main model and the consultant (if one is set) for you."""
    from . import consult

    models = [(settings.ollama_url, settings.model)]
    who = consult.consultant(settings)
    if who is not None and (who[0], who[1]) not in models:
        models.append((who[0], who[1]))
    errors = []
    for url, model in models:
        try:
            unload_model(url, model)
        except Exception as exc:
            errors.append(f"{model}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))


class UsageGate:
    """Watches the machine in a background thread and holds the agent while
    you're using it. `wait()` blocks while paused; `paused` is cheap to poll
    (the agent loop checks it while a reply streams in).

    Pauses after `pause_after` seconds of being busy, resumes after
    `resume_after` seconds of being free, so a short spike doesn't flap it.
    """

    def __init__(self, settings, measure: Callable[[], dict], on_change: Callable[[bool, dict], None] | None = None,
                 unload: Callable[[], None] | None = None, clock: Callable[[], float] = time.monotonic,
                 interval: float = 5.0, on_sample: Callable[[], None] | None = None):
        self.settings = settings
        self.measure = measure
        self.on_change = on_change or (lambda paused, info: None)
        self.unload = unload
        self.clock = clock
        self.interval = interval
        self.on_sample = on_sample or (lambda: None)
        self.model_mb = 0.0      # VRAM our model takes when loaded (learned from /api/ps)
        self.reasons: list[str] = []
        self.since: float | None = None   # wall time the pause began
        self.last: dict = {}
        self.error = ""
        self._paused_done = 0.0  # seconds of finished pauses
        self._busy_since: float | None = None
        self._free_since: float | None = None
        self._override = False  # "resume now": ignore until the machine is free once
        self._expecting: dict[str, float] = {}  # model -> when Lich asked for it (it may be loading)
        self._paused = threading.Event()
        self._resumed = threading.Event(); self._resumed.set()
        self._closed = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def paused_total(self) -> float:
        """Seconds spent paused so far, the current pause included."""
        since = self.since
        return self._paused_done + (time.time() - since if self.paused and since else 0.0)

    def info(self) -> dict:
        return {"paused": self.paused, "reasons": self.reasons, "since": self.since,
                "resume_after": self.settings.resume_after, "sample": self.last, "error": self.error}

    # --- the loop -------------------------------------------------------------

    def start(self) -> UsageGate:
        self._thread = threading.Thread(target=self._loop, name="usage-gate", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._closed.set()
        self._set(False, [])

    def _loop(self) -> None:
        while not self._closed.is_set():
            self.check_now()
            self._closed.wait(self.interval)

    def check_now(self) -> None:
        """Take one sample and update the state (the thread calls this)."""
        try:
            self._check()
        finally:
            try:
                self.on_sample()
            except Exception:
                pass

    def _check(self) -> None:
        try:
            s = self.measure()
            self.error = ""
        except Exception as exc:  # can't measure: never hold the agent because of that
            self.error = f"{type(exc).__name__}: {exc}"
            self._busy_since = None
            if self.paused:
                self._set(False, [])
            return
        self.last = s
        mine = (s.get("models") or {}).get(self.settings.model)
        if mine:
            self.model_mb = mine
        now = self.clock()
        reasons = busy_reasons(s, self.settings, self.model_mb, loading=self._loading(s, now))
        if reasons:
            self._free_since = None
            self._busy_since = self._busy_since if self._busy_since is not None else now
            if self.paused:
                self.reasons = reasons
            elif not self._override and now - self._busy_since >= self.settings.pause_after:
                self._set(True, reasons)
        else:
            self._busy_since = None
            self._override = False
            self._free_since = self._free_since if self._free_since is not None else now
            if self.paused and now - self._free_since >= self.settings.resume_after:
                self._set(False, [])

    def expect(self, model: str) -> None:
        """Lich is about to call `model`: if it isn't loaded, the memory it takes
        while loading is ours, not a game's."""
        if model and model not in (self.last.get("models") or {}) and model not in self._expecting:
            self._expecting[model] = self.clock()

    def _loading(self, s: dict, now: float) -> bool:
        listed = s.get("models") or {}
        loading = False
        for model, since in list(self._expecting.items()):
            if model in listed and since > now - LOAD_GRACE:
                # loaded: give the numbers a moment to settle, then forget it
                self._expecting[model] = min(since, now - LOAD_GRACE + SETTLE)
            if now - self._expecting[model] >= LOAD_GRACE:
                del self._expecting[model]
            else:
                loading = True
        return loading

    def resume_now(self) -> None:
        """The user says go on: resume, and don't pause again until the machine
        has been free once."""
        self._override = True
        self._set(False, [])

    def _set(self, paused: bool, reasons: list[str]) -> None:
        if paused == self.paused:
            return
        self.reasons = reasons
        if paused:
            self.since = time.time()
            self._resumed.clear()
            self._paused.set()
            if self.unload is not None:
                try:
                    self.unload()
                except Exception as exc:
                    self.error = f"could not unload the model: {exc}"
            self.on_change(True, self.info())
        else:
            info = {**self.info(), "paused_for": time.time() - self.since if self.since else 0}
            self._paused_done += info["paused_for"]
            self.since = None
            self._paused.clear()
            self._resumed.set()
            self.on_change(False, info)

    def wait(self, stop: threading.Event | None = None) -> float:
        """Block while paused (or until `stop` is set). Returns seconds waited."""
        start = time.monotonic()
        while self.paused and not (stop is not None and stop.is_set()) and not self._closed.is_set():
            self._resumed.wait(0.5)
        return time.monotonic() - start


def gate_for(settings, on_change=None, log=print, on_sample=None) -> UsageGate | None:
    """The gate for a run, or None if pausing is off or can't measure the right machine."""
    if not settings.pause_on_user:
        return None
    if settings.windows_pc:
        url = settings.windows_pc
        measure = lambda: fetch_probe(url)  # noqa: E731
    elif is_local(settings.ollama_url):
        measure = Meter(settings.ollama_url).sample
    else:
        log("Pause while you use the computer is off: Ollama runs on another machine. Run `lich pc` there "
            "and set windows_pc (Windows PC address) to it to turn it on.")
        return None
    unload = (lambda: unload_models(settings)) if settings.pause_unload else None
    return UsageGate(settings, measure, on_change=on_change, unload=unload, on_sample=on_sample)
