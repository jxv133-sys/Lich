"""Options sent with every Ollama call.

`num_ctx` (the context window) must be the same on every call: Ollama
reloads the model whenever it changes, so the planner, agent, review and
chat all take it from here. 0 = the model's own setting.
"""

from __future__ import annotations

NUM_CTX = 0


def configure(settings) -> None:
    global NUM_CTX
    NUM_CTX = int(getattr(settings, "num_ctx", 0) or 0)


def opts(**options) -> dict:
    if NUM_CTX:
        options["num_ctx"] = NUM_CTX
    return options
