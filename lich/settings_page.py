"""The web UI's Settings page: what each setting means, its current value and
where that value comes from, validation, and saving.

lich.toml is often mounted read-only (Docker), so settings changed in
the UI are saved to a separate overrides file of the same shape, applied on
top of lich.toml (see Settings.load). Only values that differ from
lich.toml (or the defaults) are written; "reset" deletes the file.
"""

from __future__ import annotations

import json
import os
from dataclasses import fields
from pathlib import Path

from .config import Settings
from .watchdog import Limits

OVERRIDES_FILE = ".lich-settings.toml"
OLD_OVERRIDES_FILE = ".supervisor-settings.toml"  # before the rename to Lich


def migrate_overrides(path: Path) -> None:
    """Keep settings changed in the UI before the rename to Lich."""
    path = Path(path)
    old = path.with_name(OLD_OVERRIDES_FILE)
    if path.name == OVERRIDES_FILE and not path.exists() and old.exists():
        try:
            old.rename(path)
        except OSError:
            pass

# key, group, label, help, type, extra (min/max/step/choices)
SCHEMA: list[dict] = [
    # --- Model & Ollama
    dict(key="ollama_url", group="Model & Ollama", label="Ollama address", type="str",
         help="Where Ollama runs, e.g. http://192.168.50.95:11434."),
    dict(key="model", group="Model & Ollama", label="Model", type="str",
         help="The Ollama model the agent, planner, review and Ideas chat use."),
    dict(key="max_input_tokens", group="Model & Ollama", label="Max prompt size (tokens)", type="int", min=2000, max=1_000_000,
         help="The agent drops its oldest steps to stay under this. Keep it well below the model's context window (Stats → Model shows it) or Ollama silently cuts prompts."),
    dict(key="num_ctx", group="Model & Ollama", label="Context window (num_ctx)", type="int", min=0, max=1_000_000,
         help="Sent with every call so Ollama can't silently use a smaller window. 0 = the model's own setting "
              "(Stats → Model shows it). Must exceed max prompt + max reply. Changing it reloads the model once."),
    dict(key="max_output_tokens", group="Model & Ollama", label="Max reply size (tokens)", type="int", min=256, max=200_000,
         help="Longest single reply. Reasoning counts toward it."),
    dict(key="temperature", group="Model & Ollama", label="Temperature", type="float", min=0, max=2, step=0.05,
         help="Higher is more creative, lower more predictable. 0.6-0.7 suits coding."),
    dict(key="top_p", group="Model & Ollama", label="top_p", type="optfloat", min=0, max=1, step=0.01,
         help="Empty uses the model's default. Qwen's advice for thinking mode: 0.95."),
    dict(key="top_k", group="Model & Ollama", label="top_k", type="optint", min=1, max=1000,
         help="Empty uses the model's default. Qwen's advice: 20."),
    dict(key="presence_penalty", group="Model & Ollama", label="Presence penalty", type="float", min=0, max=2, step=0.1,
         help="0 is off. Up to 1.5 makes reasoning models repeat themselves less (can hurt code a little)."),
    dict(key="llm_timeout", group="Model & Ollama", label="Model call timeout (s)", type="int", min=30, max=7200,
         help="How long one model call may take before it counts as failed."),
    dict(key="consult_model", group="Consultant", label="Consultant model", type="str",
         help="A bigger, smarter model for the calls that matter most; pick which below. It may spill into RAM and be slow; that's fine there. Empty = use the main model."),
    dict(key="consult_url", group="Consultant", label="Consultant Ollama URL", type="str",
         help="Empty = the main Ollama. Another machine with more memory works too."),
    dict(key="consult_timeout", group="Consultant", label="Consultant timeout (s)", type="int", min=60, max=14400,
         help="How long one consultant call may take (it's slow when it runs from RAM)."),
    dict(key="consult_after_minutes", group="Consultant", label="Consult after (min)", type="int", min=0, max=600,
         help="Ask the consultant when one milestone has been worked on this long without passing (and again after "
              "as long again). 0 = only on help requests."),
    dict(key="consult_max", group="Consultant", label="Consults per milestone", type="int", min=0, max=10,
         help="At most this many time-based consults per milestone."),
    dict(key="consult_plan", group="Consultant", label="Use for planning", type="bool",
         help="Turn a new project's goal into milestones."),
    dict(key="consult_review", group="Consultant", label="Use for the final review", type="bool",
         help="Write the end-to-end checks for the finished project."),
    dict(key="consult_rescue", group="Consultant", label="Use for help requests", type="bool",
         help="Diagnose a stuck milestone when nobody answers its help request."),
    dict(key="consult_stuck", group="Consultant", label="Use for slow milestones", type="bool",
         help="Take a fresh look at a milestone after 'Consult after (min)' without a pass."),
    dict(key="consult_goal", group="Consultant", label="Use for goal assist", type="bool",
         help="'Shape with assist' on a new project. Slower to answer."),
    dict(key="consult_draft", group="Consultant", label="Use for drafting milestones", type="bool",
         help="Draft one new milestone from your description."),
    dict(key="consult_takeover", group="Consultant", label="Take over stuck milestones", type="bool",
         help="After 'Take over after' restarts, the consultant itself works on the milestone until it passes."),
    dict(key="consult_takeover_after", group="Consultant", label="Take over after (restarts)", type="int", min=0, max=20,
         help="Restarts on one milestone before the consultant takes it over. 0 = never."),
    dict(key="consult_ideas", group="Consultant", label="Use for the ideas chat", type="bool",
         help="Every reply in the ideas chat. Much slower if it runs from RAM."),
    dict(key="stream", group="Model & Ollama", label="Stream replies", type="bool",
         help="Show the agent's reply as it's written. Turn off if your Ollama mishandles streaming with tool calls."),
    # --- Sandbox
    dict(key="backend", group="Sandbox", label="Where commands run", type="choice", choices=["docker", "wsl", "local"],
         help="docker: a container from the sandbox image. wsl: a WSL distro on Windows. local: this machine, "
              "no isolation (development only)."),
    dict(key="sandbox_image", group="Sandbox", label="Sandbox image (docker)", type="str",
         help="Docker image the agent's commands run in; build it from Dockerfile.sandbox."),
    dict(key="agent_web", group="Sandbox", label="Agent may read web pages", type="bool",
         help="Gives the coding agent a fetch_url tool for public pages (docs, error explanations). "
              "Never addresses on your network."),
    dict(key="sandbox_memory", group="Sandbox", label="Sandbox memory limit (docker)", type="str",
         help="Most memory the sandbox may use, e.g. 8g. Keeps a runaway build from freezing the machine. Empty = no limit."),
    dict(key="sandbox_pids", group="Sandbox", label="Sandbox process limit (docker)", type="int",
         help="Most processes at once; stops a fork bomb. 0 = no limit."),
    dict(key="sandbox_cpus", group="Sandbox", label="Sandbox CPU limit (docker)", type="float",
         help="CPU cores the sandbox may use, e.g. 4 or 2.5. 0 = all of them."),
    dict(key="wsl_distro", group="Sandbox", label="WSL distro", type="str",
         help="Name of the WSL sandbox distro (create it with `lich setup-wsl`)."),
    dict(key="wsl_user", group="Sandbox", label="WSL user", type="str",
         help="The unprivileged user commands run as inside the distro."),
    dict(key="wsl_projects_mount", group="Sandbox", label="Projects folder inside WSL", type="str",
         help="Where the distro's /etc/fstab mounts the projects folder."),
    dict(key="wsl_base", group="Sandbox", label="Clean distro copy (.tar)", type="optstr",
         help="An exported clean copy of the distro. If set, every run starts from a fresh copy of it. "
              "Empty = keep using the same distro."),
    dict(key="wsl_install_dir", group="Sandbox", label="Where the fresh copy goes", type="optstr",
         help="Folder for the fresh copy. Empty = next to the .tar."),
    # --- Runs
    dict(key="iterations_per_turn", group="Runs", label="Actions per turn", type="int", min=1, max=500,
         help="Tool calls the agent may make before the supervisor checks in."),
    dict(key="setup_timeout", group="Runs", label="Setup timeout (s)", type="int", min=10, max=36000,
         help="Per setup command (installing toolchains etc.)."),
    dict(key="check_timeout", group="Runs", label="Check timeout (s)", type="int", min=10, max=36000,
         help="Per check command."),
    dict(key="loop_guard", group="Runs", label="Cut off thinking loops", type="bool",
         help="Stop a reply that keeps repeating itself and restart the milestone fresh (needs streaming)."),
    dict(key="notes", group="Runs", label="Project notes (AGENTS.md)", type="bool",
         help="The agent keeps AGENTS.md up to date and sees it at the start of every milestone, so fresh conversations don't forget decisions."),
    # --- Checks & review
    dict(key="test_guard", group="Checks & review", label="Test guard (Rust/Python)", type="bool",
         help="A check that ran 0 tests, or passed because tests were skipped or deleted, counts as failed."),
    dict(key="final_review", group="Checks & review", label="Final review", type="bool",
         help="After the last milestone: re-run every check, run the whole test suite, and test each requirement of the goal."),
    dict(key="review_rounds", group="Checks & review", label="Review rounds", type="int", min=0, max=10,
         help="How often failing requirements may become new milestones. 0 = report only."),
    # --- Ideas chat
    dict(key="chat_web", group="Ideas chat", label="Read web pages", type="bool",
         help="Let the Ideas chat fetch public web pages (never addresses on your network)."),
    dict(key="chat_think", group="Ideas chat", label="Thinking", type="optbool",
         help="Model default, or force thinking on/off. Off makes thinking models answer faster."),
    dict(key="auto_resolve_after", group="Runs", label="Auto-resolve after (seconds)", type="int", min=0, max=86_400,
         help="When the agent needs help and nobody answers this long, the supervisor diagnoses the problem itself "
              "and retries with that. 0 = always wait for you."),
    dict(key="brief_share", group="Runs", label="Milestone brief (share of prompt)", type="float", min=0, max=0.6, step=0.05,
         help="Each milestone starts with a code map, what the previous milestone changed and the files it most likely "
              "needs, using up to this share of the max prompt size, so the agent doesn't spend its first steps exploring. 0 = off."),
    dict(key="auto_resolve_attempts", group="Runs", label="Auto-resolve attempts", type="int", min=0, max=20,
         help="Automatic diagnoses per milestone; after that it's skipped so an unattended run keeps going."),
    # --- Pause while you use the computer
    dict(key="pause_on_user", group="Sharing the PC", label="Pause while I use the computer", type="bool",
         help="When you need the PC Ollama runs on, the agent pauses between steps, the model is unloaded, and "
              "the run carries on once the PC has been free for a while."),
    dict(key="windows_pc", group="Windows PC", label="Windows PC address", type="optstr",
         help="Where `lich pc` runs on your Windows PC, e.g. http://192.168.50.95:8766. Used for real Windows "
              "runs (checks with a `windows:` part) and, if Lich runs on another machine, to pause while you use the PC."),
    dict(key="windows_pc_token", group="Windows PC", label="Windows PC token", type="optstr",
         help="The token `lich pc --setup` printed on the PC. Needed for Windows runs."),
    dict(key="pause_vram_mb", group="Sharing the PC", label="Other programs' VRAM (MB)", type="int", min=0, max=200_000,
         help="Pause when other programs use this much VRAM and the model no longer fits next to them. 0 = ignore VRAM. "
              "NVIDIA only."),
    dict(key="pause_gpu_percent", group="Sharing the PC", label="GPU 3D busy above (%)", type="int", min=0, max=100,
         help="Pause while games or 3D apps keep the GPU's 3D engine this busy (Ollama doesn't count). Works even "
              "when VRAM numbers can't tell. 0 = off. Windows only."),
    dict(key="pause_ram_free_mb", group="Sharing the PC", label="Free RAM below (MB)", type="int", min=0, max=1_000_000,
         help="While you're at the computer: pause when less than this would be free without Ollama. 0 = ignore RAM."),
    dict(key="pause_cpu_percent", group="Sharing the PC", label="CPU above (%)", type="int", min=0, max=100,
         help="While you're at the computer: pause above this CPU load. 0 = off (the agent's own builds count too)."),
    dict(key="pause_idle_seconds", group="Sharing the PC", label="At the computer if input within (s)", type="int", min=5, max=36000,
         help="Keyboard or mouse input this recently means you're using it (Windows only; elsewhere you always count as active)."),
    dict(key="pause_after", group="Sharing the PC", label="Busy for (s) before pausing", type="int", min=0, max=3600,
         help="So a short spike doesn't pause the run."),
    dict(key="resume_after", group="Sharing the PC", label="Free for (s) before resuming", type="int", min=0, max=36000,
         help="How long the PC must be free before the run carries on."),
    dict(key="pause_unload", group="Sharing the PC", label="Unload the model while paused", type="bool",
         help="Frees the model's VRAM for you. It reloads when the run carries on."),
    # --- Limits
    dict(key="limits.max_turns_per_conversation", group="Limits", label="Turns per conversation", type="int", min=1, max=100,
         help="After this many turns the milestone restarts in a fresh conversation (long ones confuse small models)."),
    dict(key="limits.max_restarts_per_milestone", group="Limits", label="Restarts before asking you", type="int", min=0, max=50,
         help="Fresh starts the agent gets before the supervisor asks for your help."),
    dict(key="limits.max_consecutive_errors", group="Limits", label="Errors in a row", type="int", min=1, max=50,
         help="Model/sandbox errors in a row before the milestone restarts."),
    dict(key="limits.max_questions_per_milestone", group="Limits", label="Questions per milestone", type="int", min=0, max=50,
         help="How often the agent may ask questions (answered 'decide yourself') before it's escalated to you."),
    dict(key="limits.stagnant_turns", group="Limits", label="Same failure, turns", type="int", min=1, max=50,
         help="The identical check failure this many turns in a row restarts the milestone."),
    dict(key="limits.repeat_actions", group="Limits", label="Repeated actions before warning", type="int", min=1, max=100,
         help="Actions in one turn that repeat earlier ones with the same result. First time: the agent is told to "
              "take stock; again: you're asked for help."),
    dict(key="limits.stall_turns", group="Limits", label="Turns without progress", type="int", min=1, max=100,
         help="Turns in a row with no file changed and the same check result (across restarts) before you're asked."),
    dict(key="limits.stall_tokens", group="Limits", label="Tokens without progress", type="int", min=0, max=100_000_000,
         help="Model tokens spent without progress before you're asked. 0 = no limit."),
    dict(key="limits.check_output_chars", group="Limits", label="Check output shown to agent", type="int", min=200, max=50_000,
         help="Characters of failing check output sent back to the agent."),
]
_BY_KEY = {f["key"]: f for f in SCHEMA}


