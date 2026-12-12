"""Real Windows tests on your gaming PC, only when a check asks for them.

A milestone check can end with a Windows part:

    cargo build --target x86_64-pc-windows-gnu && windows: target\\x86_64-pc-windows-gnu\\debug\\todo.exe list

The part before `windows:` runs in the sandbox as usual (it builds the .exe).
The part after it runs on the PC, through `lich pc`:

    1. Lich zips the project: sources and data, plus only the built Windows
       binaries from target/ (no .git, no build cache, no Lich state).
    2. `lich pc` unpacks it into a fresh folder under C:\\lich-runs that only it
       and the test user can open, and runs the command in cmd.exe there as
       `lich-test`: a standard (non-admin) local user created by
       `lich pc --setup`, hidden from the sign-in screen, with no access to
       your own files.
    3. It returns the exit code and output, kills anything the command left
       running, and deletes the folder.

`lich pc` also serves /usage, so Lich can pause while you use the PC
(see usage.py). Runs need the token `lich pc --setup` prints; /usage doesn't.
"""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from .watchdog import CheckResult

MARK = "windows:"
TEST_USER = "lich-test"
RUNS_DIR = r"C:\lich-runs"
MAX_ARCHIVE = 300 * 1024 * 1024
OUTPUT_CHARS = 200_000
SKIP_DIRS = {".git", ".lich", ".supervisor", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache"}
WIN_TARGETS = ("x86_64-pc-windows-gnu", "x86_64-pc-windows-msvc", "i686-pc-windows-gnu")
BINARY_SUFFIXES = (".exe", ".dll", ".pdb")


# --- the check ------------------------------------------------------------------------
TARGET_SCRATCH = {"deps", "build", "incremental", ".fingerprint", "examples"}


def split_check(check: str) -> tuple[str, str | None]:
    """(sandbox part, Windows part or None). The Windows part follows the
    first `windows:` at the start of the check or right after `&&`."""
    text = check.strip()
    if text.startswith(MARK):
        return "", text[len(MARK):].strip()
    head, sep, tail = text.partition("&& " + MARK)
    if not sep:
        head, sep, tail = text.partition("&&" + MARK)
    if not sep:
        return text, None
    return head.rstrip(), tail.strip()


def package(project_dir: Path) -> bytes:
    """The project as a zip for the PC: sources and data, plus every built
    Windows binary (.exe/.dll/.pdb) anywhere under target/, except cargo's
    intermediate dirs (deps, build, incremental). A check may copy its exe
    to target\\app.exe, so that has to arrive too."""
    root = Path(project_dir)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            parts = rel.parts
            if any(p in SKIP_DIRS for p in parts) or not path.is_file() or path.is_symlink():
                continue
            if parts[0] == "target":
                ok = (path.suffix.lower() in BINARY_SUFFIXES
                      and not any(p in TARGET_SCRATCH for p in parts[1:-1]))
                if not ok:
                    continue
            zf.write(path, PurePosixPath(*parts).as_posix())
            if buf.tell() > MAX_ARCHIVE:
                raise ValueError(f"the project is over {MAX_ARCHIVE // (1024 * 1024)} MB without build output; "
                                 "too big to send to the Windows PC")
    return buf.getvalue()


class WindowsPC:
    """Lich's side: sends a project and a command to `lich pc`."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def run(self, project_dir: Path, command: str, timeout: int) -> CheckResult:
        started = time.monotonic()
        try:
            archive = package(project_dir)
        except (OSError, ValueError) as exc:
            return CheckResult(False, -1, "", time.monotonic() - started, infra=f"packaging for Windows: {exc}")
        body = json.dumps({"command": command, "timeout": timeout,
                           "archive": base64.b64encode(archive).decode()}).encode()
        req = urllib.request.Request(self.url + "/run", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout + 120) as resp:
                out = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            why = "wrong windows_pc_token" if exc.code == 401 else f"HTTP {exc.code}: {detail}"
            return CheckResult(False, -1, "", time.monotonic() - started, infra=f"the Windows PC refused the run ({why})")
        except (OSError, ValueError) as exc:
            return CheckResult(False, -1, "", time.monotonic() - started,
                               infra=f"can't reach the Windows PC at {self.url} ({exc}). Is `lich pc` running there?")
        if out.get("error"):
            return CheckResult(False, -1, "", time.monotonic() - started, infra=f"on the Windows PC: {out['error']}")
        output = out.get("output", "")
        if out.get("timed_out"):
            output += f"\n[timed out after {timeout}s on Windows; the command and everything it started were killed]"
        return CheckResult(out.get("exit_code") == 0 and not out.get("timed_out"), int(out.get("exit_code", -1)),
                           output, time.monotonic() - started)


# --- the PC's side: running a command as the test user ---------------------------------------

def config_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".config")
    return Path(base) / "lich" / "pc.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _unpack(archive: bytes, dest: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if dest.resolve() not in target.parents and target != dest.resolve():
                raise ValueError(f"unsafe path in the archive: {info.filename}")
        zf.extractall(dest)


def _windows_batch(command: str) -> str:
    return "@echo off\r\n" + command.replace("\r\n", "\n").replace("\n", "\r\n") + "\r\nexit /b %errorlevel%\r\n"


class LocalExecutor:
    """Runs as the user running `lich pc` (no test user). Also what tests use off Windows."""

    def run(self, workdir: Path, command: str, timeout: int) -> tuple[int, str, bool]:
        if os.name == "nt":
            bat = workdir.parent / (workdir.name + ".cmd")
            bat.write_text(_windows_batch(command), encoding="utf-8")
            argv = [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(bat)]
        else:
            argv = ["bash", "-c", command]
        proc = subprocess.Popen(argv, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL,
                                **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                   else {"start_new_session": True}))
        try:
            out, _ = proc.communicate(timeout=timeout)
            return proc.returncode, out.decode("utf-8", errors="replace"), False
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            else:
                import signal
                os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
            return 124, out.decode("utf-8", errors="replace"), True


class TestUserExecutor:
    """Runs as the restricted local test user (Windows only), via
    CreateProcessWithLogonW, inside a job object so everything it starts is
    killed afterwards."""

    def __init__(self, user: str, password: str):
        self.user = user
        self.password = password

    def run(self, workdir: Path, command: str, timeout: int) -> tuple[int, str, bool]:
        import ctypes
        from ctypes import wintypes

        k32, adv = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("advapi32", use_last_error=True)

        class STARTUPINFO(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                        ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        bat = workdir / ".lich-run.cmd"
        out = workdir / ".lich-output.txt"
        bat.write_text(_windows_batch(command), encoding="utf-8")
        comspec = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
        cmdline = ctypes.create_unicode_buffer(f'"{comspec}" /d /s /c ""{bat}" > "{out}" 2>&1 < NUL"')
        si = STARTUPINFO(); si.cb = ctypes.sizeof(STARTUPINFO)
        si.dwFlags = 0x1  # STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE: no console window popping up on your screen
        pi = PROCESS_INFORMATION()
        LOGON_WITH_PROFILE, CREATE_SUSPENDED, CREATE_NEW_CONSOLE = 0x1, 0x4, 0x10
        ok = adv.CreateProcessWithLogonW(self.user, ".", self.password, LOGON_WITH_PROFILE, None, cmdline,
                                         CREATE_SUSPENDED | CREATE_NEW_CONSOLE, None, str(workdir),
                                         ctypes.byref(si), ctypes.byref(pi))
        if not ok:
            raise OSError(f"could not start the command as {self.user}: {ctypes.FormatError(ctypes.get_last_error())}"
                          " (run `lich pc --setup` as administrator again)")
        job = k32.CreateJobObjectW(None, None)
        in_job = bool(job) and bool(k32.AssignProcessToJobObject(job, pi.hProcess))
        k32.ResumeThread(pi.hThread)
        timed_out = k32.WaitForSingleObject(pi.hProcess, int(timeout * 1000)) == 0x102  # WAIT_TIMEOUT
        if timed_out:
            if in_job:
                k32.TerminateJobObject(job, 124)
            else:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pi.dwProcessId)], capture_output=True)
            k32.WaitForSingleObject(pi.hProcess, 10_000)
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        if in_job:
            k32.TerminateJobObject(job, 1)  # whatever it left running (servers, children)
        for h in (pi.hThread, pi.hProcess, job):
            if h:
                k32.CloseHandle(h)
        text = out.read_bytes().decode("utf-8", errors="replace") if out.exists() else ""
        return (124 if timed_out else code.value), text, timed_out


def _private_dir(path: Path, test_user: str | None) -> None:
    """A folder only this user (and the test user) can open."""
    path.mkdir(parents=True)
    if os.name == "nt":
        me = os.environ.get("USERNAME", "")
        grants = ["/grant:r", f"{me}:(OI)(CI)F", "/grant:r", "SYSTEM:(OI)(CI)F"]
        if test_user:
            grants += ["/grant:r", f"{test_user}:(OI)(CI)M"]
        subprocess.run(["icacls", str(path), "/inheritance:r", *grants], capture_output=True, check=True)


class Runner:
    """One run at a time, each in a fresh folder that's deleted afterwards."""

    def __init__(self, executor, runs_dir: Path, test_user: str | None):
        self.executor = executor
        self.runs_dir = Path(runs_dir)
        self.test_user = test_user
        self.lock = threading.Lock()

    def run(self, archive: bytes, command: str, timeout: int) -> dict:
        with self.lock:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            work = self.runs_dir / f"run-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
            started = time.monotonic()
            try:
                _private_dir(work, self.test_user)
                _unpack(archive, work)
                code, output, timed_out = self.executor.run(work, command, timeout)
            except Exception as exc:
                return {"error": f"{type(exc).__name__}: {exc}"}
            finally:
                shutil.rmtree(work, ignore_errors=True)
                Path(str(work) + ".cmd").unlink(missing_ok=True)
            if len(output) > OUTPUT_CHARS:
                output = output[: OUTPUT_CHARS // 2] + "\n[... output cut ...]\n" + output[-OUTPUT_CHARS // 2:]
            return {"exit_code": code, "output": output, "timed_out": timed_out,
                    "seconds": round(time.monotonic() - started, 1)}


def runner_from_config(cfg: dict) -> Runner:
    if os.name == "nt" and cfg.get("user") and cfg.get("password"):
        return Runner(TestUserExecutor(cfg["user"], cfg["password"]), Path(cfg.get("runs_dir", RUNS_DIR)), cfg["user"])
    runs = Path(cfg.get("runs_dir") or (RUNS_DIR if os.name == "nt" else Path.home() / ".cache" / "lich-runs"))
    return Runner(LocalExecutor(), runs, None)


# --- `lich pc` -------------------------------------------------------------------------------

def serve(host: str, port: int, ollama_url: str, cfg: dict | None = None, runner: Runner | None = None,
          ready: threading.Event | None = None, holder: dict | None = None) -> None:
    """Serve /usage (open) and /run (token) until stopped."""
    from http import HTTPStatus
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from .awake import Keeper
    from .usage import Meter

    cfg = cfg if cfg is not None else load_config()
    token = cfg.get("token", "")
    runner = runner or runner_from_config(cfg)
    meter = Meter(ollama_url)
    latest: dict = {"sample": meter.sample()}
    keeper = Keeper()  # no sleep (screen may turn off) while Ollama or Lich needs this PC

    def sample_forever():  # readings take a couple of seconds; serve the latest at once
        while True:
            try:
                latest["sample"] = meter.sample()
            except Exception as exc:
                latest["sample"] = {"error": f"{type(exc).__name__}: {exc}"}
            keeper.tick(latest["sample"])
            latest["sample"]["awake"] = keeper.why
            time.sleep(2)

    threading.Thread(target=sample_forever, name="usage-sampler", daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") != "/usage":
                return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            keeper.touch()
            return self._json(HTTPStatus.OK, latest["sample"])

        def do_POST(self):
            if self.path.rstrip("/") != "/run":
                return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if not token or not secrets.compare_digest(given, token):
                return self._json(HTTPStatus.UNAUTHORIZED, {"error": "bad token (see `lich pc --setup`)"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_ARCHIVE * 2:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too big"})
            try:
                data = json.loads(self.rfile.read(length))
                archive = base64.b64decode(data["archive"])
                command, timeout = str(data["command"]), int(data.get("timeout") or 900)
            except (ValueError, KeyError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": f"bad request: {exc}"})
            keeper.touch()
            print(f"[lich pc] {time.strftime('%H:%M:%S')} run: {command[:200]}", file=sys.stderr, flush=True)
            result = runner.run(archive, command, timeout)
            print(f"[lich pc] {time.strftime('%H:%M:%S')} -> {result.get('error') or ('exit ' + str(result['exit_code']))}",
                  file=sys.stderr, flush=True)
            return self._json(HTTPStatus.OK, result)

    server = ThreadingHTTPServer((host, port), Handler)
    if holder is not None:
        holder["server"] = server
    if ready is not None:
        ready.set()
    who = f"as {runner.test_user}" if runner.test_user else "as YOU (no test user: run `lich pc --setup` as administrator)"
    runs = "runs on" if token else "runs OFF (no token: run `lich pc --setup` as administrator)"
    print(f"Lich PC: http://{host}:{port}  usage for pausing; Windows {runs}, {who}, in {runner.runs_dir}.",
          file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def check(settings, ollama_url: str, say=print, rounds: int | None = None) -> int:
    """`lich pc --check`: what Lich's pause sees on this PC, every few
    seconds, and whether it would pause. Start a game and watch it change."""
    from .usage import Meter, busy_reasons, describe

    meter, model_mb, n = Meter(ollama_url), 0.0, 0
    say(f"Watching this PC (Ollama at {ollama_url}, model {settings.model}). Ctrl+C to stop.")
    try:
        while rounds is None or n < rounds:
            s = meter.sample()
            model_mb = (s.get("models") or {}).get(settings.model) or model_mb
            reasons = busy_reasons(s, settings, model_mb)
            say(f"{time.strftime('%H:%M:%S')}  {'BUSY: ' + '; '.join(reasons) if reasons else 'free'}\n          {describe(s, model_mb)}")
            n += 1
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    return 0


def setup(port: int, say=print) -> int:
    """One time, as administrator: the test user, the runs folder, a firewall
    rule for the LAN, and the token Lich needs."""
    if os.name != "nt":
        say("`lich pc --setup` is for the Windows PC.")
        return 2
    import ctypes

    if not ctypes.windll.shell32.IsUserAnAdmin():
        say("Run this in PowerShell opened as administrator (right-click > Run as administrator).")
        return 1
    cfg = load_config()
    password = secrets.token_urlsafe(24) + "aA1!"
    exists = subprocess.run(["net", "user", TEST_USER], capture_output=True).returncode == 0
    args = ["net", "user", TEST_USER, password] + ([] if exists else ["/add", "/y"])
    res = subprocess.run(args, capture_output=True, text=True)
    if res.returncode != 0:
        say(f"Could not create the user {TEST_USER}: {(res.stderr or res.stdout).strip()}")
        return 1
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    f"Set-LocalUser -Name {TEST_USER} -PasswordNeverExpires $true"], capture_output=True)
    # Not on the sign-in screen.
    subprocess.run(["reg", "add", r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList",
                    "/v", TEST_USER, "/t", "REG_DWORD", "/d", "0", "/f"], capture_output=True)
    Path(RUNS_DIR).mkdir(exist_ok=True)
    me = os.environ.get("USERNAME", "")
    # You and the system manage it; the test user may only pass through to its own run folder.
    subprocess.run(["icacls", RUNS_DIR, "/inheritance:r", "/grant:r", f"{me}:(OI)(CI)F", "/grant:r", "SYSTEM:(OI)(CI)F",
                    "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "/grant:r", f"{TEST_USER}:(RX)"], capture_output=True)
    subprocess.run(["netsh", "advfirewall", "firewall", "delete", "rule", "name=Lich PC"], capture_output=True)
    subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule", "name=Lich PC", "dir=in", "action=allow",
                    "protocol=TCP", f"localport={port}", "remoteip=localsubnet"], capture_output=True)
    cfg.update(user=TEST_USER, password=password, runs_dir=RUNS_DIR, token=cfg.get("token") or secrets.token_urlsafe(24))
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    say(f"Done: test user {TEST_USER} (standard user, hidden from sign-in), runs in {RUNS_DIR}, port {port} open to your LAN.\n"
        f"Settings saved in {path}.\n\n"
        "In Lich's settings page (on the machine running Lich), set:\n"
        f"  Windows PC address:  http://<this PC's address>:{port}\n"
        f"  Windows PC token:    {cfg['token']}\n\n"
        "Then start it (a normal PowerShell is fine; keep it open):  lich pc")
    return 0
