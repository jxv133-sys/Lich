"""Drives Lich's agent (harness.py) milestone by milestone, applying the watchdog.

The agent's commands run in a sandbox back end (backends.py: a Docker
container, a WSL distro, or this machine) with the project folder mounted.
The supervisor reads the project files directly to measure progress, and runs
each milestone's check in the same sandbox, so it sees exactly what the agent sees.
"""

from __future__ import annotations

import shlex
import threading
import time
from contextlib import ExitStack
from collections.abc import Callable
from pathlib import Path

from . import consult, progress, review, testguard
from .chat import LiveStream, chat_record
from .collector import TurnCollector
from .config import Settings
from .contract import DONE, SKIPPED, Contract, Milestone
from .hostpath import host_path
from .log import RunLog
from .loopguard import RepetitionDetector
from .sandbox import Sandbox, SandboxError
from .sandbox import missing as env_missing
from .prompts import NOTES_FILE, handoff_note, milestone_prompt
from .watchdog import Action, CheckResult, Decision, MilestoneState, TurnEnd, decide


class Quit(Exception):
    pass


def _bash(cmd: str) -> str:
    # Login shell, so toolchains installed by setup (rustup, nvm...) are on PATH.
    # pipefail: `cargo build | tee log` must fail when cargo fails.
    return f"bash -lc {shlex.quote('set -o pipefail; ' + cmd)}"


ESCALATE_MODES = ("ask", "stop", "skip", "auto")

# A custom escalation handler (used by the web UI) gets
# (milestone, decision, check) and returns one of:
#   ("guidance", "text")   retry the milestone with this hint
#   ("skip", "")           skip the milestone
#   ("stop", "")           stop the run
EscalationHandler = Callable[[Milestone, Decision, CheckResult], tuple[str, str]]


