# Lich

A coding agent for your local Ollama model that you can leave running
overnight. Lich splits the goal into milestones, lets the agent work on each
one, and decides "done" with **real commands** (`cargo test`, `pytest`, ...),
never with the model's word.

Built for Rust and Python projects and for small local models: the agent has
8 tools, a small context, and no dependencies beyond Python itself.

## Quick start

The usual setup: Lich and the agent's sandbox on a **Linux server**, Ollama on
your **Windows gaming PC**, which also runs real Windows tests and tells Lich
when you're using it.

**1. Linux server** (Docker):

```bash
git clone https://github.com/jxv133-sys/Lich && cd Lich
docker compose up --build -d
```

Open `http://<server>:8765`; on the settings page set `ollama_url` and `model`.
Code ends up in `./projects/<name>`.

**2. Windows PC** (Python 3.12+). Install Lich, then set it up once in a
PowerShell opened **as administrator**:

```powershell
git clone https://github.com/jxv133-sys/Lich; cd Lich
py -m pip install -e .
lich pc --setup
```

It creates a hidden standard user `lich-test` that Windows tests run as, a
folder for them (`C:\lich-runs`), a firewall rule for your LAN only, and prints
a token. Put the PC's address (`http://<pc>:8766`) and that token in Lich's
settings page under **Windows PC**. Then, in a normal PowerShell, keep this
running:

```powershell
lich pc
```

Both parts are optional: without the PC, Lich still works, just without
Windows tests or pausing.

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

It pauses when any of these is true (thresholds on the settings page):

- a game or 3D app keeps the GPU's 3D engine busy (40%+; Windows);
- other programs need the VRAM and the model no longer fits (NVIDIA);
- you're at the keyboard or mouse and RAM is short.

Ollama itself never counts, so Lich doesn't pause because of itself. During a
run, the run line shows **PC free** / **PC paused for you** (hover for the
readings) or **PC watch off** with the reason. To see what it sees while you
start a game, run this on the PC:

```powershell
lich pc --check
```

This needs `lich pc` running on the PC (see the quick start) when Lich runs on
another machine; without it, pausing is off and the run log says so.

`lich pc` also keeps the PC from going to sleep while Ollama has a model loaded
or Lich is using it, and for 30 minutes after, so a retry or the next step
doesn't find it asleep. The screen still turns off on your
power plan's schedule; only sleep is held off. Once Lich is done, the PC sleeps
as usual.

## Windows tests

Building a Windows `.exe` works on Linux (the sandbox has the
`x86_64-pc-windows-gnu` target); running it needs Windows. A check can end
with a part that runs on your PC:

```
cargo build --target x86_64-pc-windows-gnu && windows: target\x86_64-pc-windows-gnu\debug\todo.exe --version
```

The part before `windows:` runs in the sandbox. Lich then sends the project
(sources, data and the built `.exe`/`.dll` files, nothing else from `target`)
to `lich pc`, which runs the rest in `cmd.exe`:

- as `lich-test`, a standard user that can't open your files;
- in a fresh folder under `C:\lich-runs`, deleted afterwards, with anything the
  command left running killed;
- hidden (no console window), and only after waiting if you're using the PC.

Once a Windows PC is set, the planner adds these checks only where running on
Windows matters (usually one or two milestones and the last); everything else
stays in the sandbox.

## The agent

| Tool | Does |
|---|---|
| `run` | a shell command in the sandbox (output capped) |
| `read_file`, `write_file`, `edit_file` | files in the project |
| `search` | grep the project |
| `diagnostics` | build, then just the compiler errors, each once, with the suggested fix |
| `symbols` | where a function or type is defined (signature) and used |
| `diff`, `revert` | what changed since the milestone began; put one file back |
| `run_windows` | a command on your Windows PC (only when one is set up) |
| `run_check` | the milestone's check, exactly as Lich runs it |
| `finish`, `stuck` | done / ask the user |

Each milestone starts with a fresh conversation and a brief, so the agent
doesn't spend its first steps exploring:

