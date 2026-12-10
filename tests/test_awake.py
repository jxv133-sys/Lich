from lich.awake import PULSE_EVERY, Keeper, held


def make():
    t = [1000.0]
    pulses = []
    k = Keeper(linger=600, clock=lambda: t[0], do_pulse=lambda: pulses.append(t[0]))
    return k, t, pulses


def test_idle_pc_is_left_alone():
    k, t, pulses = make()
    assert not k.tick({"models": {}})
    assert pulses == [] and k.why == ""


def test_loaded_model_keeps_it_awake_with_spaced_pulses():
    k, t, pulses = make()
    assert k.tick({"models": {"qwen": 9000}})
    t[0] += 2
    k.tick({"models": {"qwen": 9000}})
    t[0] += PULSE_EVERY
    k.tick({"models": {"qwen": 9000}})
    assert len(pulses) == 2 and "qwen" in k.why


def test_recent_lich_use_lingers_then_lets_go():
    k, t, pulses = make()
    k.touch()
    assert k.tick({})
    t[0] += 601
    assert not k.tick({})


def test_held_is_harmless_off_windows():
    with held():
        pass
