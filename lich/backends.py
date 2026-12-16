"""Where the agent's commands run. Each back end runs one shell line
(Sandbox.wrap builds it) and returns stdout, stderr, exit code and whether
it timed out; Sandbox does everything else the same way for all of them.

    docker  a plain container from `sandbox_image` (see Dockerfile.sandbox),
            the project folder mounted at /workspace/project. Linux server.
    wsl     a WSL distro on Windows: no access to your drives except the
            projects folder (mounted by its /etc/fstab), Windows programs
            switched off, commands run as an unprivileged user. If `wsl_base`
            is set, the distro is rebuilt from that exported copy for every
            run, so each run starts clean. Created by `lich setup-wsl`.
    local   this machine, no isolation. For development and tests only.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

DOCKER_MOUNT = "/workspace/project"
BACKENDS = ("docker", "wsl", "local")


@dataclass
class Result:
    stdout: str
    stderr: str
    exit_code: int
    timeout_occurred: bool = False


def _decode(data: bytes) -> str:
    """wsl.exe writes its own messages in UTF-16; programs it runs, in UTF-8."""
    if not data:
        return ""
    if data.count(b"\x00") > len(data) // 4:
        return data.decode("utf-16-le", errors="replace").replace("\x00", "")
    return data.decode("utf-8", errors="replace")


def _run(argv: list[str], timeout: float | None) -> Result:
    """Run argv; on timeout kill the whole process group and say so."""
    kwargs = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
        return Result(_decode(out), _decode(err), proc.returncode)
    except subprocess.TimeoutExpired:
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        out, err = proc.communicate()
        return Result(_decode(out), _decode(err), 124, timeout_occurred=True)


class LocalBackend:
    """Runs on this machine. No isolation: development and tests only."""

    name = "local"

    def __init__(self, project_dir: Path):
        self.mount_point = str(Path(project_dir).resolve())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_command(self, command: str, cwd=None, timeout=None) -> Result:
        return _run(["bash", "-c", command], timeout)


class DockerBackend:
    """A container per run: started on enter, removed on exit."""

    name = "docker"

    def __init__(self, image: str, host_project: str, mount_point: str = DOCKER_MOUNT, docker: str = "docker",
                 memory: str = "", pids: int = 0, cpus: float = 0):
        self.image, self.host_project, self.mount_point, self.docker = image, host_project, mount_point, docker
        self.memory, self.pids, self.cpus = str(memory or "").strip(), int(pids or 0), float(cpus or 0)
        self.container = f"lich-sandbox-{secrets.token_hex(4)}"

    def limit_args(self) -> list[str]:
        args = ["--security-opt", "no-new-privileges"]
        if self.memory:
            args += ["--memory", self.memory, "--memory-swap", self.memory]
        if self.pids > 0:
            args += ["--pids-limit", str(self.pids)]
        if self.cpus > 0:
            args += ["--cpus", f"{self.cpus:g}"]
        return args

    def __enter__(self):
        res = _run([self.docker, "run", "-d", "--rm", "--name", self.container, "--init", *self.limit_args(),
                    "-e", "PIP_BREAK_SYSTEM_PACKAGES=1",  # a throwaway container: let `pip install` just work
                    "-v", f"{self.host_project}:{self.mount_point}", "-w", self.mount_point,
                    self.image, "sleep", "infinity"], 600)
        if res.exit_code != 0:
            raise RuntimeError(f"could not start the sandbox container from {self.image}: "
                               f"{(res.stderr or res.stdout).strip()[-800:]}")
        return self

    def __exit__(self, *exc):
        _run([self.docker, "rm", "-f", self.container], 60)
        return False

    def execute_command(self, command: str, cwd=None, timeout=None) -> Result:
        # `timeout` inside the container kills the command itself, not just our docker client.
        inner = ["timeout", "-k", "5", str(int(timeout))] if timeout else []
        started = time.monotonic()
        res = _run([self.docker, "exec", self.container, *inner, "bash", "-c", command],
                   (timeout + 30) if timeout else None)
        ran = time.monotonic() - started
        if timeout and not res.timeout_occurred and (res.exit_code == 124 or (res.exit_code == 137 and ran >= timeout)):
            res.timeout_occurred = True
        elif res.exit_code == 137 and self.memory:
            # Killed well before the timeout: almost always the memory limit.
            res.stderr = (res.stderr or "") + (f"\n[killed (exit 137) after {ran:.0f}s: most likely out of memory; the "
                                               f"sandbox has a {self.memory} limit (sandbox_memory). Use fewer parallel "
                                               "jobs (e.g. cargo build -j2, make -j2) or less memory.]")
        return res


class WSLBackend:
    """A WSL distro on Windows (see the module docstring)."""

    name = "wsl"

    def __init__(self, distro: str, user: str, mount_point: str, base: str = "", install_dir: str = "",
                 wsl: str = "wsl.exe"):
        self.distro, self.user, self.mount_point = distro, user, mount_point
        self.base, self.install_dir, self.wsl = base, install_dir, wsl

    def __enter__(self):
        if self.base:  # a clean copy for every run
            if not Path(self.base).is_file():
                raise RuntimeError(f"wsl_base {self.base} does not exist; export the sandbox distro first "
                                   "(create it with `lich setup-wsl`)")
            install = self.install_dir or str(Path(self.base).with_suffix("")) + "-live"
            _run([self.wsl, "--unregister", self.distro], 300)  # fails harmlessly if it isn't there
            res = _run([self.wsl, "--import", self.distro, install, self.base, "--version", "2"], 1800)
            if res.exit_code != 0:
                raise RuntimeError(f"could not create the WSL sandbox {self.distro} from {self.base}: "
                                   f"{(res.stderr or res.stdout).strip()[-800:]}")
        probe = self.execute_command("true", timeout=120)
        if probe.exit_code != 0:
            raise RuntimeError(f"the WSL sandbox {self.distro} doesn't start: {(probe.stderr or probe.stdout).strip()[-800:]}"
                               " (create or repair it with `lich setup-wsl` in PowerShell)")
        return self

    def __exit__(self, *exc):
        _run([self.wsl, "--terminate", self.distro], 120)
        return False

    def execute_command(self, command: str, cwd=None, timeout=None) -> Result:
        inner = ["timeout", "-k", "5", str(int(timeout))] if timeout else []
        res = _run([self.wsl, "-d", self.distro, "-u", self.user, "--exec", *inner, "bash", "-c", command],
                   (timeout + 30) if timeout else None)
        if timeout and res.exit_code in (124, 137) and not res.timeout_occurred:
            res.timeout_occurred = True
        return res


def wsl_mount_point(project_dir: Path, projects_mount: str) -> str:
    """Where a project appears inside the WSL sandbox: the projects folder is
    mounted at `projects_mount`, so the project is its subfolder of the same
    name. (The sandbox's token check proves the mapping before anything runs.)"""
    return str(PurePosixPath(projects_mount) / Path(project_dir).name)


def open_backend(settings, project_dir: Path, host_path=lambda p: p):
    """The configured back end (a context manager)."""
    kind = settings.backend
    if kind == "local":
        return LocalBackend(project_dir)
    if kind == "docker":
        if shutil.which("docker") is None:
            raise RuntimeError("backend = \"docker\" but the docker command isn't available here")
        return DockerBackend(settings.sandbox_image, host_path(str(project_dir)),
                             memory=getattr(settings, "sandbox_memory", ""), pids=getattr(settings, "sandbox_pids", 0),
                             cpus=getattr(settings, "sandbox_cpus", 0))
    if kind == "wsl":
        return WSLBackend(settings.wsl_distro, settings.wsl_user,
                          wsl_mount_point(project_dir, settings.wsl_projects_mount),
                          base=settings.wsl_base, install_dir=settings.wsl_install_dir)
    raise ValueError(f"unknown backend {kind!r}; use one of {', '.join(BACKENDS)}")
