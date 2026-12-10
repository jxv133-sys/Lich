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