class Supervisor:
    def __init__(
        self,
        settings: Settings,
        project_dir: Path,
        contract: Contract,
        log: RunLog,
        on_escalate: str | EscalationHandler = "ask",
    ):
        if not callable(on_escalate) and on_escalate not in ESCALATE_MODES:
            raise ValueError(f"on_escalate must be one of {ESCALATE_MODES}, not {on_escalate!r}")
        self.settings = settings
        self.project_dir = Path(project_dir).resolve()
        self.contract = contract
        self.log = log
        # ask = prompt in the terminal; stop/skip = unattended; callable = custom (web UI)
        self.on_escalate = on_escalate
        self._stop = threading.Event()
        self.infra_error = ""  # set when the run stopped because the sandbox wasn't usable
        self.sandbox: Sandbox | None = None
        self._conversation = None
        self._inbox: list[str] = []  # the user's messages for the agent, read at its next step
        self._inbox_lock = threading.Lock()
        self._milestone_n = 0  # tags chat records with the milestone they belong to
        # The model's output while it's still being generated (web UI only).
        self._live_turn: dict | None = None
        self.review_status = ""  # what the final review is doing now, for the page
        self.live = LiveStream(lambda **rec: self.log.publish("stream", milestone=self._milestone_n, **rec))
        self._loop = RepetitionDetector()
        self._loop_checked = 0.0
        self._looping = ""  # set when the loop guard cut the current reply off
        self.gate = None  # usage.UsageGate while a run is going and pausing is on
        # Size of the latest prompt sent to the model: {"tokens", "max"} (web UI)
        self.context: dict | None = None
        self._context_thread: threading.Thread | None = None

    def request_stop(self) -> None:
        """Ask the run to stop (thread-safe). Pauses the agent mid-turn if one is
        running; progress is saved and the run ends at the next safe point."""
        self._stop.set()
        self._interrupt()

    def _interrupt(self) -> None:
        """Cut the agent off now, even mid-reply. interrupt() cancels the model
        call in progress; pause() (the fallback) waits for it to finish."""
        conversation = self._conversation
        if conversation is None:
            return
        for method in ("interrupt", "pause"):
            try:
                getattr(conversation, method)()
                return
            except Exception:
                continue

    def interject(self, text: str) -> bool:
        """The user talks to the agent mid-run. Delivered at the agent's next step;
        False when no conversation is running (then the page asks the model apart)."""
        conversation = self._conversation
        if conversation is None or getattr(conversation.state, "execution_status", "") != "running":
            return False
        with self._inbox_lock:
            self._inbox.append(text)
        self.log.chat({"role": "user_note", "text": text}, milestone=self._milestone_n)
        self.log.event("interject", chars=len(text))
        return True

    def _take_inbox(self) -> list[str]:
        with self._inbox_lock:
            notes, self._inbox = self._inbox, []
        return notes

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Quit()

    def _activity(self, kind: str, event) -> None:
        if kind == "StreamingDeltaEvent":  # one token or so of the reply being written
            content, reasoning = getattr(event, "content", None), getattr(event, "reasoning_content", None)
            self.live.delta(content, reasoning)
            self._guard_loop(reasoning, content)
            return
        record = chat_record(event)
        if record:
            self._loop.reset()
            self.live.end()  # the finished message/tool call replaces the live text
            self.log.chat(record, milestone=self._milestone_n)
            if kind in ("ActionEvent", "MessageEvent"):  # each follows a model response
                self._refresh_context()

    def live_turn(self) -> dict | None:
        """The turn in progress so far (not in the log until it ends), for live stats."""
        live = self._live_turn
        if live is None:
            return None
        try:
            tokens, before = _token_usage(live["conversation"]), live["tokens_before"]
        except Exception:
            tokens, before = {"prompt": 0, "completion": 0}, {"prompt": 0, "completion": 0}
        collector = live["collector"]
        with collector._lock:
            actions, tools = collector.actions, dict(collector.tool_counts)
        seconds = time.monotonic() - live["started"] - (self._paused_seconds() - live["paused_before"])
        return {"milestone": live["milestone"], "seconds": round(max(0.0, seconds), 1),
                "actions": actions, "tools": tools,
                "prompt_tokens": max(0, tokens["prompt"] - before["prompt"]),
                "completion_tokens": max(0, tokens["completion"] - before["completion"])}

    def _refresh_context(self) -> None:
        """Publish how full the model's context is, after each model response.
        Off the SDK's event thread: reading stats may need a request to the sandbox."""
        if self._context_thread is not None and self._context_thread.is_alive():
            return

        def read():
            time.sleep(0.5)  # let the server's stats update for this response arrive
            conversation = self._conversation
            if conversation is None:
                return
            tokens = _token_usage(conversation)["context"]
            if tokens and (self.context or {}).get("tokens") != tokens:
                self.context = {"tokens": tokens, "max": self.settings.max_input_tokens}
                self.log.publish("context", milestone=self._milestone_n, **self.context)

        self._context_thread = threading.Thread(target=read, name="context", daemon=True)
        self._context_thread.start()

    def _read_notes(self) -> str:
        try:
            return (self.project_dir / NOTES_FILE).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _guard_loop(self, *texts) -> None:
        """Watch the reply being written; cut it off if it loops (see loopguard.py)."""
        if not self.settings.loop_guard or self._looping:
            return
        for text in texts:
            self._loop.feed(text)
        now = time.monotonic()
        if now - self._loop_checked < 1.0:  # checking every token would be wasteful
            return
        self._loop_checked = now
        repeated = self._loop.check()
        if repeated:
            self._looping = repeated
            self.log.say(f"The model is repeating itself mid-reply; cutting it off: \"{repeated}\"")
            # Not on this thread: it's the SDK's event thread, and interrupt() waits on the server.
            threading.Thread(target=self._interrupt, name="loop-guard", daemon=True).start()

    # --- sandbox helpers ------------------------------------------------

    def _check(self, sandbox: Sandbox, cmd: str, baseline: testguard.TestScan | None = None) -> CheckResult:
        """Run a check, and only count a pass that really tested something: it
        must have run at least one test (if it's cargo test / pytest), and, if
        `baseline` is given, the agent must not have skipped or deleted tests
        since then (see testguard.py)."""
        from .winpc import split_check

        here, on_windows = split_check(cmd)
        self._hold()
        res = sandbox.run(here, self.settings.check_timeout) if here else CheckResult(True, 0, "", 0.0)
        if on_windows is not None and res.passed and not res.infra:
            res = self._on_windows(res, on_windows)
        if res.infra or not res.passed or not self.settings.test_guard:
            return res
        reason = testguard.zero_tests(res.output)
        if reason:
            return CheckResult(False, 1, res.output + testguard.zero_tests_feedback(reason), res.seconds)
        if baseline is not None:
            found = testguard.problems(baseline, testguard.scan(self.project_dir))
            if found:
                return CheckResult(False, 1, res.output + testguard.problems_feedback(found), res.seconds)
        return res

    def _on_windows(self, before: CheckResult, command: str) -> CheckResult:
        """The `windows:` part of a check, run for real on the Windows PC."""
        from .winpc import WindowsPC

        s = self.settings
        if not (s.windows_pc and s.windows_pc_token):
            return CheckResult(False, -1, before.output, before.seconds, infra=(
                "this check has a `windows:` part, but no Windows PC is set up. On the PC run `lich pc --setup` "
                "(as administrator) and `lich pc`, then set the Windows PC address and token on the settings page."))
        self._hold()
        res = WindowsPC(s.windows_pc, s.windows_pc_token).run(self.project_dir, command, s.check_timeout)
        output = (before.output.rstrip() + "\n" if before.output.strip() else "") + f"--- on Windows: {command}\n{res.output}"
        return CheckResult(res.passed, res.exit_code, output, before.seconds + res.seconds, infra=res.infra)

    def _pausable(self) -> consult.Pausable:
        """Consult/review calls give way to you like the agent does (see consult._call)."""
        return consult.Pausable(hold=self._hold, check_stop=self._check_stop,
                                paused=lambda: self.gate is not None and self.gate.paused,
                                expect=lambda model: self.gate.expect(model) if self.gate is not None else None)

    def _record_call(self, entry: dict) -> None:
        """One consultant-or-main-model call for planning, review, a rescue... (stats)."""
        self.log.event("model_call", milestone=self._milestone_n or None, **entry)

    def _takeover_due(self, restarts: int) -> bool:
        s = self.settings
        after = int(s.consult_takeover_after or 0)
        return after > 0 and restarts >= after and consult.uses(s, "takeover")

    def _consultant_agent(self, main_agent):
        """The agent, but running on the consultant model (None without one)."""
        import dataclasses

        who = consult.consultant(self.settings, "takeover")
        if who is None:
            return None
        url, model, timeout = who
        s = dataclasses.replace(main_agent.settings, ollama_url=url, model=model, llm_timeout=timeout)
        return type(main_agent)(s, stream=main_agent.stream)

    def _consult_due(self, worked: float, done: int) -> bool:
        s = self.settings
        every = (s.consult_after_minutes or 0) * 60
        return bool(s.consult_stuck) and every > 0 and done < (s.consult_max or 0) and worked >= every * (done + 1)

    def _consult(self, milestone: Milestone, decision: Decision, check: CheckResult, worked: float, attempt: int) -> str:
        """A milestone is taking too long: a smarter model looks at it with fresh eyes. Returns guidance, or ""."""
        from . import rescue, review

        n = self.contract.index_of(milestone)
        s = self.settings
        who = consult.consultant(s, "stuck")
        self.log.say(f"Milestone {n} has taken {_mins(worked)} without passing: asking "
                     f"{who[1] if who else s.model} for a fresh look (consult {attempt}/{s.consult_max}).")
        self.log.chat({"role": "system", "level": "info", "text":
                       f"{_mins(worked)} on this milestone without a pass: consulting {who[1] if who else s.model}"
                       + (" (a bigger model; it can take a few minutes)" if who else "") + "."}, milestone=n)
        try:
            tree, sources = review.gather_sources(self.project_dir, budget_chars=24_000)
            prompt = rescue.rescue_prompt(
                goal=self.contract.goal, title=milestone.title, instructions=milestone.instructions,
                check=milestone.check, reason=f"no passing check after {_mins(worked)} of work ({decision.reason})",
                details=decision.message if decision.message != decision.reason else "",
                check_output=check.output, tried=list(milestone.notes), notes=self._read_notes(),
                tree=tree, sources=sources)
            self._hold()
            found, model, secs = consult.ask(
                s, lambda url, mdl, timeout: rescue.ask_rescuer(prompt, url, mdl, timeout), log=self.log.say, task="stuck", record=self._record_call, pause=self._pausable())
        except Quit:
            raise
        except Exception as exc:
            self.log.event("consult", n=n, attempt=attempt, error=f"{type(exc).__name__}: {exc}"[:500])
            self.log.say(f"The consult failed ({type(exc).__name__}); carrying on as before.")
            return ""
        self.log.event("consult", n=n, attempt=attempt, model=model, seconds=round(secs),
                       diagnosis=found.diagnosis, guidance=found.guidance, give_up=found.give_up)
        if found.give_up:  # not ours to skip: say so, and let the usual limits ask the user
            text = f"{model} thinks this milestone can't be done as specified:\n{found.diagnosis}"
            self.log.chat({"role": "system", "level": "error", "text": text}, milestone=n)
            self.log.say(text)
            return ""
        advice = f"[Consultant {model}, after {_mins(worked)}] {found.diagnosis}\nWhat to do: {found.guidance}".strip()
        self.log.chat({"role": "system", "level": "info", "text": f"Consulted {model} ({_mins(secs)}):\n{advice}"}, milestone=n)
        return advice

    def _take_files(self) -> dict | None:
        from .tools import take_baseline

        try:
            return take_baseline(self.project_dir)
        except OSError:
            return None

    def _windows_runner(self):
        """The agent's run_windows tool: a command on the Windows PC, or None without one."""
        s = self.settings
        if not (s.windows_pc and s.windows_pc_token):
            return None
        from .winpc import WindowsPC

        def run(command: str, timeout: int):
            self._hold()
            return WindowsPC(s.windows_pc, s.windows_pc_token).run(self.project_dir, command, timeout)
        return run

    def _brief(self, milestone: Milestone) -> str:
        """Code map, handoff and likely files for the start of a conversation (brief.py)."""
        from . import brief

        share = self.settings.brief_share
        if not share:
            return ""
        try:
            text = brief.build(self.project_dir, self.contract, milestone, self.log.read_all(),
                               int(self.settings.max_input_tokens * share))
        except Exception as exc:  # never block a milestone on it
            self.log.say(f"Couldn't build the milestone brief ({type(exc).__name__}: {exc}); starting without it.")
            return ""
        lacks = self._sandbox_lacks(milestone)
        if lacks:
            text = (text + "\n\n" + lacks).strip()
        if text:
            self.log.event("brief", milestone=self.contract.index_of(milestone), chars=len(text), lacks=bool(lacks))
        return text

    def _sandbox_lacks(self, milestone: Milestone) -> str:
        """C/C++: system headers the code includes that the sandbox's compilers can't find."""
        from . import brief
        from .winpc import split_check

        sandbox = getattr(self, "sandbox", None)
        if sandbox is None:
            return ""
        try:
            headers = brief.includes(self.project_dir)
            if not headers:
                return ""
            windows = split_check(milestone.check)[1] is not None or "mingw" in milestone.check or "windows" in milestone.check.lower()
            res = sandbox.run(brief.probe_script(headers, windows), 120, keep=None)
            return brief.missing_note(res.output or "")
        except Exception:
            return ""

    def _prepare(self, sandbox: Sandbox) -> None:
        """Verify the project folder is mounted, then run setup: the contract's
        commands and the project's own .lich-setup.sh. Any failure raises
        SandboxError: no check runs in a sandbox that isn't ready."""
        n = len(self.contract.setup)
        self.log.say(f"Preparing the sandbox: checking the project folder is mounted, then {n} setup command(s)"
                     " and .lich-setup.sh if the project has one.")
        try:
            sandbox.prepare(self.contract.setup)
        finally:
            for entry in sandbox.setup_log:
                self.log.event("setup", **entry)
        self.log.say("Sandbox ready.")

    def _infra(self, exc: Exception) -> None:
        """An infrastructure error: say so plainly. Nothing about the project was judged."""
        self.infra_error = str(exc)
        self._outcome = "sandbox problem"
        self.log.event("infra_error", error=self.infra_error[:3000])
        self.log.say(f"Sandbox problem; the run stopped and no check result was counted:\n{self.infra_error}")
        self.log.chat({"role": "system", "level": "error",
                       "text": f"Sandbox problem (not a project failure): {self.infra_error}"}, milestone=self._milestone_n)

    # --- sharing the computer ----------------------------------------------

    def _start_gate(self, stack: ExitStack) -> None:
        from .usage import gate_for

        said: list[str] = []
        self.gate = gate_for(self.settings, on_change=self._on_pause, on_sample=self._on_sample,
                             log=lambda text: (said.append(text), self.log.say(text)))
        self.pause_off = "" if self.gate is not None else (
            said[0] if said else "Pausing while you use the computer is turned off in settings.")
        self.log.publish("usage", **self.pause_info())
        if self.gate is not None:
            self.gate.start()
            stack.callback(self._close_gate)

    def _close_gate(self) -> None:
        gate, self.gate = self.gate, None
        if gate is not None:
            gate.close()

    def _hold(self) -> None:
        """Wait while the user needs the computer."""
        if self.gate is not None:
            self.gate.wait(self._stop)

    def _paused_seconds(self) -> float:
        return self.gate.paused_total() if self.gate is not None else 0.0

    def _on_pause(self, paused: bool, info: dict) -> None:
        if paused:
            why = "; ".join(info["reasons"]) or "the computer is busy"
            text = (f"Paused: you're using the computer ({why}). "
                    + ("The model was unloaded to free its memory. " if self.settings.pause_unload else "")
                    + f"Carrying on once it's been free for {_mins(self.settings.resume_after)}.")
            self.live.end()  # a reply cut off mid-way is asked again after the pause
            self._loop.reset()
        else:
            text = f"Resumed after {_mins(info.get('paused_for', 0))}: the computer is free again."
        self.log.say(text)
        self.log.event("pause" if paused else "resume", reasons=info.get("reasons", []),
                       seconds=round(info.get("paused_for", 0)))
        self.log.chat({"role": "system", "level": "info", "text": text}, milestone=self._milestone_n)
        self.log.publish("usage", **self.pause_info())

    def _on_sample(self) -> None:
        self.log.publish("usage", **self.pause_info())

    def pause_info(self) -> dict:
        """For the web UI: whether the run is paused for the user, why, and
        what the gate sees (or why it isn't watching)."""
        gate = self.gate
        if gate is None:
            return {"paused": False, "watching": False, "off": getattr(self, "pause_off", "")}
        from .usage import describe

        info = gate.info()
        return {"paused": info["paused"], "reasons": info["reasons"], "since": info["since"], "watching": True,
                "readings": describe(gate.last, gate.model_mb), "error": gate.error,
                "where": self.settings.windows_pc or "this machine"}

    def resume_now(self) -> None:
        if self.gate is not None:
            self.gate.resume_now()

    # --- main loop --------------------------------------------------------

    def _agent(self):
        """(agent, back end context manager, mount point)."""
        from .backends import open_backend
        from .harness import LiteAgent

        s = self.settings
        backend = open_backend(s, self.project_dir, host_path)
        where = {"docker": f"a container from {s.sandbox_image}", "wsl": f"the WSL distro {s.wsl_distro}"
                 + (" (fresh copy)" if s.wsl_base else ""), "local": "this machine (no isolation)"}[s.backend]
        self.log.say(f"Commands run in {where}; the project is at {backend.mount_point} there.")
        return LiteAgent(s), backend, backend.mount_point

    def run(self) -> bool:
        """One run, bracketed by run_start/run_end log records for the Stats tab."""
        self._outcome = ""
        self.log.event("run_start", model=self.settings.model, pending=len(self.contract.pending()))
        ok = False
        try:
            ok = self._run()
            return ok
        finally:
            self.log.event("run_end", outcome=self._outcome or ("finished" if ok else "not finished"),
                           done=len(self.contract.completed()), total=len(self.contract.milestones))

    def _run(self) -> bool:
        s = self.settings
        if not self.contract.pending() and not s.final_review:
            self.log.say("All milestones are already done.")
            return True
        try:
            agent, context, mount = self._agent()
        except (RuntimeError, ValueError) as exc:
            self._infra(SandboxError(str(exc)))
            return False

        with ExitStack() as stack:
            from .awake import held
            stack.enter_context(held())  # Lich on Windows: no sleep mid-run (screen may still turn off)
            self._start_gate(stack)
            try:
                workspace = stack.enter_context(context)
            except Exception as exc:  # image missing, distro broken, docker down...
                self._infra(SandboxError(f"could not start the sandbox: {type(exc).__name__}: {exc}"))
                return False
            sandbox = self.sandbox = Sandbox(workspace, self.project_dir, mount, setup_timeout=s.setup_timeout)
            try:
                self._check_stop()
                self._prepare(sandbox)
                round_n = 0
                while True:
                    for milestone in self.contract.pending():
                        if milestone.status != "pending":  # e.g. skipped meanwhile
                            continue
                        self._check_stop()
                        self._run_milestone(sandbox, agent, milestone)
                    if not s.final_review:
                        break
                    self._check_stop()
                    round_n += 1
                    # The last round only reports, so the review always ends.
                    if not self._final_review(sandbox, round_n, may_add=round_n <= s.review_rounds):
                        break
            except SandboxError as exc:
                self._infra(exc)
                return False
            except Quit:
                self._outcome = "stopped"
                self.log.say("Stopped. Progress is saved; run again to resume.")
                return False
            except KeyboardInterrupt:
                self._outcome = "interrupted"
                self.log.say("Interrupted. Progress is saved; run again to resume.")
                return False
            finally:
                sandbox.close()

        done = len(self.contract.completed())
        total = len(self.contract.milestones)
        self.log.say(f"Finished: {done}/{total} milestones done.")
        report = review.load_report(self.project_dir) if s.final_review else None
        if report is not None and report.get("verdict") not in ("pass", "error"):
            return False  # the final review found something still missing
        return done == total

    # --- final review -----------------------------------------------------

    def _final_review(self, sandbox: Sandbox, round_n: int, may_add: bool) -> bool:
        """Check the finished project as a whole (see review.py). Returns True
        if it found work for the agent (milestones re-opened or added)."""
        s = self.settings
        report = review.new_report(round_n)
        self._milestone_n = 0
        self.log.say(f"=== Final review (round {round_n}): re-running every check, then testing the goal's requirements")
        self.log.chat({"role": "system", "level": "divider", "text": f"Final review, round {round_n}"})
        finished = [(i, m) for i, m in enumerate(self.contract.milestones, 1) if m.status == "done"]
        self._review_chat("start", round=round_n, milestones=len(finished))

        # 1. Regressions: a later milestone may have broken an earlier one.
        for k, (i, m) in enumerate(finished, 1):
            self._check_stop()
            self._review_status(f"Step 1/3: re-running milestone checks ({k}/{len(finished)}): {m.title}")
            res = self._check(sandbox, m.check)
            self.log.chat({"role": "check", "command": m.check, "passed": res.passed, "exit_code": res.exit_code,
                           "text": res.output[-4000:], "decision": "regression check",
                           "reason": f"milestone {i}: {m.title}", "changed": [], "seconds": round(res.seconds, 1)})
            if res.infra:  # the sandbox, not the project: never a regression
                report["environment"].append({"milestone": i, "title": m.title, "kind": "infra", "detail": res.infra})
                continue
            if not res.passed and m.env_changes:
                # It passed during its milestone in a sandbox with these changes
                # outside the project. If this sandbox lacks them, the failure
                # says the environment differs, not that the project regressed.
                gone = env_missing(m.env_changes, sandbox.fingerprint())
                if gone:
                    report["environment"].append({"milestone": i, "title": m.title, "kind": "mismatch", "missing": gone,
                                                  "output": res.output[-2000:]})
                    continue
            if not res.passed:
                report["regressions"].append({"milestone": i, "title": m.title, "output": res.output[-2000:]})
                if may_add:
                    m.status = "pending"
                    m.restarts = 0
                    m.notes.append(review.regression_note(res.output))

        if report["environment"] and not report["regressions"]:
            # Requirement checks would run in the same unreliable environment.
            report["verdict"] = "environment"
            self._finish_review(report, may_add)
            return False
        if report["regressions"]:
            report["verdict"] = "regressions"
            self._finish_review(report, may_add)
            return may_add  # fix those first; requirements get reviewed next round

        # 2. Acceptance. First the whole test suite the way a fresh machine would
        #    run it (Rust/Python, see testguard.py), then one end-to-end command
        #    per requirement of the goal, written by the model.
        requirements = testguard.suite_checks(self.project_dir) if s.test_guard else []
        try:
            tree, sources = review.gather_sources(self.project_dir, int(s.max_input_tokens * 3 * 0.6))
            self._hold()
            prompt = review.review_prompt(self.contract, tree, sources)
            reviewer = consult.pick(s, "review")[1]
            self._review_chat("reviewer", model=reviewer, files=len(sources), consultant=consult.uses(s, "review"))
            state = {"text": "", "started": time.monotonic()}

            def progress(p: dict) -> None:
                self._check_stop()
                state["text"] += p.get("delta") or ""
                so_far = review.requirements_so_far(state["text"])
                waited = _mins(time.monotonic() - state["started"])
                if p["phase"] == "loading":
                    msg = f"Step 2/3: loading {reviewer}... ({waited})"
                elif p["phase"] in ("reading", "waiting") or not so_far:
                    msg = f"Step 2/3: {reviewer} is reading the code... ({waited})"
                else:
                    msg = f"Step 2/3: {reviewer} is writing requirement {len(so_far)}: {so_far[-1]}"
                self._review_status(msg)

            found, who, secs = consult.ask(
                s, lambda url, model, timeout: review.ask_reviewer(prompt, url, model, timeout, on_progress=progress),
                log=self.log.say, task="review", record=self._record_call, pause=self._pausable())
            requirements += found
            self.log.say(f"The review's requirements came from {who} ({_mins(secs)}).")
            self._review_chat("requirements", model=who, seconds=round(secs), found=len(found),
                              suite=len(requirements) - len(found),
                              items=[{"requirement": r["requirement"], "checkable": bool(r["check"])} for r in requirements])
        except Quit:
            raise
        except Exception as exc:  # model down, bad JSON...: report it, still run the suite checks
            report["error"] = f"{type(exc).__name__}: {exc}"[:500]
            self._review_chat("reviewer_failed", error=report["error"][:300],
                              items=[{"requirement": r["requirement"], "checkable": bool(r["check"])} for r in requirements])

        known_checks = {m.check for m in self.contract.milestones}
        for k, req in enumerate(requirements, 1):
            self._check_stop()
            self._review_status(f"Step 3/3: checking requirement {k}/{len(requirements)}: {req['requirement']}")
            entry = {"requirement": req["requirement"], "check": req["check"], "passed": None, "output": ""}
            if req["check"]:
                res = self._check(sandbox, req["check"])
                if res.infra:
                    report["environment"].append({"title": req["requirement"], "kind": "infra", "detail": res.infra})
                    entry["output"] = f"not judged: {res.infra}"
                    report["requirements"].append(entry)
                    continue
                entry["passed"], entry["output"] = res.passed, res.output[-2000:]
                self.log.chat({"role": "check", "command": req["check"], "passed": res.passed, "exit_code": res.exit_code,
                               "text": res.output[-4000:], "decision": "requirement",
                               "reason": req["requirement"], "changed": [], "seconds": round(res.seconds, 1)})
                # Same check already tried as a milestone (e.g. you skipped it): don't add it again.
                if not res.passed and may_add and req["check"] not in known_checks:
                    milestone = review.fix_milestone(req["requirement"], req["check"], res.output)
                    self.contract.milestones.append(milestone)
                    known_checks.add(req["check"])
                    report["added"].append(milestone.title)
            report["requirements"].append(entry)

        failed = [r for r in report["requirements"] if r["passed"] is False]
        report["verdict"] = ("environment" if report["environment"] else "fail" if failed
                             else "error" if report["error"] else "pass")
        self._finish_review(report, may_add)
        return bool(report["added"])

    def _review_chat(self, event: str, **data) -> None:
        """A step of the final review, for its card in the chat (the page builds one card from these)."""
        self.log.chat({"role": "review", "event": event, **data})

    def _review_status(self, text: str) -> None:
        """What the final review is doing right now (the live line under the chat; not saved)."""
        self.review_status = text
        self.log.publish("review_status", text=text)

    def _finish_review(self, report: dict, may_add: bool) -> None:
        self.review_status = ""
        self.log.publish("review_status", text="")
        self.contract.save(self.project_dir)
        review.save_report(self.project_dir, report)
        reqs = report["requirements"]
        passed = sum(r["passed"] is True for r in reqs)
        failed = sum(r["passed"] is False for r in reqs)
        unchecked = sum(r["passed"] is None for r in reqs)
        if report["verdict"] == "error":
            text = f"Final review could not run: {report['error']}"
        elif report["verdict"] == "environment":
            lines = []
            for e in report["environment"]:
                what = f"{e.get('milestone', '')}. {e['title']}".lstrip(". ")
                if e["kind"] == "mismatch":
                    lines.append(f"- {what}: passed during its milestone in a sandbox with changes this one lacks: "
                                 + "; ".join(e["missing"]))
                else:
                    lines.append(f"- {what}: {e['detail']}")
            text = ("Final review: environment problems, not project regressions. These checks can't be judged in "
                    "this sandbox:\n" + "\n".join(lines) + "\nDeclare what the project needs outside its folder in "
                    ".lich-setup.sh (or the plan's setup commands), then run the review again.")
        elif report["verdict"] == "regressions":
            names = ", ".join(f"{r['milestone']}. {r['title']}" for r in report["regressions"])
            text = f"Final review: {len(report['regressions'])} finished milestone(s) are broken again: {names}."
            text += " Re-opened them." if may_add else " (Review rounds used up; left as they are.)"
        else:
            text = f"Final review: {passed}/{len(reqs)} requirements of the goal pass"
            text += f", {unchecked} not checkable by a command." if unchecked else "."
            if report["added"]:
                text += f" Added {len(report['added'])} milestone(s) for the failing ones."
            elif failed:
                text += f" {failed} still fail{'s' if failed == 1 else ''}" + (
                    " (review rounds used up)." if not may_add else " (already tried as milestones).")
        self.log.say(text)
        self._review_chat("result", verdict=report["verdict"], passed=passed, failed=failed, unchecked=unchecked,
                          regressions=[{"milestone": r["milestone"], "title": r["title"]} for r in report["regressions"]],
                          added=list(report["added"]), may_add=may_add, error=report["error"],
                          text=text if report["verdict"] in ("environment", "error") else "")
        self.log.event("review", round=report["round"], verdict=report["verdict"], passed=passed, failed=failed,
                       unchecked=unchecked, regressions=len(report["regressions"]), added=report["added"],
                       error=report["error"])

    def _conversation_for(self, sandbox: Sandbox, agent, collector: TurnCollector, milestone: Milestone, baseline,
                          files: dict | None = None):
        """A fresh conversation with the agent. `files`: the project when the milestone began (diff/revert)."""
        from .harness import LiteConversation
        from .tools import Tools

        s = self.settings
        tools = Tools(self.project_dir, sandbox, sandbox.mount_point,
                      check=lambda: self._check(sandbox, milestone.check, baseline), max_timeout=s.check_timeout,
                      baseline=files, windows=self._windows_runner(), web=getattr(s, "agent_web", False))
        return LiteConversation(agent, tools, callbacks=[collector.on_event], gate=self.gate,
                                max_iteration_per_run=s.iterations_per_turn, mount_point=sandbox.mount_point,
                                inbox=self._take_inbox)

    def _run_milestone(self, sandbox: Sandbox, agent, milestone: Milestone) -> None:
        n = self.contract.index_of(milestone)
        total = len(self.contract.milestones)
        limits = self.settings.limits
        state = MilestoneState(restarts=milestone.restarts)
        handoff = ""
        self.log.say(f"=== Milestone {n}/{total}: {milestone.title}  (check: {milestone.check})")
        self.log.event("milestone_start", n=n, title=milestone.title)
        self._milestone_n = n
        # The tests as they are now: the agent may add tests, not skip or delete these.
        baseline = testguard.scan(self.project_dir)
        files = self._take_files()  # for the agent's diff/revert tools
        notes_at_start = self._read_notes()
        notes_reminded = env_reminded = False
        seen: set = set()  # (action, result) pairs this milestone, across conversations
        worked = 0.0      # seconds of agent + check time on this milestone (pauses excluded)
        consults = 0      # time-based consultant reviews so far
        main_agent = agent
        took_over = False  # the consultant works on this milestone itself (after consult_takeover_after restarts)

        while True:  # one iteration per conversation
            self.log.chat(
                {
                    "role": "system",
                    "level": "divider",
                    "text": f"Milestone {n}/{total}: {milestone.title}"
                    + (f" (fresh conversation, restart {state.restarts})" if state.restarts else ""),
                },
                milestone=n,
            )
            if not took_over and self._takeover_due(state.restarts):
                agent = self._consultant_agent(main_agent) or agent
                took_over = agent is not main_agent
                if took_over:
                    who = agent.settings.model
                    self.log.event("takeover", n=n, model=who, restarts=state.restarts)
                    self.log.say(f"Milestone {n} restarted {state.restarts} times: {who} (the consultant) works on it now.")
                    self.log.chat({"role": "supervisor_note", "kind": "takeover", "model": who, "text":
                                   f"{state.restarts} restarts on this milestone: handing it to {who}, the bigger "
                                   "consultant model, until it passes. It's slower, so turns take longer."}, milestone=n)
            collector = TurnCollector(on_activity=self._activity)
            collector.seen = seen
            conversation = self._conversation_for(sandbox, agent, collector, milestone, baseline, files)
            self._conversation = conversation
            notes = self._read_notes() if self.settings.notes else None  # fresh each conversation
            message = milestone_prompt(self.contract, milestone, handoff, notes=notes, where=sandbox.mount_point,
                                       tree=progress.file_tree(self.project_dir, limit=60),
                                       brief=self._brief(milestone))
            try:
                while True:  # one iteration per turn
                    before = progress.snapshot(self.project_dir)
                    tokens_before = _token_usage(conversation)
                    started, paused_before = time.monotonic(), self._paused_seconds()
                    collector.reset()
                    self._loop.reset()
                    self._looping = ""
                    self._live_turn = dict(milestone=n, started=started, paused_before=paused_before,
                                           tokens_before=tokens_before, collector=collector, conversation=conversation)
                    conversation.send_message(message)
                    exception = ""
                    try:
                        conversation.run()
                    except KeyboardInterrupt:
                        raise
                    except Exception as exc:
                        exception = f"{type(exc).__name__}: {exc}"
                    collector.wait_until_quiet()
                    self.live.end()
                    self._check_stop()
                    status = _status_of(conversation)
                    changed = progress.changed_files(before, progress.snapshot(self.project_dir))
                    report = collector.report(status, exception, changed_files=len(changed))
                    if self._looping:
                        report.end, report.error = TurnEnd.LOOPING, self._looping
                        self.log.chat({"role": "system", "level": "error", "text":
                                       f"Cut the agent off: it kept repeating itself while thinking.\nRepeated: \"{self._looping}\""},
                                      milestone=n)
                    # Time paused for the user isn't working time.
                    agent_seconds = time.monotonic() - started - (self._paused_seconds() - paused_before)
                    tokens = _token_usage(conversation)
                    report.tokens = max(0, tokens["prompt"] + tokens["completion"]
                                        - tokens_before["prompt"] - tokens_before["completion"])
                    check_started, paused_before = time.monotonic(), self._paused_seconds()
                    check = self._check(sandbox, milestone.check, baseline)
                    check_seconds = time.monotonic() - check_started - (self._paused_seconds() - paused_before)
                    if check.infra:  # the sandbox broke: that's not the agent's failure to judge
                        raise SandboxError(f"while checking milestone {n} ({milestone.title}): {check.infra}")
                    decision = decide(report, check, milestone.check, state, limits)
                    drift = sandbox.drift() if decision.action == Action.DONE else []
                    reminder = completion_reminder(
                        decision,
                        notes=self.settings.notes and not notes_reminded and self._read_notes() == notes_at_start,
                        drift=[] if env_reminded else drift,
                    )
                    if reminder is not None:
                        notes_reminded = notes_reminded or self.settings.notes
                        env_reminded = env_reminded or bool(drift)
                        decision = reminder
                    self.log.chat(
                        {
                            "role": "check",
                            "command": milestone.check,
                            "passed": check.passed,
                            "exit_code": check.exit_code,
                            "text": check.output[-4000:],
                            "decision": decision.action.value,
                            "reason": decision.reason,
                            "changed": changed[:50],
                            "seconds": round(check.seconds, 1),
                        },
                        milestone=n,
                    )

                    self._live_turn = None
                    self.log.event(
                        "turn",
                        milestone=n,
                        end=report.end.value,
                        actions=report.actions,
                        tools=collector.tool_counts,
                        changed=changed[:50],
                        check_passed=check.passed,
                        check_exit=check.exit_code,
                        check_output=check.output[-3000:],
                        decision=decision.action.value,
                        reason=decision.reason,
                        agent_text=report.agent_text[:2000],
                        error=report.error,
                        duration=round(agent_seconds, 1),
                        check_seconds=round(check_seconds, 1),
                        repeated=report.repeated_actions,
                        repeats=report.repeat_examples[:6],
                        no_progress_turns=state.no_progress_turns,
                        tokens_since_progress=state.tokens_since_progress,
                        prompt_tokens=max(0, tokens["prompt"] - tokens_before["prompt"]),
                        completion_tokens=max(0, tokens["completion"] - tokens_before["completion"]),
                        context_tokens=tokens["context"],
                    )
                    self.log.say(
                        f"turn ended: {report.end.value}, {report.actions} actions, "
                        f"{len(changed)} files changed, check {'PASSED' if check.passed else 'failed'} "
                        f"-> {decision.action.value.upper()}: {decision.reason}"
                    )

                    if decision.action == Action.DONE:
                        milestone.status = DONE
                        milestone.restarts = state.restarts
                        # What this pass relied on outside the project folder, so a
                        # later review in a fresh sandbox can tell "environment
                        # differs" from "project regressed".
                        milestone.env_changes = drift[:30]
                        self.contract.save(self.project_dir)
                        self.log.say(f"Milestone {n} done.")
                        return
                    # Stop pressed while the check ran (it can take minutes):
                    # don't start another turn or ask the human first.
                    if decision.action == Action.RESTART:
                        milestone.restarts = state.restarts
                        self.contract.save(self.project_dir)
                    self._check_stop()
                    worked += agent_seconds + check_seconds
                    if decision.action in (Action.NUDGE, Action.RESTART) and self._consult_due(worked, consults):
                        consults += 1
                        advice = self._consult(milestone, decision, check, worked, consults)
                        if advice:
                            milestone.notes.append(advice)
                            self.contract.save(self.project_dir)
                            state.new_conversation()
                            handoff = handoff_note("a consultant reviewed the work and gave new guidance (in the milestone "
                                                   "notes)", progress.file_tree(self.project_dir), milestone.check, check.output)
                            self.log.say(f"Continuing milestone {n} in a fresh conversation with the consultant's advice.")
                            break
                    if decision.action == Action.NUDGE:
                        message = decision.message
                        continue
                    if decision.action == Action.RESTART:
                        milestone.restarts = state.restarts
                        self.contract.save(self.project_dir)
                        handoff = handoff_note(
                            decision.reason, progress.file_tree(self.project_dir), milestone.check, check.output
                        )
                        self.log.say(f"Restarting milestone {n} in a fresh conversation (restart {state.restarts}).")
                        break
                    # ESCALATE
                    if self._escalate(milestone, decision, check, state):
                        return  # skipped
                    handoff = handoff_note(
                        "the user stepped in", progress.file_tree(self.project_dir), milestone.check, check.output
                    )
                    break
            finally:
                self._conversation = None
                self._live_turn = None
                try:
                    conversation.close()
                except Exception:
                    pass

    def _escalate(self, milestone: Milestone, decision: Decision, check: CheckResult, state: MilestoneState) -> bool:
        """Ask the human (or apply the unattended policy). Returns True if the
        milestone was skipped, False to retry it; raises Quit to stop."""
        mode = self.on_escalate if isinstance(self.on_escalate, str) else "custom"
        self.log.event(
            "escalate",
            title=milestone.title,
            reason=decision.reason,
            detail=decision.message,
            check_output=check.output[-2000:],
            mode=mode,
        )
        if mode == "skip":
            self.log.say(f"Agent can't finish '{milestone.title}' ({decision.reason}). Skipping it (ON_ESCALATE=skip).")
            action, text = "skip", ""
        elif mode == "auto":
            action, text = "auto", ""
        elif mode == "stop":
            self.log.say(
                f"Agent needs help with '{milestone.title}': {decision.reason}\n"
                f"Last check output:\n{check.output[-1500:]}\n"
                "Stopping. To continue: add a hint to this milestone's \"notes\" in "
                ".lich/contract.json and start again, or use the web UI / interactive mode."
            )
            action, text = "stop", ""
        elif mode == "custom":
            action, text = self.on_escalate(milestone, decision, check)
        else:
            action, text = self._ask_terminal(milestone, decision, check)

        if action == "auto":  # nobody answered: work it out ourselves
            action, text = self._auto_resolve(milestone, decision, check, state)
        if action == "stop":
            raise Quit()
        if action == "skip":
            milestone.status = SKIPPED
            self.contract.save(self.project_dir)
            self.log.event("skip", title=milestone.title)
            return True
        # guidance
        milestone.notes.append(text)
        state.restarts = 0  # fresh budget after human guidance
        state.questions = 0
        state.new_conversation()
        state.human_stepped_in()
        milestone.restarts = 0
        self.contract.save(self.project_dir)
        self.log.event("guidance", title=milestone.title, note=text)
        self.log.say(f"Retrying '{milestone.title}' with your guidance.")
        return False

    def _auto_resolve(self, milestone: Milestone, decision: Decision, check: CheckResult,
                      state: MilestoneState) -> tuple[str, str]:
        """Stand in for an absent user: a fresh diagnosis as guidance, or skip
        the milestone once the attempts are used up (or it can't be done)."""
        from . import rescue, review

        n = self.contract.index_of(milestone)
        limit = self.settings.auto_resolve_attempts
        if state.auto_resolves >= limit:
            msg = (f"Nobody answered and {limit} automatic fix attempt(s) didn't get '{milestone.title}' to pass. "
                   "Skipping it so the run can go on; you can re-open it later.")
            self.log.say(msg)
            self.log.event("auto_resolve", title=milestone.title, outcome="skip", reason="attempts used up")
            self.log.chat({"role": "system", "level": "error", "text": msg}, milestone=n)
            return "skip", ""
        state.auto_resolves += 1
        attempt = f"{state.auto_resolves}/{limit}"
        self.log.say(f"Nobody answered: diagnosing '{milestone.title}' automatically (attempt {attempt}).")
        try:
            tree, sources = review.gather_sources(self.project_dir, budget_chars=16_000)
            self._hold()
            prompt = rescue.rescue_prompt(
                goal=self.contract.goal, title=milestone.title, instructions=milestone.instructions,
                check=milestone.check, reason=decision.reason,
                details=decision.message if decision.message != decision.reason else "",
                check_output=check.output, tried=list(milestone.notes), notes=self._read_notes(),
                tree=tree, sources=sources)
            found, who, secs = consult.ask(
                self.settings, lambda url, model, timeout: rescue.ask_rescuer(prompt, url, model, timeout), log=self.log.say,
                task="rescue", record=self._record_call, pause=self._pausable())
            self.log.say(f"Diagnosis by {who} ({_mins(secs)}).")
        except Quit:
            raise
        except Exception as exc:  # the model is down or answered nonsense: still don't sit idle
            self.log.event("auto_resolve", title=milestone.title, outcome="fallback", error=f"{type(exc).__name__}: {exc}")
            found = rescue.Rescue(
                diagnosis=f"(automatic diagnosis failed: {type(exc).__name__})",
                guidance="Start over from the evidence. Run the check once, read its output to the end, and fix the "
                         "first real error it names. Don't repeat what you already tried; if an approach failed twice, "
                         "take a different one.")
        if found.give_up:
            msg = f"Automatic diagnosis: '{milestone.title}' can't be done as specified, skipping it.\n{found.diagnosis}"
            self.log.say(msg)
            self.log.event("auto_resolve", title=milestone.title, outcome="give_up", diagnosis=found.diagnosis)
            self.log.chat({"role": "system", "level": "error", "text": msg}, milestone=n)
            return "skip", ""
        text = (f"[Automatic diagnosis {attempt}; the user was away] {found.diagnosis}\n"
                f"What to do: {found.guidance}").strip()
        self.log.event("auto_resolve", title=milestone.title, outcome="guidance", attempt=state.auto_resolves,
                       diagnosis=found.diagnosis, guidance=found.guidance)
        self.log.chat({"role": "system", "level": "info",
                       "text": f"Nobody answered, so the supervisor diagnosed it (attempt {attempt}):\n{text}"}, milestone=n)
        return "guidance", text

    def _ask_terminal(self, milestone: Milestone, decision: Decision, check: CheckResult) -> tuple[str, str]:
        print("\n" + "=" * 70 + f"\nThe agent needs help with: {milestone.title}\nReason: {decision.reason}\n")
        if decision.message and decision.message != decision.reason:
            print(f"Agent said:\n{decision.message[-1500:]}\n")
        print(f"Last check output (`{milestone.check}`):\n{check.output[-1500:]}\n")
        print(
            "Type guidance for the agent and press Enter to retry with it,\n"
            "  's' to skip this milestone, or 'q' to quit (progress is saved)."
        )
        while True:
            answer = input("> ").strip()
            if answer.lower() == "q":
                return "stop", ""
            if answer.lower() == "s":
                return "skip", ""
            if answer:
                return "guidance", answer


