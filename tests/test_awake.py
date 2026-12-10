import time

from lich.awake import Hold, Keeper, held


class FakeHold:
    def __init__(self):
        self.calls = []

    def set(self, on):
        self.calls.append(on)


def make(linger=1800):
    t = [1000.0]
    hold = FakeHold()
    return Keeper(linger=linger, clock=lambda: t[0], hold=hold), t, hold


def test_idle_pc_is_left_alone():
    k, t, hold = make()
    assert not k.tick({"models": {}})
    assert hold.calls == [False] and k.why == ""


def test_loaded_model_holds_and_lingers_after_unload():
    k, t, hold = make()
    assert k.tick({"models": {"qwen": 9000}}) and "qwen" in k.why
    t[0] += 600
    assert k.tick({"models": {"qwen": 9000}})
    t[0] += 1
    assert k.tick({"models": {}})          # just unloaded: keep the PC up
    t[0] += 1798
    assert k.tick({"models": {}})
    t[0] += 2
    assert not k.tick({"models": {}})      # 30 min after the model unloaded
    assert hold.calls[-1] is False


def test_lich_use_lingers_then_lets_go():
    k, t, hold = make()
    k.touch()
    assert k.tick({})
    t[0] += 1801
    assert not k.tick({})


def test_hold_requests_continuously_from_one_thread():
    seen = []
    h = Hold(set_state=lambda on: seen.append(on))
    h.set(True)
    h.set(True)
    for _ in range(100):
        if seen:
            break
        time.sleep(0.01)
    h.set(False)
    for _ in range(100):
        if len(seen) == 2:
            break
        time.sleep(0.01)
    assert seen == [True, False]


def test_held_is_harmless_off_windows():
    with held():
        pass
