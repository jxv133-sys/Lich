"""Planning streams: the page sees what the model is doing, and cancelling
closes the connection so Ollama stops writing."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lich import planner

PLAN = json.dumps({"setup": [], "milestones": [{"title": "One", "instructions": "x", "check": "true"},
                                               {"title": "Two", "instructions": "x", "check": "true"}]})


@pytest.fixture
def ollama():
    state = {"loaded": False, "sent": 0, "closed": False}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"models": [{"name": "m"}] if state["loaded"] else []}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200); self.end_headers()
            try:
                for i in range(0, len(PLAN), 5):
                    self.wfile.write((json.dumps({"message": {"content": PLAN[i:i + 5]}}) + "\n").encode())
                    self.wfile.flush(); state["sent"] += 1; time.sleep(0.02)
                self.wfile.write((json.dumps({"message": {"content": ""}, "done": True, "eval_count": 42}) + "\n").encode())
            except (BrokenPipeError, ConnectionResetError):
                state["closed"] = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()


def test_progress_phases_and_text(ollama):
    url, state = ollama
    seen = []
    contract = planner.plan("goal", url, "m", timeout=30, on_progress=seen.append)
    assert [m.title for m in contract.milestones] == ["One", "Two"]
    assert seen[0]["phase"] == "loading"                      # the model wasn't in memory
    assert "".join(p["delta"] for p in seen) == PLAN and seen[-1]["tokens"] == 42
    state["loaded"] = True
    first = []
    planner.plan("goal", url, "m", timeout=30, on_progress=first.append)
    assert first[0]["phase"] == "reading"


def test_cancel_stops_the_model(ollama):
    url, state = ollama

    def cancel(p):
        if p["phase"] == "writing":
            raise KeyboardInterrupt  # what the web app raises: anything that leaves the stream

    with pytest.raises(KeyboardInterrupt):
        planner.plan("goal", url, "m", timeout=30, on_progress=cancel)
    time.sleep(0.5)
    assert state["closed"] and state["sent"] < len(PLAN) // 5
