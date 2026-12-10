<p align="center">
  <img src="docs/img/lich.gif" width="132" alt="Lich logo: a skull whose eyes are a terminal prompt and a blinking cursor">
</p>

<h1 align="center">Lich</h1>

<p align="center">
  <b>A coding agent for your own Ollama model that you can leave running overnight.</b><br>
  It plans the work as milestones, works through them in a sandbox, and only calls one done when a real command proves it.
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="Runs on Ollama" src="https://img.shields.io/badge/runs%20on-Ollama-000000?logo=ollama&logoColor=white">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-52c98f">
  <img alt="Linux and Windows" src="https://img.shields.io/badge/platform-Linux%20%7C%20Windows-1d7a4f">
  <img alt="Local only" src="https://img.shields.io/badge/cloud-none-1d7a4f">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#features">Features</a> ·
  <a href="#settings">Settings</a> ·
  <a href="#faq">FAQ</a>
</p>

<p align="center">
  <img src="docs/img/stats.png" alt="Lich's web UI: a project's plan on the left, its stats on the right" width="900">
</p>

## Why Lich

Local models can write real code, but left alone they wander: they claim
they're done when they aren't, loop on the same error, skip the tests, or stop to
ask "should I continue?". Lich is the supervisor that keeps them on track.

- **"Done" is decided by a command, never by the model.** Every milestone has
  a check (`cargo test add`, `pytest tests/test_add.py`, ...). It passes or the
  agent keeps working, and a check that ran zero tests, or skipped them, doesn't count.
- **Built for small models on your own hardware.** It needs one GPU and one
  Ollama, no API keys and no cloud. The agent has a small, sharp toolset and a fresh
  conversation per milestone, briefed with a code map and the files it needs.
- **Leave it running.** Lich nudges, restarts and diagnoses on its own. When it
  needs you, it asks once; if you're asleep, it works the problem out or moves on.
- **Shares your PC.** Start a game and Lich pauses and frees the VRAM. Stop
  playing and it carries on.
- **Tests on real Windows.** It builds `.exe` files in a Linux sandbox and runs
  them on your Windows PC as a locked-down user.

## Quick start

The usual setup is Lich and the agent's sandbox on a **Linux server**, and
Ollama on your **Windows PC**. The PC also runs Windows tests and tells Lich
when you're using it.

**1. Linux server** (Docker):

```bash
git clone https://github.com/jxv133-sys/Lich && cd Lich
docker compose up --build -d
```

Open `http://<server>:8765`, and on the settings page (sliders icon) set
`ollama_url` and `model`. Projects are saved in `./projects/<name>`.

**2. Windows PC** (optional, Python 3.12+). In a PowerShell opened **as administrator**:

```powershell
git clone https://github.com/jxv133-sys/Lich; cd Lich
py -m pip install -e .
lich pc --setup
```

This creates a hidden standard user `lich-test` for Windows tests, a folder for
them (`C:\lich-runs`) and a LAN-only firewall rule, then prints a token. Put
`http://<pc>:8766` and that token in Lich's settings under **Windows PC**.
Then keep this running in a normal PowerShell:

```powershell
lich pc
```

Without the PC, Lich still works; it just can't run Windows tests or pause for you.

## How it works

```mermaid
flowchart LR
    A[Your idea] --> B[Goal<br>the assistant asks a few questions]
    B --> C[Plan<br>milestones, each with a check]
    C --> D{Agent works<br>on a milestone}
    D --> E[Run the check]
    E -- passes --> F[Next milestone]
    E -- fails --> G[Lich decides:<br>nudge · restart · consult · ask you]
    G --> D
    F --> D
    F -- all done --> H[Final review<br>every check, the full test suite,<br>one test per requirement]
```

1. **Idea → goal.** Describe it roughly; the assistant asks what it needs to
   know and drafts a goal precise enough to test. (Or brainstorm in the *Ideas* chat first.)
2. **Plan.** Your model drafts small milestones, one task each, each with a
   **check command** that defines done. Review and edit them; the check is what matters.
3. **Run.** Each milestone gets a fresh conversation and a brief. You can watch
   live: the reply as it's written, every command, every file changed, every check result.
4. **Final review.** Every check runs again in a fresh sandbox, plus the whole
   test suite, plus one end-to-end test per requirement of the goal. Anything
   that fails becomes a new milestone.
5. **Test it yourself.** Found a bug? *Found a problem while testing?* turns
   your description and logs into a fix milestone with a regression test.

## Features

<table>
<tr>
<td width="50%" valign="top">

**Supervision**
- Checks decide "done"; a test guard rejects passes that skipped or deleted tests
- Nudges, fresh restarts and loop detection
- Asks you once, with the evidence; [answers itself](#what-lich-does-when-the-agent) if you're away
- A [consultant](#the-consultant): a bigger model for planning and stuck milestones
- Milestones with two tasks in them get split

**The agent**
- [13 tools](#the-agent), including compiler errors, symbol lookup, diff/revert and running on Windows
- Briefed at every milestone: code map, handoff, likely files, missing libraries
- Rust, Python, C/C++, Go, JS/TS
- Sandboxed in Docker or a locked-down WSL distro

</td>
<td width="50%" valign="top">

**Your PC**
- [Pauses for games](#sharing-the-pc) and frees the VRAM
- Keeps the PC awake while it works, screen off
- [Real Windows tests](#windows-tests) as a separate, unprivileged user

**The web UI**
- Live chat, activity feed, project files, stats
- Per-run and per-milestone stats, turn timeline
- Works on a phone
- [Anonymous stats](#sharing-stats-to-improve-lich) to share, with nothing from your project in them

</td>
</tr>
</table>

<p align="center">
  <img src="docs/img/phone.png" alt="Lich on a phone: the plan tab" width="260">
</p>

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

Each job has its own switch (Settings → Consultant, or in `lich.toml`):
`consult_plan`, `consult_stuck`, `consult_rescue` and `consult_review` are on;
`consult_goal` ("shape with assist"), `consult_draft` (drafting a milestone)
and `consult_ideas` (the ideas chat) are off, since you wait on those.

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

Lich is plain Python with no dependencies outside the standard library; the
web UI is a single HTML file. Projects and settings from the earlier
OpenHands-based version still load as they are (`.supervisor/`,
`.openhands/setup.sh`, `supervisor.toml`).

## FAQ

<details>
<summary><b>Which model should I use?</b></summary>

One with tool calling (Stats → Model shows its capabilities) and a context
window comfortably above `max_input_tokens`; the best one is the largest
coder model that fits in your VRAM. A bigger mixture-of-experts model makes a good
[consultant](#the-consultant), even when it spills into RAM.
</details>

<details>
<summary><b>Does my code leave my machine?</b></summary>

No. Everything runs against your own Ollama. The only network calls are to
Ollama, to your Windows PC if you set one up, and to package registries when
the agent installs dependencies in the sandbox. The *Ideas* chat may fetch
public web pages, and you can turn that off with `chat_web`.
</details>

<details>
<summary><b>Will it slow down my games?</b></summary>

When a game starts using the GPU, Lich pauses and unloads the model, usually
within seconds. It carries on once the PC has been free for 2 minutes. Run
`lich pc --check` to see what it measures.
</details>

<details>
<summary><b>A milestone is taking forever. What can I do?</b></summary>

Set a [consultant](#the-consultant). After 30 minutes without a pass it takes a
fresh look and gives the agent new guidance. You can also answer the help card
with a hint, skip the milestone, or edit its check: a check that can't pass is
the most common cause.
</details>
