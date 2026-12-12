"""Pausing while the user needs the computer: the rules, the gate's timing,
and how the agent loop waits and redoes a reply cut off by a pause."""

import threading

from lich.config import Settings
from lich.usage import Meter, UsageGate, busy_reasons, gate_for
from test_harness import Script, call, convo, proj  # noqa: F401  (fixture)

GB = 1024


def sample(**kw):
    base = {"vram_total_mb": 12 * GB, "vram_used_mb": 11 * GB, "ollama_vram_mb": 10 * GB,
            "ram_total_mb": 32 * GB, "ram_free_mb": 16 * GB, "ollama_ram_mb": 0, "cpu_percent": 20,
            "idle_seconds": 5, "models": {"qwen-abl:latest": 10 * GB}}
    return {**base, **kw}


def test_ollama_itself_never_counts_as_busy():
    s = Settings()
    assert busy_reasons(sample(), s, 10 * GB) == []                       # model + desktop: fine
    assert busy_reasons(sample(cpu_percent=100), s, 10 * GB) == []       # CPU is off by default


def test_a_game_taking_vram_pauses_until_the_model_fits_again():
    s = Settings()
    game = sample(vram_used_mb=12 * GB, ollama_vram_mb=6 * GB)  # spilling: the game holds 6 GB
    assert busy_reasons(game, s, 10 * GB) == ["other programs use 6.0 GB of VRAM"]
    unloaded = sample(vram_used_mb=6 * GB, ollama_vram_mb=0, models={})
    assert busy_reasons(unloaded, s, 10 * GB)                              # still no room for 10 GB
    assert busy_reasons(sample(vram_used_mb=1 * GB, ollama_vram_mb=0, models={}), s, 10 * GB) == []
    big_gpu = sample(vram_total_mb=48 * GB, vram_used_mb=6 * GB, ollama_vram_mb=0, models={})
    assert busy_reasons(big_gpu, s, 10 * GB) == []                         # enough free for both


def test_ram_and_cpu_only_count_while_the_user_is_at_the_computer():
    s = Settings(); s.pause_cpu_percent = 90
    tight = sample(ram_free_mb=800, cpu_percent=97)
    assert busy_reasons(tight, s, 10 * GB) == ["only 0.8 GB of RAM free", "CPU at 97%"]
    assert busy_reasons({**tight, "idle_seconds": 3600}, s, 10 * GB) == []   # away: the agent may use it all
    assert busy_reasons({**tight, "ollama_ram_mb": 4 * GB, "cpu_percent": 10}, s, 10 * GB) == []  # Ollama's own RAM


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_gate_pauses_after_a_while_unloads_and_resumes_when_free():
    s = Settings(); s.pause_after, s.resume_after = 10, 60
    clock, now, changes, unloads = Clock(), {"s": sample()}, [], []
    gate = UsageGate(s, lambda: now["s"], on_change=lambda p, info: changes.append((p, info)),
                     unload=lambda: unloads.append(1), clock=clock)
    gate.check_now()
    assert gate.model_mb == 10 * GB                                        # learned while loaded
    now["s"] = sample(vram_used_mb=12 * GB, ollama_vram_mb=6 * GB)
    gate.check_now(); clock.t = 5; gate.check_now()
    assert not gate.paused                                                 # a short spike doesn't count
    clock.t = 11; gate.check_now()
    assert gate.paused and unloads == [1] and changes[-1][0] is True
    assert "6.0 GB of VRAM" in changes[-1][1]["reasons"][0]
    now["s"] = sample(vram_used_mb=1 * GB, ollama_vram_mb=0, models={})   # game closed
    clock.t = 20; gate.check_now(); clock.t = 70; gate.check_now()
    assert gate.paused                                                     # free for 50 s only
    clock.t = 81; gate.check_now()
    assert not gate.paused and changes[-1][0] is False


