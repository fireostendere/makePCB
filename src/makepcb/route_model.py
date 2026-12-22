"""A frozen local model as a route policy over the same action catalog (roadmap M3 item 4).

The model sees what any policy sees and nothing more: prompt(observation, catalog) is a pure function of those two,
so no simulation outcome, candidate or later state can reach it. choose() posts that prompt to a local
OpenAI-compatible endpoint (llama.cpp llama-server /v1/chat/completions) at temperature 0 with a fixed seed and a JSON
schema the server turns into a grammar, and returns the raw text, which goes through RouteSession.select like any
policy's choice. The adapter holds no board, session or file handle: it cannot write CAD, see an outcome or grade
itself. Counting failed calls and falling back to the heuristic is the caller's job (route_bench).
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

SEED = 0
SYSTEM = ("You choose the next action of a PCB router. The user message holds the routing state (observation) and "
          "the legal actions. Reply with one JSON object and nothing else: "
          '{"state_id": "<observation.state_id>", "action_id": "<the id of one action>"}.')


def prompt(observation: dict, catalog: list[dict]) -> list[dict[str, str]]:
    """The chat messages for one choice, built from the observation and the catalog only."""
    state = json.dumps({"observation": observation, "actions": catalog}, sort_keys=True, separators=(",", ":"))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": state}]


def schema(observation: dict, catalog: list[dict]) -> dict:
    """Exactly {"state_id", "action_id"} with this state's id and one of its action ids."""
    return {"type": "object", "additionalProperties": False, "required": ["state_id", "action_id"],
            "properties": {"state_id": {"const": observation["state_id"]},
                           "action_id": {"enum": [a["id"] for a in catalog]}}}


def reachable(url: str, timeout: float = 5.0) -> str | None:
    """None when the endpoint answers GET /v1/models, else why not."""
    try:
        with urlopen(f"{url}/v1/models", timeout=timeout) as reply:
            json.load(reply)
        return None
    except (OSError, ValueError) as exc:
        return f"no model endpoint at {url}: {exc}"


def choose(url: str, model: str, observation: dict, catalog: list[dict], timeout: float = 60.0) -> dict[str, Any]:
    """One model call: {text, error, latency_s, prompt_tokens, completion_tokens}; unknown counts are None.
    `text` is None when the call itself failed (error says why)."""
    body = {"model": model, "messages": prompt(observation, catalog), "temperature": 0, "seed": SEED,
            "max_tokens": 200, "response_format": {"type": "json_schema", "json_schema": {
                "name": "choice", "strict": True, "schema": schema(observation, catalog)}}}
    request = Request(f"{url}/v1/chat/completions", data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json"})
    start, reply, text, error = time.monotonic(), {}, None, None
    try:
        with urlopen(request, timeout=timeout) as response:
            reply = json.load(response)
        text = reply["choices"][0]["message"]["content"]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    usage = reply.get("usage") if isinstance(reply, dict) and isinstance(reply.get("usage"), dict) else {}
    return {"text": text, "error": error, "latency_s": round(time.monotonic() - start, 3),
            "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens")}


def weights(path: Path) -> dict[str, str]:
    """The weights file's name and sha256, read in chunks (model files are gigabytes)."""
    with open(path, "rb") as f:
        return {"file": Path(path).name, "sha256": hashlib.file_digest(f, "sha256").hexdigest()}
