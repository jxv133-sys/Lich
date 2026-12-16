"""Settings, loaded from lich.toml (every key optional)."""

from __future__ import annotations

import sys

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .watchdog import Limits


# Settings that no longer exist. Old config files may still have them.
REMOVED = {"engine", "server_image", "pause_probe_url"}


@dataclass
class Settings:
    # Ollama
    ollama_url: str = "http://192.168.50.95:11434"
    model: str = "qwen-abl:latest"
    # Keep input well under the model's num_ctx (48K for qwen-abl) so there is
    # always room to answer. The agent drops its oldest steps to stay under this.
    max_input_tokens: int = 34000
    max_output_tokens: int = 8000
    # Context window sent with every call (0 = the model's own num_ctx). Same on all
    # calls, or Ollama reloads the model each time it changes.
    num_ctx: int = 0
    temperature: float = 0.7
    llm_timeout: int = 900
    # The consultant: a bigger model (may spill into RAM) for planning, help requests,
    # milestones that take too long, and the final review. "" = use `model` for those too.
    consult_model: str = ""
    consult_url: str = ""          # "" = ollama_url
    consult_timeout: int = 2400
    consult_after_minutes: int = 30   # consult when a milestone has been worked on this long; 0 = only on help requests
    consult_max: int = 2              # per milestone
    # Which jobs go to the consultant (when consult_model is set).
    consult_plan: bool = True
    consult_review: bool = True
    consult_rescue: bool = True
    consult_stuck: bool = True
    consult_goal: bool = False
    consult_draft: bool = False
    consult_ideas: bool = False
    consult_takeover: bool = True
    consult_takeover_after: int = 2   # restarts on one milestone before the consultant works on it (0 = never)
    # Stream the model's output token by token, so the web UI can show it live.
    stream: bool = True
    # Rust/Python: a check that ran 0 tests, or passed because the agent skipped
    # or deleted tests, doesn't count; the final review runs the whole suite.
    test_guard: bool = True
    # Ideas chat: may it fetch public web pages? And Ollama's `think` option for
    # it (None = the model's default; false = faster answers from thinking models).
    chat_web: bool = True
    agent_web: bool = True       # the coding agent may read public web pages (fetch_url)
    chat_think: bool | None = None
    # Cut off a reply that keeps repeating itself mid-generation (needs stream).
    loop_guard: bool = True
    # Sampling knobs that make reasoning models loop less. None/0 = Ollama's default.
    # Qwen's advice for thinking mode: top_p 0.95, top_k 20, presence_penalty up to 1.5.
    top_p: float | None = None
    top_k: int | None = None
    presence_penalty: float = 0.0
    # Where the agent's commands run: "docker" (a plain container from
    # sandbox_image), "wsl" (a WSL distro on Windows) or "local" (no
    # isolation; development only).
    backend: str = "wsl" if sys.platform == "win32" else "docker"
    sandbox_image: str = "lich-sandbox:latest"
    # Limits for the docker sandbox, so a runaway build or a fork bomb can't take
    # the whole machine down. "" / 0 = no limit.
    sandbox_memory: str = "8g"   # docker --memory (swap capped to the same)
    sandbox_pids: int = 4096     # docker --pids-limit
    sandbox_cpus: float = 0      # docker --cpus
    wsl_distro: str = "lich-sandbox"
    wsl_user: str = "agent"
    wsl_projects_mount: str = "/lich/projects"  # where the sandbox's /etc/fstab mounts the projects folder
    wsl_base: str = ""         # exported clean distro (.tar); set it to start every run from a fresh copy
    wsl_install_dir: str = ""  # where that copy is unpacked (default: next to the .tar)
    iterations_per_turn: int = 40
    setup_timeout: int = 1800
    check_timeout: int = 900
    # After the last milestone: re-run every check, then test each requirement
    # of the goal end to end; failures become new milestones. Rounds of that.
    final_review: bool = True
    review_rounds: int = 2
    # The agent keeps AGENTS.md (project notes) up to date and sees it at the
    # start of every milestone, so fresh conversations don't forget decisions.
    notes: bool = True
    # Share of max_input_tokens a milestone starts with: code map, previous
    # milestone's handoff and the files it most likely needs (brief.py). 0 = off.
    brief_share: float = 0.25
    # When the agent needs help and nobody answers within this many seconds,
    # the supervisor diagnoses the problem itself (one model call) and retries
    # with that as guidance; after `auto_resolve_attempts` such tries it skips
    # the milestone so an unattended run keeps going. 0 = always wait for you.
    auto_resolve_after: int = 180
    auto_resolve_attempts: int = 2
    # Step aside while you use the computer Ollama runs on (see usage.py):
    # pause between steps, unload the model, carry on once it's free again.
    pause_on_user: bool = True
    pause_vram_mb: int = 2500      # VRAM other programs use before the model has to make room
    pause_gpu_percent: int = 40    # a game/3D app keeps the GPU's 3D engine this busy (Windows)
    pause_ram_free_mb: int = 1500  # while you're active: pause below this much free RAM
    pause_cpu_percent: int = 0     # while you're active: pause above this CPU % (0 = off)
    pause_idle_seconds: int = 120  # input within this long = you're at the computer
    pause_after: int = 10          # busy this long before pausing
    resume_after: int = 120        # free this long before carrying on
    pause_unload: bool = True      # unload the model while paused, so its VRAM is yours
    # Your Windows PC running `lich pc` (see winpc.py): real Windows runs for
    # checks with a `windows:` part, and how busy the PC is, for pausing.
    windows_pc: str = ""           # e.g. http://192.168.50.95:8766
    windows_pc_token: str = ""     # printed by `lich pc --setup`
    limits: Limits = field(default_factory=Limits)

    @property
    def openai_base_url(self) -> str:
        return self.ollama_url.rstrip("/") + "/v1"

    @classmethod
    def load(cls, path: Path | None, overrides: Path | None = None) -> Settings:
        """lich.toml, then the settings changed in the web UI (a second
        TOML file of the same shape, kept where it's writable)."""
        settings = cls()
        for source in (path, overrides):
            if source is not None and Path(source).exists():
                settings.apply(tomllib.loads(Path(source).read_text(encoding="utf-8")), source)
        return settings

    def apply(self, data: dict, source="settings") -> None:
        flat = {**data.get("ollama", {}), **data.get("agent", {})}
        known = {f.name for f in fields(type(self))} - {"limits"}
        for key, value in flat.items():
            if key in REMOVED:  # from the OpenHands days; harmless, so ignored
                continue
            if key not in known:
                raise ValueError(f"unknown setting {key!r} in {source}")
            # TOML has no null: "" means "not set" for optional settings (top_p...)
            setattr(self, key, None if value == "" else value)
        limit_names = {f.name for f in fields(Limits)}
        for key, value in data.get("limits", {}).items():
            if key not in limit_names:
                raise ValueError(f"unknown limit {key!r} in {source}")
            setattr(self.limits, key, value)
        from .ollama_opts import configure

        configure(self)
        if self.backend not in ("docker", "wsl", "local"):
            raise ValueError(f"backend must be \"docker\", \"wsl\" or \"local\", not {self.backend!r} (in {source})")
