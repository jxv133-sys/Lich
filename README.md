# Lich

Runs a coding agent on your local Ollama model and babysits it, so you don't
have to. Leave it running overnight; "done" is decided by real commands, never
by the model's word.

The agent does the actual work (reading files, running commands, iterating).
It's either Lich's own **lite** agent (small, built for local models, no big
dependencies) or the [OpenHands](https://github.com/OpenHands/software-agent-sdk)
agent; see [Engines](#engines-lite-or-openhands). Lich does what you were doing
by hand:

| The agent... | Lich... |
|---|---|
| says it's done | runs the milestone's **check command** itself. If it fails, sends back the real error: "You are NOT done." |
| stops to ask "should I continue?" | answers "yes, decide yourself" (and asks *you* only if it keeps asking) |
| stops mid-task / returns nothing useful | tells it to keep going, with the current check output |
| loops while thinking, repeating the same sentences inside one reply | cuts the reply off within seconds (instead of letting it run to the token limit) and restarts the milestone fresh |
| loops, or repeats the same failure 3 turns in a row | throws away the conversation and restarts the milestone fresh, with a handoff note |
| burns a whole turn without changing any file | restarts the milestone |
| makes a check "pass" by running no tests, or by skipping or deleting tests (Rust/Python) | doesn't accept it: "ran 0 tests" or "skipped/removed tests" counts as a failure, with the reason sent back |
| re-runs commands it already ran and gets the same results | tells it once to stop, list what it has ruled out and run one new decisive experiment; if it keeps going, asks you |
| makes no progress for 4 turns (no file changed, same check result), even across restarts, or spends 400K tokens that way | asks you, with what it kept repeating and its latest reasoning |
| replies `STUCK: ...` (it's told to when it runs out of ideas) | asks you right away |
| still can't do it after 3 restarts | asks you for guidance (type a hint, skip, or quit) |
| ...and nobody answers within 3 minutes (you're asleep) | diagnoses the problem itself with a fresh model call (check output, code, notes, what was tried) and retries with that as guidance; after 2 such tries, or if the milestone can't be done as specified, skips it and carries on. **Wait for me** on the help card (or starting to type) holds the countdown |

When the last milestone is done, a **final review** checks the project as a
whole, again with real commands:

1. Every finished milestone's check runs again. One that a later milestone broke
   goes back to *pending* (with the failure as a note) and the agent fixes it.
2. Your model lists each requirement in the goal and writes one end-to-end test
   command for it (build the program, run it, check the output). Lich
   runs them. Each failing requirement becomes a new milestone, with that
   command as its check, and the agent works on it like any other.
   For Rust and Python projects it first runs the whole test suite the way a
   fresh machine would: `cargo build --release` and the full `cargo test`;
   for Python, `pytest` in a clean virtualenv with only the dependencies the
   project declares (catches packages the agent installed by hand but never
   added to requirements).
3. This repeats up to `review_rounds` times (default 2); the round after that only
   reports. The result shows in the web UI's *Final review* card, in
   `lich status`, and in `.lich/review.json`. Requirements no command
   can test (e.g. "messages are clear") are listed for you to check yourself.

On a finished project, *Run* becomes *Run review*. Turn it off with
`final_review = false` in `lich.toml`.

Work is split into **milestones**, each run in a fresh conversation with a small
scope. That's where local models do their best work: a 30K-token conversation
full of `apt` output is where they get lost.

"Done" is decided by real commands (`cargo build`, `pytest`, ...), never by the
model's opinion. Progress is measured by hashing the project files on disk, so
it works however the agent writes files.

## Quick start (Docker Compose)

Needs a Linux machine with Docker, and an Ollama server reachable from it
(the default `lich.toml` points at `http://192.168.50.95:11434`).

```bash
git clone <this repo> && cd lich
docker compose up --build -d
```

Then open **http://<that-machine>:8765** in a browser.

### Web interface

- **Ideas chat** (button under *New project*): brainstorm with your model
  before anything becomes a project. It can look at your existing projects
  (goals, plans, files) and read public web pages such as docs (never
  addresses on your LAN; turn web access off with `chat_web = false`). When
  you settle on something it shows a *Start this project* button that opens
  New project with the idea filled in. Chats are saved in `projects/.ideas/`.
  It runs no code. It shares the GPU with any running project.
- **New project**: describe what you want, roughly, and press *Shape it with
  the assistant*. It drafts a goal and asks a few clarifying questions
  (language, commands, where data lives, error behaviour...) with suggested
  answers to click, or answer in your own words; skip any and it picks a
  sensible default. Each round updates the goal on the right, which you can
  edit at any time, until it says it's ready. Then *Plan milestones*: your
  model drafts the plan in ~30 seconds. (*Write the goal myself* skips the
  questions. The idea box is pre-filled from `goal.md`.)
- **Review the plan**: edit the goal, setup commands, and each milestone's
  title, instructions, check command and notes. Reorder, add, delete, or set a
  milestone back to `pending` to redo it. *Save*.
- **Add a milestone** by describing it in plain words and pressing *Draft
  milestone*: your model writes the title, instructions and check command,
  using the project's files and existing checks as a guide. Or add a blank one,
  write the title/instructions yourself, and press *Suggest* next to the check
  command. Drafts aren't saved until you press *Save*, so read the command
  first: it decides when the milestone counts as done.
- **Run**: watch it live on the right: each turn's outcome (actions, files
  changed, check passed/failed, and what Lich decided), plus the
  agent's individual steps. The *Chat* tab shows the agent's reply **as the
  model writes it**, token by token (tick *thinking* to watch its reasoning
  too), and a status line says what it's doing right now ("Running $ cargo
  build... 42s"). Set `stream = false` in `lich.toml` if your Ollama
  version has trouble streaming with tool calls.
- **Stats** tab: working time, turns, agent actions, check pass rate, restarts,
  how often it needed you, files changed, tokens in/out and peak context size
  (vs `max_input_tokens`); a turn-by-turn timeline (hover a bar for details); a
  per-milestone table; and breakdowns of why Lich stepped in, how
  turns ended, which tools the agent used, and the most-changed files. Runs
  logged before this version show no tokens, and their time is estimated from
  log timestamps.
- **When the agent needs help**, a card shows why, what the agent said, and the
  check's output. Type a hint and *Retry with guidance*, or *Skip* / *Stop*.
- **Test it yourself.** Every program is built with debug logging (Rust:
  `RUST_LOG=debug`, Python: `--verbose` / `LOG_LEVEL=DEBUG`; its README says
  how). If something breaks, open *Found a problem while testing?* on the
  project, describe what you did and paste the error output and logs.
  Lich drafts a fix milestone: the agent first writes a regression test
  that reproduces the problem (that test is the check), then fixes the code.
  *Save*, *Run*.
- **⋯ menu** (next to a project's name, or on hover in the sidebar): *Rename*
  (renames the folder too), *Download project (.zip)* (without build output,
  dependencies or Lich's state; `.git` is kept), and *Delete*: either
  remove it from Lich and keep the code, or delete the folder with
  the code (type the name to confirm). A project that's still being planned
  can be cancelled from the sidebar. Single files download from the *Files* tab.
- **Stats → Model** describes the model from Ollama: name, architecture,
  parameters, quantization, size on disk, memory use (and how much is on the
  GPU), capabilities, sampling, and its context window, with a warning if
  Ollama's context is smaller than what Lich sends (prompts would be
  cut) or larger than the model was trained for.
- The logo (a skull whose eyes are a terminal prompt and a cursor) draws
  itself in on load; its cursor eye blinks while a run is going and both
  eyes turn amber when the agent needs you; the browser
  tab's icon changes color the same way. Motion is kept to moments that mean
  something (a milestone completing, the help card arriving, a project
  finishing) and
  is off when your system asks for reduced motion.
- **Chat** shows how long each step took: the model's time for a reply or tool
  call, how long a command ran, how long a check took. Hover for the time.
- **Stop** any time; progress is saved, *Run* resumes. Runs keep going when you
  close the tab; one run at a time (one GPU).
- The browser tab title shows `⚠ <project> needs help` when the agent is waiting
  on you, and (if you allow it) you get a desktop notification while the tab is
  in the background. Finished milestones fold to one line; *Expand all* shows them.
- Shortcuts: `Ctrl+S` saves the plan, `Ctrl+Enter` plans a new project or sends
  guidance. On narrow screens the project list is behind the ☰ button.

The code ends up in `./projects/<name>` on the host.

Optional `.env` settings (copy `.env.example`):

| Variable | Meaning |
|---|---|
| `WEB_PORT` | web UI port (default 8765) |
| `WEB_TOKEN` | if set, the UI asks for this token. Anyone who can open the UI can make the agent run code in its sandbox, so set it on untrusted networks |

Settings (model, context limits, restart limits) are in `lich.toml`; edit
it and `docker compose restart`, no rebuild needed. Or use the settings page
in the UI (sliders icon, top right): no restart needed.

### Without the web UI

```bash
# Unattended: plans from goal.md into ./projects/$PROJECT, then runs.
docker compose run --rm lich auto
# Interactive in the terminal (asks you when the agent is stuck):
docker compose run --rm lich run todo-rs
docker compose run --rm lich status todo-rs
```

`auto` reads `PROJECT`, `REVIEW_PLAN` (1 = stop after planning) and
`ON_ESCALATE` (`auto`, the default: diagnose and retry by itself, then skip;
`stop`; or `skip`) from `.env`. `GOAL`, if set, is used instead
of `goal.md`.

How it works: Lich container gets the host's Docker socket, so the
agent sandboxes it starts are normal sibling containers on the host (visible in
`docker ps`). It finds the host path of `./projects` itself, so the sandbox
mounts the right folder. Access to the Docker socket is effectively root access
to the host; only run images you built.

## Engines: lite or OpenHands

`engine` in `lich.toml` (or on the settings page) picks the agent:

- `openhands` (the default for now): the OpenHands agent in its agent-server
  container, a ~6 GB image.
- `lite`: Lich's own agent loop (`lich/harness.py`). Eight tools: `run`,
  `read_file`, `write_file`, `edit_file`, `search`, `run_check`, `finish`,
  `stuck`. Its commands run exactly the way checks run, every tool result is
  capped, and old output is trimmed so the context stays small. Its thinking is
  never sent back to the model. No dependencies outside Python itself.

With `lite`, `backend` says where commands run:

- `docker` (Linux server): a plain container from `lich-sandbox:latest` with
  Rust and Python (~1.5 GB). Build it once: `docker compose build sandbox`.
- `wsl` (everything on one Windows PC, see below).
- `local`: this machine, no isolation. Development and tests only.

Try the lite engine on a few projects next to OpenHands (the Stats tab shows
turns, tokens and time) before switching for good.

### Everything on one Windows PC (lite + WSL)

No Linux server and no Docker: Lich runs on Windows next to Ollama, and the
agent works in a WSL distro that can see nothing of Windows except the
projects folder, and can't start Windows programs.

1. Install Python 3.12+ for Windows, then in PowerShell:
   ```powershell
   git clone https://github.com/jxv133-sys/Lich; cd Lich
   py -m pip install -e .
   ```
2. Create the sandbox distro (one time; Windows Home is fine):
   ```powershell
   wsl --install Debian --name lich-sandbox --no-launch
   wsl -d lich-sandbox -u root -- bash "/mnt/c/path/to/Lich/scripts/wsl-sandbox-setup.sh" "C:\path\to\Lich\projects"
   wsl --terminate lich-sandbox
   wsl -d lich-sandbox -- ls /lich/projects    # your projects, nothing else of Windows
   ```
   Optional, a clean copy for every run: `wsl --export lich-sandbox C:\path\to\lich-sandbox.tar`,
   then set `wsl_base` to that file.
3. In `lich.toml`: `engine = "lite"`, `backend = "wsl"`,
   `ollama_url = "http://localhost:11434"`.
4. `lich web --projects projects` and open http://localhost:8765.

## Install without Docker

Needs Python 3.12+. The lite engine needs nothing else; the OpenHands engine
needs Docker and `pip install -e '.[openhands]'`.

```bash
cd lich
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest            # unit tests, no Ollama or Docker needed
```

## Use

```bash
# 1. Draft a plan (one call to your local model)
lich plan ~/projects/todo-rs "A Rust CLI todo app: add, list, done, remove; stores tasks in a JSON file"

# 2. Review it. Edit ~/projects/todo-rs/.lich/contract.json if needed,
#    especially the check commands: they define "done".
lich status ~/projects/todo-rs

# 3. Run. Ctrl+C any time; run again to resume from the next unfinished milestone.
lich run ~/projects/todo-rs
```

The project folder is mounted into the sandbox at `/workspace/project`, so the
code ends up in your folder on the host.

### The contract

`.lich/contract.json`:

```json
{
  "goal": "A Rust CLI todo app ...",
  "setup": ["command -v cargo || (curl -sSf https://sh.rustup.rs | sh -s -- -y)"],
  "milestones": [
    {
      "title": "Scaffold the cargo project",
      "instructions": "Create a binary crate named todo with clap and serde dependencies.",
      "check": "cargo build",
      "status": "pending"
    }
  ]
}
```

- **setup** runs (via `bash -lc`) every time the sandbox starts, before any
  milestone. Keep commands safe to re-run. Installing toolchains here means the
  agent doesn't spend 10 slow turns doing it.
- **check** is one shell command run from the project root; exit code 0 means
  done. Make it strict: `cargo build` only proves it compiles; `cargo test add`
  proves a feature works.
- Set a milestone's `status` back to `"pending"` to redo it, or to `"skipped"`
  to skip it.

### Logs

Everything Lich decides goes to `.lich/log.jsonl`: each turn's
outcome, files changed, check result, and the decision with its reason.

## Settings

`lich.toml` in the current directory (or `--config path`). See the
shipped file for every option with defaults. The important ones:

- `max_input_tokens` must stay well below the model's context window (qwen-abl
  is 49152). OpenHands summarizes history to stay under it. If it's too close,
  Ollama silently cuts the start of the prompt and the agent loses its task.
- `iterations_per_turn`: tool calls per turn before Lich checks in.
- `loop_guard` (on by default) cuts off a reply that keeps repeating itself. If
  your model loops often, also try Qwen's sampling advice for thinking mode:
  `top_p = 0.95`, `top_k = 20`, `presence_penalty = 1.5` (commented out in the
  shipped `lich.toml`).
- `[limits]`: when to restart and when to ask you.
- `notes` (on by default): the agent keeps `AGENTS.md` in the project, short
  notes on what exists, how to build and test, and what was hard to find out.
  Each milestone starts with those notes and the file list, so the agent
  doesn't spend its first steps (and context) re-exploring the project. The
  project page shows the notes under **Project notes**.

The **settings page** in the web UI (the sliders icon, top right) edits the same
options. Changes are saved to `.lich-settings.toml` in the projects folder,
on top of `lich.toml`, and apply from the next run; each changed field
can be reset on its own, or all at once with **Reset all**.

## Notes

- The sandbox image has no Rust/Node toolchains; `setup` installs them each run.
  To skip that, build your own image `FROM ghcr.io/openhands/agent-server:latest-python`
  with the toolchain installed and set `server_image`.
- Files the agent creates may be owned by the container's user. If your host
  user can't edit them afterwards: `sudo chown -R $USER ~/projects/todo-rs`.