def _get(settings: Settings, key: str):
    if key.startswith("limits."):
        return getattr(settings.limits, key.split(".", 1)[1])
    return getattr(settings, key)


def coerce(field: dict, raw):
    """The value as its proper type, or ValueError with a message for the user."""
    t, label = field["type"], field["label"]
    if t in ("optfloat", "optint", "optbool", "optstr") and (raw is None or str(raw).strip() == ""):
        return None
    if t == "optstr":
        return str(raw).strip()
    if t == "choice":
        value = str(raw).strip()
        if value not in field["choices"]:
            raise ValueError(f"{label} must be one of: {', '.join(field['choices'])}")
        return value
    if t in ("bool", "optbool"):
        if isinstance(raw, bool):
            return raw
        if str(raw).lower() in ("true", "1", "on", "yes"):
            return True
        if str(raw).lower() in ("false", "0", "off", "no"):
            return False
        raise ValueError(f"{label}: choose on or off")
    if t == "str":
        value = str(raw).strip()
        if not value:
            raise ValueError(f"{label} can't be empty")
        if field["key"] == "ollama_url" and not value.startswith(("http://", "https://")):
            raise ValueError(f"{label} must start with http:// or https://")
        return value
    try:
        value = int(raw) if t in ("int", "optint") else float(raw)
        if t in ("int", "optint") and float(raw) != int(raw):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a {'whole ' if t in ('int', 'optint') else ''}number") from None
    lo, hi = field.get("min"), field.get("max")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{label} must be between {lo:,} and {hi:,}")
    return value