NOTES_REMINDER = (
    f"update `{NOTES_FILE}` (create it if it doesn't exist) so the next milestone starts with what you know: "
    "files and what each does, decisions and why, how to build, run and test, known problems. Keep it short."
)


def env_reminder(drift: list[str]) -> str:
    listed = "\n".join(f"  - {d}" for d in drift[:15])
    return (
        "this sandbox has changes outside the project folder that a fresh sandbox won't have:\n"
        f"{listed}\n  The final review and any resumed run start from a fresh sandbox, so a check that needs "
        "these would fail there. If the project or its checks need them, put the commands that create them in "
        "`.lich-setup.sh` (it runs in every fresh sandbox); otherwise make the project work without them."
    )


def completion_reminder(decision: Decision, notes: bool, drift: list[str]) -> Decision | None:
    """A passing milestone gets one extra turn, at most, to (a) update the
    project notes if it didn't, and (b) declare sandbox changes outside the
    project folder it may depend on. One combined message, once per milestone:
    neither ever blocks a milestone."""
    if decision.action != Action.DONE or not (notes or drift):
        return None
    asks = ([NOTES_REMINDER] if notes else []) + ([env_reminder(drift)] if drift else [])
    body = "\n".join(f"{i}. {a[0].upper()}{a[1:]}" for i, a in enumerate(asks, 1)) if len(asks) > 1 else asks[0][0].upper() + asks[0][1:]
    reason = " and ".join((["notes not updated"] if notes else []) + (["sandbox changed outside the project"] if drift else []))
    return Decision(Action.NUDGE, f"check passes; asked the agent to finish up ({reason})",
                    f"The check passes. Before you finish:\n{body}\nThen call finish.")


def _mins(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _token_usage(conversation) -> dict:
    """Cumulative LLM tokens of this conversation so far, and `context`: how
    full the agent's context is (its latest call's prompt + reply)."""
    try:
        return conversation.token_usage()
    except Exception:
        return {"prompt": 0, "completion": 0, "context": 0}


def _status_of(conversation) -> str:
    try:
        status = conversation.state.execution_status
    except Exception:
        return ""
    return str(getattr(status, "value", status))
