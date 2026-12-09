"""`lich setup-wsl` against a fake wsl.exe that keeps its state in a folder."""

import os
import stat
import sys
import textwrap

from lich.wslsetup import setup_wsl

FAKE = textwrap.dedent('''\
    #!PYTHON
    import os, pathlib, sys
    state = pathlib.Path(os.environ["FAKE_WSL"])
    args = sys.argv[1:]
    log = state / "calls"
    log.write_text(log.read_text() + " ".join(args) + "\\n" if log.exists() else " ".join(args) + "\\n")
    installed = state / "installed"
    if args[:2] == ["--list", "--quiet"]:
        print(installed.read_text() if installed.exists() else "Ubuntu")
    elif args[0] == "--install":
        if os.environ.get("FAKE_REBOOT") != "1":
            installed.write_text("Ubuntu\\n" + args[args.index("--name") + 1])
    elif args[0] == "--status":
        print(os.environ.get("FAKE_STATUS", "Default Version: 2"))
    elif args[0] == "--terminate":
        pass
    elif args[0] == "-d":
        cmd = args[args.index("--") + 1:]
        if cmd[:2] == ["sh", "-c"] and cmd[2].startswith("cat >"):
            (state / "script").write_bytes(sys.stdin.buffer.read())
        elif cmd[0] == "bash":
            (state / "ran").write_text(" ".join(cmd[2:]))
        elif cmd[0] == "cat":
            projects = pathlib.Path((state / "ran").read_text().split(" ")[0])
            sys.stdout.write((projects / pathlib.Path(cmd[1]).name).read_text())
        elif cmd[:2] == ["id", "-un"]:
            print(args[args.index("-u") + 1])
        elif cmd[0] == "sh":
            pass  # /mnt is empty, no Windows programs
    ''').replace("PYTHON", sys.executable)


def fake_wsl(tmp_path, monkeypatch, reboot=False):
    state = tmp_path / "wsl-state"; state.mkdir()
    exe = tmp_path / "wsl.exe"; exe.write_text(FAKE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_WSL", str(state))
    monkeypatch.setenv("FAKE_REBOOT", "1" if reboot else "0")
    return str(exe), state


def test_creates_the_distro_and_runs_the_script_with_unix_line_endings(tmp_path, monkeypatch):
    wsl, state = fake_wsl(tmp_path, monkeypatch)
    out = []
    code = setup_wsl(tmp_path / "projects", "lich-sandbox", "agent", "/lich/projects", wsl=wsl, say=out.append)
    assert code == 0, out
    assert b"\r" not in (state / "script").read_bytes() and b"set -euo pipefail" in (state / "script").read_bytes()
    assert (state / "ran").read_text() == f"{(tmp_path / 'projects').resolve()} agent /lich/projects"
    assert "--install Debian --name lich-sandbox --no-launch" in (state / "calls").read_text()
    assert "Done." in out[-1] and not (tmp_path / "projects" / ".lich-wsl-check").exists()


def test_says_to_reboot_when_wsl_was_just_turned_on(tmp_path, monkeypatch):
    wsl, state = fake_wsl(tmp_path, monkeypatch, reboot=True)
    out = []
    assert setup_wsl(tmp_path / "projects", "lich-sandbox", "agent", "/lich/projects", wsl=wsl, say=out.append) == 1
    assert "reboot" in out[-1] and not (state / "ran").exists()


def test_virtualization_off_in_the_bios_is_named_not_another_reboot(tmp_path, monkeypatch):
    wsl, state = fake_wsl(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_STATUS", "WSL2 is unable to start since virtualization is not enabled on this machine.")
    out = []
    assert setup_wsl(tmp_path / "projects", "lich-sandbox", "agent", "/lich/projects", wsl=wsl, say=out.append) == 1
    assert "BIOS" in out[-1] and "SVM" in out[-1] and "--install" not in (state / "calls").read_text()