def test_resume_now_holds_until_the_machine_is_free_once():
    s = Settings(); s.pause_after = 0
    clock, now = Clock(), {"s": sample(vram_used_mb=12 * GB, ollama_vram_mb=6 * GB)}
    gate = UsageGate(s, lambda: now["s"], clock=clock)
    gate.check_now()
    assert gate.paused
    gate.resume_now(); clock.t = 100; gate.check_now()
    assert not gate.paused                                                 # the user said go on
    now["s"] = sample(); gate.check_now()                                  # free once...
    now["s"] = sample(vram_used_mb=12 * GB, ollama_vram_mb=6 * GB); gate.check_now()
    assert gate.paused                                                     # ...then it watches again


def test_measuring_errors_never_hold_the_agent():
    s = Settings(); s.pause_after = 0
    state = {"fail": False}

    def measure():
        if state["fail"]:
            raise OSError("probe down")
        return sample(vram_used_mb=12 * GB, ollama_vram_mb=6 * GB)

    gate = UsageGate(s, measure)
    gate.check_now(); assert gate.paused
    state["fail"] = True; gate.check_now()
    assert not gate.paused and "probe down" in gate.error


def test_gate_only_measures_the_machine_ollama_runs_on():
    s = Settings(); said = []
    s.ollama_url = "http://192.168.50.95:11434"
    assert gate_for(s, log=said.append) is None and "lich pc" in said[0]
    s.windows_pc = "http://192.168.50.95:8766"
    assert gate_for(s) is not None
    s.windows_pc, s.ollama_url = "", "http://localhost:11434"
    assert gate_for(s) is not None
    s.pause_on_user = False
    assert gate_for(s) is None


def test_meter_reads_this_machine():
    first = Meter("http://127.0.0.1:9").sample()  # no Ollama there: just skipped
    assert first["ram_total_mb"] > 0 and 0 < first["ram_free_mb"] <= first["ram_total_mb"]


# --- the agent loop --------------------------------------------------------------------

class FakeGate:
    def __init__(self):
        self.ev = threading.Event()
        self.waits = 0

    @property
    def paused(self):
        return self.ev.is_set()

    def wait(self, stop=None):
        self.waits += 1
        self.ev.clear()  # "the user went away"
        return 0.0


def test_a_reply_cut_off_by_a_pause_is_asked_again(proj):  # noqa: F811
    gate = FakeGate()
    script = Script(("Writing a long answer", [call("run", command="echo hi")]),
                    ("", [call("run", command="echo hi")]),
                    ("Done.", [call("finish", summary="ok")]))
    orig = script.__call__

    def stream(url, payload, timeout):
        for i, chunk in enumerate(orig(url, payload, timeout)):
            if len(script.payloads) == 1 and i == 0:
                gate.ev.set()  # the user starts a game mid-reply
            yield chunk

    conv, events, _ = convo(proj, stream, gate=gate)
    conv.send_message("x"); conv.run()
    assert conv.state.execution_status == "finished"
    assert len(script.payloads) == 3 and gate.waits >= 3
    # The cut-off reply left nothing behind: no message, no tool call from it.
    assert not any(m.get("content") == "Writing a long answer" for m in conv.messages)
    assert sum(type(e).__name__ == "ObservationEvent" for e in events) == 1


def test_stop_while_paused_ends_the_turn(proj):  # noqa: F811
    holder = {}

    class StopGate(FakeGate):
        def wait(self, stop=None):
            self.waits += 1
            if self.waits == 2:  # before the tool call
                holder["c"].interrupt()
            return 0.0

    conv, events, _ = convo(proj, Script(("", [call("run", command="echo 1"), call("run", command="echo 2")])),
                            gate=StopGate())
    holder["c"] = conv
    conv.send_message("x"); conv.run()
    assert conv.state.execution_status == "paused"
    assert not any(type(e).__name__ == "ObservationEvent" for e in events)
    assert [m["content"] for m in conv.messages if m["role"] == "tool"] == ["(not run: the run was stopped)"] * 2


def test_this_machines_own_address_counts_as_local():
    import socket

    from lich.usage import _own_addresses, is_local

    assert is_local("http://localhost:11434") and is_local(f"http://{socket.gethostname()}:11434")
    lan = sorted(a for a in _own_addresses() if a[0].isdigit() and not a.startswith("127.") and a != "0.0.0.0")
    if lan:
        assert is_local(f"http://{lan[0]}:11434")
    assert not is_local("http://192.0.2.77:11434")