def view(config_path: Path | None, overrides_path: Path) -> dict:
    """Every setting with its value, default, and where the value comes from."""
    defaults, base = Settings(), Settings.load(config_path)
    effective = Settings.load(config_path, overrides_path)
    changed = _read_overrides(overrides_path)
    out = []
    for f in SCHEMA:
        key = f["key"]
        source = "ui" if key in changed else ("file" if _get(base, key) != _get(defaults, key) else "default")
        out.append({**f, "value": _get(effective, key), "default": _get(defaults, key), "file_value": _get(base, key), "source": source})
    return {"fields": out, "overrides_path": str(overrides_path), "config_path": str(config_path) if config_path else None}


def _read_overrides(path: Path) -> dict:
    """Flat {key: value} of what the overrides file sets."""
    import tomllib

    if not Path(path).exists():
        return {}
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    flat = {**data.get("ollama", {}), **data.get("agent", {})}
    flat.update({f"limits.{k}": v for k, v in data.get("limits", {}).items()})
    return flat


def _toml_value(v) -> str:
    if v is None:
        return '""'  # "not set" (see Settings.apply)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v))  # a TOML basic string is a JSON string for these values


def save(config_path: Path | None, overrides_path: Path, values: dict) -> Settings:
    """Validate `values` ({key: raw}) and store those that differ from
    lich.toml/defaults. Returns the new effective Settings."""
    base = Settings.load(config_path)
    current = _read_overrides(overrides_path)
    errors = []
    for key, raw in values.items():
        field = _BY_KEY.get(key)
        if field is None:
            errors.append(f"unknown setting {key!r}")
            continue
        try:
            value = coerce(field, raw)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if value == _get(base, key):
            current.pop(key, None)  # same as lich.toml: no override needed
        else:
            current[key] = value
    if errors:
        raise ValueError("; ".join(errors))
    lines = ["# Settings changed in the web UI. They apply on top of lich.toml.",
             "# Delete this file (or use \"Reset all\" in the UI) to go back to lich.toml.", ""]
    plain = {k: v for k, v in current.items() if not k.startswith("limits.")}
    limits = {k.split(".", 1)[1]: v for k, v in current.items() if k.startswith("limits.")}
    if plain:
        lines.append("[agent]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in sorted(plain.items())]
        lines.append("")
    if limits:
        lines.append("[limits]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in sorted(limits.items())]
        lines.append("")
    overrides_path = Path(overrides_path)
    if not current:
        overrides_path.unlink(missing_ok=True)
    else:
        tmp = overrides_path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp, overrides_path)
    return Settings.load(config_path, overrides_path)  # also proves the file parses


def reset(config_path: Path | None, overrides_path: Path) -> Settings:
    Path(overrides_path).unlink(missing_ok=True)
    return Settings.load(config_path)


# Every Settings field (and limit) must be described above, so a new setting
# can't silently miss the page. Checked by the tests.
def undocumented() -> list[str]:
    keys = {f.name for f in fields(Settings)} - {"limits"}
    keys |= {f"limits.{f.name}" for f in fields(Limits)}
    return sorted(keys - set(_BY_KEY))
