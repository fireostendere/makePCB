"""The model policy adapter: built from the observation and catalog only, strict JSON through select, fail closed."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from makepcb.route_actions import Refused, RouteSession, heuristic_policy
from makepcb.route_model import choose, prompt, reachable, weights
from test_route_actions import BOX, _write, two_nets


@contextlib.contextmanager
def serve(reply):
    """A local stand-in for llama-server: /v1/models, and /v1/chat/completions answering reply(request body)."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, doc):
            data = json.dumps(doc).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send({"data": [{"id": "fake"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            self._send({"choices": [{"message": {"content": reply(body)}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requests
    finally:
        server.shutdown()
        server.server_close()


def state(body):
    """The observation and catalog a request carries."""
    doc = json.loads(body["messages"][1]["content"])
    return doc["observation"], doc["actions"]


def closed_port() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def _session(tmp_path):
    session = RouteSession(tmp_path)
    obs = session.observe_route(_write(tmp_path, two_nets()), {"box": BOX, "nets": ["S1", "S2"]},
                                {"actions": 10, "seconds": None})
    return session, obs, session.enumerate_actions(obs["state_id"])


def test_prompt_reads_only_observation_and_catalog_and_no_outcome(tmp_path):
    assert list(inspect.signature(prompt).parameters) == ["observation", "catalog"]
    session, obs, catalog = _session(tmp_path)
    before = prompt(obs, catalog)
    cand = session.simulate_action(obs["state_id"], heuristic_policy(obs, catalog)["action_id"])
    after = prompt(session.states[obs["state_id"]].observation, session.enumerate_actions(obs["state_id"]))
    assert after == before
    text = json.dumps(before)
    assert cand["id"] not in text and "outcome" not in text and "open_groups_after" not in text


def test_a_valid_choice_goes_through_select(tmp_path):
    session, obs, catalog = _session(tmp_path)
    want = heuristic_policy(obs, catalog)
    with serve(lambda body: json.dumps(want)) as (url, requests):
        assert reachable(url) is None
        call = choose(url, "fake", obs, catalog)
    assert session.select(call["text"]) == want and call["error"] is None
    assert call["prompt_tokens"] == 10 and call["completion_tokens"] == 5 and call["latency_s"] >= 0
    (body,) = requests
    assert body["temperature"] == 0 and body["seed"] == 0
    rule = body["response_format"]["json_schema"]["schema"]
    assert rule["properties"]["state_id"]["const"] == obs["state_id"]
    assert rule["properties"]["action_id"]["enum"] == [a["id"] for a in catalog]
    assert state(body) == (obs, catalog)


@pytest.mark.parametrize("text, code", [("garbage", "not_json"),
                                        ('{"state_id": "' + "0" * 64 + '", "action_id": "A"}', "unknown_state")])
def test_garbage_and_another_states_id_are_refused(tmp_path, text, code):
    session, obs, catalog = _session(tmp_path)
    with serve(lambda body: text.replace('"A"', json.dumps(catalog[0]["id"]))) as (url, _):
        call = choose(url, "fake", obs, catalog)
    with pytest.raises(Refused) as err:
        session.select(call["text"])
    assert err.value.code == code


def test_no_endpoint_is_reported_not_guessed(tmp_path):
    _, obs, catalog = _session(tmp_path)
    url = closed_port()
    assert reachable(url).startswith(f"no model endpoint at {url}")
    call = choose(url, "fake", obs, catalog, timeout=5)
    assert call["text"] is None and call["error"] and call["prompt_tokens"] is None


def test_weights_names_and_hashes_the_file(tmp_path):
    path = tmp_path / "m.gguf"
    path.write_bytes(b"weights")
    assert weights(path) == {"file": "m.gguf", "sha256": hashlib.sha256(b"weights").hexdigest()}
