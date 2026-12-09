# Lich

A coding agent for your local Ollama model that you can leave running
overnight. Lich splits the goal into milestones, lets the agent work on each
one, and decides "done" with **real commands** (`cargo test`, `pytest`, ...),
never with the model's word.

Built for Rust and Python projects and for small local models: the agent has
8 tools, a small context, and no dependencies beyond Python itself.

## Quick start

**Linux server with Docker** (Ollama anywhere on your network):

```bash
git clone https://github.com/jxv133-sys/Lich && cd Lich
docker compose up --build -d
```

Open `http://<server>:8765`. Set `ollama_url` and `model` in `lich.toml` (or on
the settings page). Code ends up in `./projects/<name>`.

**One Windows PC** (Lich next to Ollama, the agent in a locked-down WSL distro):

```powershell
git clone https://github.com/jxv133-sys/Lich; cd Lich
py -m pip install -e .
lich setup-wsl
lich web --projects projects
```

`lich setup-wsl` creates the `lich-sandbox` distro, installs Rust and Python
in it and locks it down: it sees only the `projects` folder, can't start
Windows programs and runs commands as an unprivileged user. If WSL wasn't on
yet, Windows asks for a reboot first; run `lich setup-wsl` again after it. It's
safe to re-run any time.

Open `http://localhost:8765` and, on the settings page, set `ollama_url` to
`http://localhost:11434` (if it isn't this PC's address already). For a clean
distro on every run, `lich setup-wsl` prints the one-line export command; then
set `wsl_base` to the file it makes.

## How a project goes

1. **Idea → goal.** Describe it roughly; the assistant asks a few questions
   and drafts the goal. (Or use the *Ideas* chat to brainstorm first.)
2. **Plan.** Your model drafts milestones, each with a **check command** that
   defines done. Review and edit them; the check is what matters.
3. **Run.** Each milestone gets a fresh conversation. Watch it live: the
   agent's reply as it's written, its commands, files changed, check results.
4. **Final review.** Every check runs again, plus the full test suite the way a
   fresh machine would, plus one end-to-end test per requirement in the goal.
   Failures become new milestones (up to `review_rounds` times).
5. **Test it yourself.** Found a bug? *Found a problem while testing?* turns
   your description and logs into a fix milestone with a regression test.

## What Lich does when the agent...

| The agent... | Lich... |
|---|---|
| says it's done | runs the check; if it fails, sends back the real error |
| asks "should I continue?" | says yes, decide yourself |
| makes a check pass by running no tests, or skipping/deleting them | doesn't accept it |
| loops inside one reply | cuts the reply off and restarts the milestone fresh |
| repeats the same failure, or the same commands with the same results | warns once, then restarts or asks you |
| makes no progress for 4 turns or 400K tokens | asks you |
| replies `STUCK: ...` | asks you right away |
| still can't do it after 3 restarts | asks you |
| gets no answer from you within 3 minutes | diagnoses the problem itself and retries; after 2 tries it skips the milestone and moves on |

Press **Wait for me** on the help card (or start typing) to stop the countdown.

## Sharing the PC

Lich steps aside when you need the computer Ollama runs on. When other
programs need the VRAM (a game, say) and the model no longer fits next to them,
or you're at the keyboard and RAM is short, the agent pauses between steps (a
half-written reply is redone later) and the model is unloaded so its VRAM is
yours. Once the PC has been free for 2 minutes the run carries on. Paused time
doesn't count as working time, and **Resume now** on the project page
overrides it.

Ollama's own memory is never counted, so Lich doesn't pause because of
itself. VRAM needs an NVIDIA GPU; keyboard/mouse idle time is read on Windows.

If Lich runs on another machine than Ollama (the Linux server setup), run this
on the Ollama PC (install Lich there with `py -m pip install -e .`), allow port
8766 through its firewall, and set
`pause_probe_url = "http://<ollama-pc>:8766"`:

```powershell
lich probe
```

Without that, pausing is off and the run log says so.

## The agent

| Tool | Does |
|---|---|
| `run` | a shell command in the sandbox (output capped) |
| `read_file`, `write_file`, `edit_file` | files in the project |
| `search` | grep the project |
| `run_check` | the milestone's check, exactly as Lich runs it |
| `finish`, `stuck` | done / ask the user |

Old tool output is trimmed and the oldest steps are dropped to stay under
`max_input_tokens`. The agent keeps short notes in `AGENTS.md`, which every
milestone starts with, so it doesn't re-explore the project each time.

**Where commands run** (`backend`):

| Back end | Where | Default on |
|---|---|---|
| `docker` | a container from `lich-sandbox:latest` (Rust + Python; built by `docker compose up --build`) | Linux |
| `wsl` | the `lich-sandbox` WSL distro (`lich setup-wsl`) | Windows |
| `local` | this machine, no isolation; development only | — |

If a project needs something outside its folder (a tool, a link), the agent
puts the commands in `.lich-setup.sh`; it runs in every fresh sandbox.

## Settings

Everything is in `lich.toml`, with comments; the **settings page** (sliders
icon, top right) edits the same options without a restart. The ones that
matter most:

| Setting | Default | Note |
|---|---|---|
| `ollama_url`, `model` | | where your model is |
| `max_input_tokens` | 34000 | keep well under the model's context window, or Ollama silently cuts prompts |
| `auto_resolve_after` | 180 | seconds before Lich solves a help request itself; 0 = always wait |
| `pause_on_user`, `pause_vram_mb`, `resume_after` | on, 2500, 120 | [sharing the PC](#sharing-the-pc) |
| `final_review`, `review_rounds` | on, 2 | the end-of-project review |
| `[limits]` | | when to restart and when to ask you |

Optional `.env` for Docker Compose: `WEB_PORT` (8765) and `WEB_TOKEN` (set it
on an untrusted network: anyone who can open the UI can run code in the sandbox).

## Command line

```bash
lich plan ~/projects/todo-rs "A Rust CLI todo app with add, list, done"
lich status ~/projects/todo-rs
lich run ~/projects/todo-rs        # Ctrl+C any time; run again to resume
lich auto                          # unattended: plan goal.md, then run
```

With Docker: `docker compose run --rm lich <command>`.

## Files

| Path | What |
|---|---|
| `<project>/.lich/contract.json` | goal, setup commands, milestones and checks (editable) |
| `<project>/.lich/log.jsonl` | every turn and every decision, with reasons |
| `<project>/AGENTS.md` | the agent's notes |
| `<project>/.lich-setup.sh` | the project's own sandbox setup |
| `projects/.lich-settings.toml` | changes made on the settings page |

## Development

```bash
pip install -e '.[dev]'
pytest        # no Ollama, Docker or WSL needed
```

Projects and settings from the OpenHands-based version are picked up as they
are (`.supervisor/`, `.openhands/setup.sh`, `supervisor.toml`).