TYPEPERF = '''
"(PDH-CSV 4.0)","\\\\PC\\GPU Engine(pid_1200_luid_0x0_0x1_phys_0_eng_0_engtype_3D)\\Utilization Percentage","\\\\PC\\GPU Engine(pid_4400_luid_0x0_0x1_phys_0_eng_0_engtype_3D)\\Utilization Percentage","\\\\PC\\GPU Engine(pid_900_luid_0x0_0x1_phys_0_eng_0_engtype_3D)\\Utilization Percentage"
"12/09/2026 21:00:00.100","0.000000","0.000000","0.000000"
"12/09/2026 21:00:01.100","4.500000","71.250000","0.000000"
The command completed successfully.
'''


def test_gpu_3d_engine_counts_games_but_not_the_desktop():
    from lich.usage import parse_gpu3d

    assert parse_gpu3d(TYPEPERF, skip_pids={1200}) == 71.2         # dwm (1200) left out; the game (4400) counts
    assert parse_gpu3d(TYPEPERF, skip_pids=set()) == 75.8
    assert parse_gpu3d("Error: no such counter", set()) is None
    # what typeperf really prints last: a comma that isn't a data row
    assert parse_gpu3d(TYPEPERF + "Exiting, please wait...\n", skip_pids={1200}) == 71.2
    head = TYPEPERF.strip().splitlines()[0]
    assert parse_gpu3d(head + "\nExiting, please wait...\n", set()) is None


def test_a_busy_gpu_pauses_even_when_vram_looks_fine():
    s = Settings()
    gaming = sample(gpu3d_percent=85)                                # VRAM says nothing (card simply full)
    assert busy_reasons(gaming, s, 10 * GB) == ["a game or 3D app keeps the GPU 85% busy"]
    assert busy_reasons(sample(gpu3d_percent=12), s, 10 * GB) == []  # a video or the desktop: fine


def test_readings_are_described_and_reported_each_sample():
    from lich.usage import describe

    text = describe(sample(gpu3d_percent=7), 10 * GB)
    assert "GPU 3D 7%" in text and "others 1.0" in text and "last input 5 s ago" in text and "model needs 10.0 GB" in text
    seen = []
    gate = UsageGate(Settings(), lambda: sample(), on_sample=lambda: seen.append(1))
    gate.check_now(); gate.check_now()
    assert seen == [1, 1]


def test_pc_check_prints_what_the_pause_sees():
    from lich import winpc

    out = []
    winpc.check(Settings(), "http://127.0.0.1:9", say=out.append, rounds=1)
    assert "free" in out[-1] or "BUSY" in out[-1]


def test_ollama_model_runner_is_not_a_game():
    from lich.usage import NOT_GAMES

    assert {"llama-server.exe", "ollama_llama_server.exe", "ollama.exe", "dwm.exe"} <= NOT_GAMES


def test_a_model_lich_is_loading_is_not_a_game():
    s = Settings(); s.pause_after = 0
    s.model = "small"
    clock = Clock()
    # the big consultant is loading: VRAM and RAM fill up, Ollama doesn't list it yet
    loading = sample(vram_used_mb=23 * GB, ollama_vram_mb=0, models={}, ram_free_mb=500)
    now = {"s": sample(vram_used_mb=1 * GB, ollama_vram_mb=0, models={})}
    gate = UsageGate(s, lambda: now["s"], clock=clock)
    gate.check_now()
    gate.expect("big")
    now["s"] = loading
    clock.t = 30; gate.check_now(); clock.t = 60; gate.check_now()
    assert not gate.paused
    # loaded and listed: after a short settle, memory counts again
    now["s"] = sample(vram_used_mb=23 * GB, ollama_vram_mb=22 * GB, models={"big": 22 * GB})
    clock.t = 90; gate.check_now(); clock.t = 200; gate.check_now()
    assert not gate.paused and "big" not in gate._expecting
    # without the heads-up the same loading numbers pause it
    gate2 = UsageGate(s, lambda: loading, clock=Clock())
    gate2.check_now()
    assert gate2.paused
