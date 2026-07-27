"""
llm_client.py
-------------
Thin wrapper around the LLM backend used for reasoning. Two backends:

  - "ollama": talks to a locally-running Ollama server (OpenAI-compatible
    /api/chat endpoint) running an open-source model with tool-calling
    support (e.g. qwen2.5, llama3.1, mistral-nemo). This is what you run
    on your own machine for the real demo.

  - "mock": a deterministic, rule-based stand-in that follows the exact
    same interface. Useful for testing the agent loop / MCP wiring on a
    machine without a GPU or Ollama installed (e.g. in CI, or while
    Ollama is still downloading a model). NOT what you submit as your
    "AI reasoning" -- it's a development/testing aid only.

Select via: LLM_BACKEND=ollama|mock  (default: ollama)
"""

import json
import os
import urllib.request

OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")
LLM_BACKEND = os.environ.get("LLM_BACKEND", "ollama")


def chat(messages: list, tools: list) -> dict:
    """Send the conversation + tool schema to the LLM. Returns a dict with
    keys: 'content' (str or None) and 'tool_calls' (list of {name, arguments}).
    """
    if LLM_BACKEND == "mock":
        return _mock_chat(messages, tools)
    return _ollama_chat(messages, tools)


def _ollama_chat(messages: list, tools: list) -> dict:
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "tools": tools,
        "stream": False,
        "options": {"temperature": 0.2},
    }
    req = urllib.request.Request(
        f"{OLLAMA_HOST}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    msg = data.get("message", {})
    raw_calls = msg.get("tool_calls", []) or []
    tool_calls = [
        {"name": c["function"]["name"], "arguments": c["function"].get("arguments", {})}
        for c in raw_calls
    ]
    return {"content": msg.get("content"), "tool_calls": tool_calls}


# ---------------------------------------------------------------------------
# Mock backend: a simple deterministic policy used ONLY to validate that the
# agent loop, MCP tool dispatch, and iteration/logging logic all work
# correctly end-to-end without requiring Ollama. It mimics what a real LLM
# would plausibly do: reset -> baseline run -> try a setback schedule ->
# read metrics -> refine once -> stop.
# ---------------------------------------------------------------------------
_MOCK_STEP = {"n": 0}
_MOCK_SCRIPT = [
    {"tool_calls": [{"name": "reset_to_baseline", "arguments": {}}], "content": None},
    {"tool_calls": [{"name": "get_baseline_reference", "arguments": {}}], "content": None},
    {"tool_calls": [{"name": "run_simulation", "arguments": {"iteration_label": "iteration_0_baseline"}}], "content": None},
    {"tool_calls": [{"name": "read_metrics", "arguments": {"iteration_label": "iteration_0_baseline"}}], "content": None},
    {"tool_calls": [{"name": "set_heating_schedule", "arguments": {"hourly_setpoints_c": {"0": 17.5, "6": 20.0, "22": 17.5}}}], "content": None},
    {"tool_calls": [{"name": "run_simulation", "arguments": {"iteration_label": "iteration_1"}}], "content": None},
    {"tool_calls": [{"name": "read_metrics", "arguments": {"iteration_label": "iteration_1"}}], "content": None},
    {"tool_calls": [{"name": "set_heating_schedule", "arguments": {"hourly_setpoints_c": {"0": 18.0, "6": 20.5, "9": 19.5, "17": 20.5, "22": 18.0}}}], "content": None},
    {"tool_calls": [{"name": "run_simulation", "arguments": {"iteration_label": "iteration_2"}}], "content": None},
    {"tool_calls": [{"name": "read_metrics", "arguments": {"iteration_label": "iteration_2"}}], "content": None},
    {"tool_calls": [], "content": "Converged: iteration_2 schedule reduces energy vs baseline while keeping comfort violations low. Stopping."},
]


def _mock_chat(messages, tools) -> dict:
    i = _MOCK_STEP["n"]
    step = _MOCK_SCRIPT[min(i, len(_MOCK_SCRIPT) - 1)]
    _MOCK_STEP["n"] += 1
    return step
