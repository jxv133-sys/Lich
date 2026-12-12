from types import SimpleNamespace

from lich import consult
from lich.config import Settings


def settings(**kw):
    s = Settings()
    s.ollama_url, s.model = "http://gpu:11434", "small"
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_no_consultant_means_the_main_model():
    calls = []
    out, who, _ = consult.ask(settings(), lambda u, m, t: calls.append((u, m, t)) or "ok")
    assert out == "ok" and who == "small" and calls == [("http://gpu:11434", "small", 900)]
    assert consult.consultant(settings(consult_model=None)) is None  # "" in TOML reads as None


def test_consultant_answers_with_its_own_url_and_timeout():
    calls = []
    s = settings(consult_model="big", consult_url="http://ram-box:11434", consult_timeout=3000)
    out, who, _ = consult.ask(s, lambda u, m, t: calls.append((u, m, t)) or "smart")
    assert (out, who) == ("smart", "big") and calls == [("http://ram-box:11434", "big", 3000)]
    assert consult.consultant(settings(consult_model="big"))[0] == "http://gpu:11434"


def test_falls_back_to_the_main_model_when_the_consultant_fails():
    said = []

    def fn(url, model, timeout):
        if model == "big":
            raise TimeoutError("too slow")
        return "fallback"

    out, who, _ = consult.ask(settings(consult_model="big"), fn, log=said.append)
    assert (out, who) == ("fallback", "small") and "too slow" in said[0]


def test_consult_is_due_by_time_and_capped():
    from lich.runner import Supervisor

    sup = SimpleNamespace(settings=settings(consult_after_minutes=30, consult_max=2))
    due = lambda worked, done: Supervisor._consult_due(sup, worked, done)  # noqa: E731
    assert not due(29 * 60, 0) and due(30 * 60, 0)
    assert not due(45 * 60, 1) and due(60 * 60, 1)
    assert not due(10 * 3600, 2)
    sup.settings.consult_after_minutes = 0
    assert not due(10 * 3600, 0)


def test_tasks_can_be_switched_off():
    from lich import consult
    from lich.config import Settings

    s = Settings(model="small", consult_model="big", consult_goal=False, consult_plan=True)
    assert consult.pick(s, "plan")[1] == "big"
    assert consult.pick(s, "goal")[1] == "small"
    seen = []
    out, who, _ = consult.ask(s, lambda url, model, timeout: seen.append(model) or "ok", task="goal")
    assert (out, who, seen) == ("ok", "small", ["small"])
    s.consult_goal = True
    assert consult.ask(s, lambda url, model, timeout: model, task="goal")[0] == "big"
    # every task has a setting with a default
    for key in consult.TASKS.values():
        assert isinstance(getattr(Settings(), key), bool)
    # no consultant at all: everything goes to the main model
    assert consult.pick(Settings(model="small"), "plan")[1] == "small"


def test_every_call_is_recorded():
    from lich import consult
    from lich.config import Settings

    s = Settings(model="small", consult_model="big")
    seen = []

    def fn(url, model, timeout):
        if model == "big":
            raise RuntimeError("out of memory")
        return "ok"

    consult.ask(s, fn, task="review", record=seen.append)
    assert [(e["model"], e["ok"], e.get("fell_back", False)) for e in seen] == [("big", False, False), ("small", True, True)]
    assert all(e["task"] == "review" for e in seen)


def test_a_pause_cancels_the_call_and_asks_again_without_falling_back():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from lich import consult
    from lich.config import Settings
    from lich.planner import _post_json

    calls = []
    release = threading.Event()

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.headers.get("Content-Length"))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200); self.end_headers()
            if len(calls) == 1:
                release.wait(5)  # the first call "thinks" until the client goes away
                return
            self.wfile.write(b'{"message":{"content":"answer"},"done":true}\n')

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    s = Settings(model="small", consult_model="big", consult_url=url, ollama_url=url)

    paused = {"on": False}
    events = []

    def hold():
        if paused["on"]:
            events.append("waited")
            paused["on"] = False  # you stopped playing

    def pause_soon():
        import time
        time.sleep(0.6)
        paused["on"] = True

    threading.Thread(target=pause_soon, daemon=True).start()
    pause = consult.Pausable(hold=hold, paused=lambda: paused["on"], check_stop=lambda: None)
    out, who, _ = consult.ask(s, lambda u, m, t: _post_json(u + "/api/chat", {"model": m}, t)["message"]["content"],
                              task="review", pause=pause)
    release.set(); srv.shutdown()
    assert (out, who) == ("answer", "big")      # asked the consultant again, no fallback to "small"
    assert events == ["waited"] and len(calls) == 2


def test_pausing_unloads_the_consultant_too(monkeypatch):
    from lich import usage
    from lich.config import Settings

    gone = []
    monkeypatch.setattr(usage, "unload_model", lambda url, model: gone.append((url, model)))
    usage.unload_models(Settings(model="small", ollama_url="http://a", consult_model="big", consult_url="http://b"))
    assert gone == [("http://a", "small"), ("http://b", "big")]
    gone.clear()
    usage.unload_models(Settings(model="small", ollama_url="http://a"))
    assert gone == [("http://a", "small")]


def test_consultant_takes_over_after_two_restarts(tmp_path):
    from lich.config import Settings
    from lich.contract import Contract
    from lich.harness import LiteAgent
    from lich.log import RunLog
    from lich.runner import Supervisor

    c = Contract.from_dict({"goal": "g", "milestones": [{"title": "A", "check": "true"}]})
    c.save(tmp_path)
    s = Settings(model="small", ollama_url="http://a", consult_model="big", consult_url="http://b")
    sup = Supervisor(s, tmp_path, c, RunLog(tmp_path, echo=False))
    assert not sup._takeover_due(1) and sup._takeover_due(2)
    big = sup._consultant_agent(LiteAgent(s))
    assert (big.settings.model, big.settings.ollama_url) == ("big", "http://b")
    assert s.model == "small"                       # the main settings are untouched
    s.consult_takeover = False
    assert not sup._takeover_due(5)
    s.consult_takeover, s.consult_takeover_after = True, 0
    assert not sup._takeover_due(5)
    assert Supervisor(Settings(model="small"), tmp_path, c, RunLog(tmp_path, echo=False))._consultant_agent(LiteAgent(s)) is None
