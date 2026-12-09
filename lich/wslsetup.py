"""`lich setup-wsl`: create the WSL sandbox in one command, from PowerShell.

    1. the distro: installed if it isn't there yet (the first WSL install
       needs a reboot; run the command again afterwards)
    2. wsl_setup.sh, copied in with Unix line endings (Git on Windows often
       checks scripts out with CRLF, which bash can't run), run as root with
       this machine's projects folder
    3. the distro restarted so its new settings apply, then checked: the
       projects folder is there and nothing else of Windows is
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .backends import _decode

SCRIPT = Path(__file__).with_name("wsl_setup.sh")
INSIDE = "/root/lich-setup.sh"


def _wsl(wsl: str, *args: str, input: bytes | None = None, show: bool = False) -> tuple[int, str]:
    env = {**os.environ, "WSL_UTF8": "1"}  # wsl.exe's own messages in UTF-8, not UTF-16
    if show:  # long-running: let its output through as it happens
        return subprocess.run([wsl, *args], input=input, env=env).returncode, ""
    p = subprocess.run([wsl, *args], input=input, capture_output=True, env=env)
    return p.returncode, (_decode(p.stdout) + _decode(p.stderr)).strip()


def distros(wsl: str) -> list[str]:
    code, out = _wsl(wsl, "--list", "--quiet")
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


def _blocker(wsl: str) -> str:
    """Why WSL 2 can't run on this PC at all, from `wsl --status` ("" if it can).
    Rebooting doesn't fix these, so say what does."""
    _, status = _wsl(wsl, "--status")
    low = status.lower()
    if "virtualization is not enabled" in low or "firmware" in low and "virtualization" in low:
        return ("WSL can't start: virtualization is off in this PC's BIOS/UEFI. Rebooting won't fix that.\n"
                "  1. Restart into the firmware settings (admin PowerShell):  shutdown /r /fw /t 0\n"
                "  2. Turn on SVM Mode (AMD) or Intel Virtualization Technology / VT-x (Intel), usually under\n"
                "     Advanced / CPU Configuration (or OC / Tweaker); save and exit.\n"
                "  3. Run `lich setup-wsl` again.\n"
                "Check: (Get-CimInstance Win32_Processor).VirtualizationFirmwareEnabled should say True.")
    return ""


def setup_wsl(projects: Path, distro: str, user: str, mount: str, wsl: str = "wsl.exe", say=print) -> int:
    projects = Path(projects).resolve()
    projects.mkdir(parents=True, exist_ok=True)

    blocked = _blocker(wsl)
    if blocked:
        say(blocked)
        return 1
    if distro not in distros(wsl):
        say(f"== Installing the {distro} distro (Debian)")
        _wsl(wsl, "--install", "Debian", "--name", distro, "--no-launch", show=True)
        if distro not in distros(wsl):
            say(f"\nThe {distro} distro isn't there yet. If Windows asked for a reboot (the first WSL install does),"
                " reboot and run `lich setup-wsl` again.")
            return 1

    say(f"== Setting up {distro} for {projects} (a few minutes: packages and the Rust toolchain)")
    script = SCRIPT.read_bytes().replace(b"\r\n", b"\n")
    code, out = _wsl(wsl, "-d", distro, "-u", "root", "--", "sh", "-c", f"cat > {INSIDE}", input=script)
    if code != 0:
        say(f"Could not copy the setup script into {distro}: {out}")
        return 1
    code, _ = _wsl(wsl, "-d", distro, "-u", "root", "--", "bash", INSIDE, str(projects), user, mount, show=True)
    if code != 0:
        say(f"\nThe setup script failed (exit code {code}); its output is above. Fix that and run `lich setup-wsl` again:"
            " it's safe to repeat.")
        return 1

    _wsl(wsl, "--terminate", distro)  # new /etc/wsl.conf and fstab apply from the next start
    marker = projects / ".lich-wsl-check"
    marker.write_text("visible from the sandbox\n", encoding="utf-8")
    try:
        code, seen = _wsl(wsl, "-d", distro, "--", "cat", f"{mount}/.lich-wsl-check")
    finally:
        marker.unlink(missing_ok=True)
    _, whoami = _wsl(wsl, "-d", distro, "-u", user, "--", "id", "-un")
    _, drives = _wsl(wsl, "-d", distro, "--", "sh", "-c", "ls /mnt 2>/dev/null; command -v cmd.exe explorer.exe || true")
    problems = []
    if code != 0 or "visible" not in seen:
        problems.append(f"the projects folder isn't visible at {mount} ({seen or 'no output'})")
    if whoami.strip() != user:
        problems.append(f"the user {user} wasn't created ({whoami.strip() or 'no output'})")
    if drives.strip():
        problems.append(f"Windows is still reachable: {drives.strip()}")
    if problems:
        say("\nSet up, but the check found problems:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    say(f"\nDone. {distro} sees {projects} at {mount}, nothing else of Windows, and runs commands as {user}.\n"
        f"Start Lich from the folder that holds `projects`:  lich web --projects \"{projects}\"\n"
        f"Optional, a clean copy for every run:  wsl --export {distro} \"{projects.parent / (distro + '.tar')}\""
        "  then set wsl_base to that file on the settings page.")
    return 0