- what the previous milestone changed and how its check ended;
- a code map: every source file's functions, types and tests, one line each
  (Rust, Python, C/C++, Go, JavaScript/TypeScript);
- for C/C++: which `#include <...>` headers the sandbox (and the Windows
  cross-compiler) can't find, with the package to install;
- the files this milestone most likely needs, in full (named in the
  instructions or check, or changed last milestone);
- the agent's own notes in `AGENTS.md`.

The brief takes up to `brief_share` (25%) of `max_input_tokens`. During the
milestone, old tool output is trimmed and the oldest steps are dropped to stay
under `max_input_tokens`. Set `num_ctx` to the context size Lich should ask
Ollama for on every call (0 leaves Ollama's own setting).

**Where commands run** (`backend`):

| Back end | Where | Default on |
|---|---|---|
| `docker` | a container from `lich-sandbox:latest` (Rust + Python; built by `docker compose up --build`) | Linux |
| `wsl` | the `lich-sandbox` WSL distro (`lich setup-wsl`) | Windows |
| `local` | this machine, no isolation; development only | — |

If a project needs something outside its folder (a tool, a link), the agent
puts the commands in `.lich-setup.sh`; it runs in every fresh sandbox.

## The consultant

Set `consult_model` to a bigger, smarter model and Lich uses it for the few
calls where being right matters more than being fast:

- planning (and splitting milestones that hold two tasks);
- a milestone that has been worked on for `consult_after_minutes` (30) without
  passing: it reads the code, the check output and what was tried, and its
  advice goes into the milestone's notes for a fresh conversation (at most
  `consult_max`, 2, per milestone);
- help requests nobody answered in time;
- the final review.

It may spill from VRAM into RAM; a mixture-of-experts model (few parameters
active per token) stays usable there, a big dense one doesn't. Loading it
pushes the main model out of VRAM for a minute or two each time. If it isn't
set, or fails, the main model answers. `consult_url` can point at another
machine's Ollama.

## Sharing stats to improve Lich

**Stats → Share stats to improve Lich** copies an anonymous report: time,
turns, restarts, tools used, why the supervisor stepped in (as fixed
categories), tokens, consults, run outcomes and Lich's settings. It never holds
project names, goals, milestone titles, check commands, file names, code,
output, addresses or tokens; projects are numbered. Expand **What gets copied**
to read it before you paste it anywhere.

## Settings

Everything is in `lich.toml`, with comments; the **settings page** (sliders
icon, top right) edits the same options without a restart. The ones that
matter most:

| Setting | Default | Note |
|---|---|---|
| `ollama_url`, `model` | | where your model is |
| `max_input_tokens` | 34000 | keep well under the model's context window, or Ollama silently cuts prompts |
| `consult_model` | | a bigger model for planning, help requests, slow milestones and the final review ([below](#the-consultant)) |
| `num_ctx` | 0 | context size sent to Ollama on every call; 0 = Ollama's setting |
| `brief_share` | 0.25 | share of `max_input_tokens` for the milestone brief; 0 = off |
| `auto_resolve_after` | 180 | seconds before Lich solves a help request itself; 0 = always wait |
| `windows_pc`, `windows_pc_token` | | your PC running `lich pc` ([Windows tests](#windows-tests)) |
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

## Everything on the Windows PC (optional)

Lich can also run on the Windows PC itself, with the agent in a locked-down WSL
distro instead of Docker. It needs virtualization on in the BIOS (VT-x / SVM),
and Windows then runs its hypervisor all the time, which can cost a few percent
in games.

```powershell
lich setup-wsl
lich web --projects projects
```

`lich setup-wsl` creates the `lich-sandbox` distro, installs Rust and Python
and cuts it off from Windows except the `projects` folder. Safe to re-run.

## Development

```bash
pip install -e '.[dev]'
pytest        # no Ollama, Docker or WSL needed
```

Projects and settings from the OpenHands-based version are picked up as they
are (`.supervisor/`, `.openhands/setup.sh`, `supervisor.toml`).
