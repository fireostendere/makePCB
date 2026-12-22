"""Decision log: observation before action, negatives kept, NOT_RUN never a label, a hash chain, a locked append."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import uuid
from pathlib import Path

import pytest

from makepcb import action_log as alog
from makepcb import diptrace
from makepcb.route_actions import Refused, RouteSession
from makepcb.synthetic import Pcb

BOX = [0.5, 0.5, 19.5, 19.5]
UNBOUNDED = {"actions": 10, "seconds": None}
BY = {"name": "heuristic", "version": "1", "weights_sha256": None}
SCHEMA_FILE = Path(__file__).resolve().parents[1] / "bench" / "action_log.schema.json"


def two_nets() -> Pcb:
    """S1 and S2, each two pads apart on Top: routable, nothing in the way (as test_route_actions)."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)
    pcb.comp("R2", "Chip", (13, 4), {1: "S1", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (4, 10), {1: "C", 2: "S2"}, silk=None)
    pcb.comp("R4", "Chip", (13, 10), {1: "S2", 2: "D"}, silk=None)
    return pcb


@pytest.fixture
def cad(monkeypatch):
    """Stand-in for DipTrace MCP: writes the planned copper on the same parts, as test_route_actions does."""
    async def write(plan, work, board, command, timeout):
        pcb = two_nets()
        pcb.nets = {name: [] for name in pcb.nets}
        for s in plan.after.board.segments:
            pcb.trace(s.net, [s.a, (*s.b, s.layer, s.width)])
        board.write_bytes(pcb.xml())
        return hashlib.sha256(board.read_bytes()).hexdigest()

    monkeypatch.setattr(diptrace, "_apply", write)


def _start(tmp_path: Path, budget=UNBOUNDED) -> tuple[RouteSession, dict, alog.ActionLog]:
    folder = tmp_path / "src"
    folder.mkdir()
    session = RouteSession(tmp_path)
    obs = session.observe_route(two_nets().write(folder), {"box": BOX, "nets": ["S1", "S2"]}, budget)
    return session, obs, alog.ActionLog(tmp_path / "log.jsonl", session, "synthetic-two-nets", seed=7)


def _pick(session: RouteSession, obs: dict, kind: str, **match) -> str:
    action = next(a for a in session.enumerate_actions(obs["state_id"]) if a["kind"] == kind
                  and all(a["params"].get(k) == v for k, v in match.items()))
    return json.dumps({"state_id": obs["state_id"], "action_id": action["id"]})


class Crash(BaseException):
    """The process dies inside the action: nothing after it runs."""


def test_observation_is_on_disk_before_the_action_runs(tmp_path, monkeypatch):
    session, obs, log = _start(tmp_path)

    def dies(*args, **kwargs):
        lines = log.path.read_bytes().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["observation"] == obs
        raise Crash

    monkeypatch.setattr(session, "simulate_action", dies)
    with pytest.raises(Crash):
        log.decide(_pick(session, obs, "prioritize", nets=["S1"]), BY)
    (record,) = alog.read(log.path)
    assert record["observation"] == obs and record["outcome"] is None and alog.label(record) is None
    assert record["catalog"] == session.enumerate_actions(obs["state_id"]) and record["choice"]["by"] == BY


def test_negative_outcomes_are_kept_and_labelled_negative(tmp_path, cad):
    session, obs, log = _start(tmp_path)
    # routes S1 but leaves S2 open: the evidence refuses it (PCB-UNROUTED fails)
    rejected = log.decide(_pick(session, obs, "route_group", net="S1"), BY)
    timeout = log.decide(_pick(session, obs, "widen_search", net="S1", factor=2), BY, budget=1e-9)
    accepted = log.decide(_pick(session, obs, "prioritize", nets=["S1"]), BY, tokens=120)
    assert rejected["state"] == "rejected" and any(r.startswith("PCB-UNROUTED: FAIL") for r in rejected["reasons"])
    assert timeout["state"] == "timeout" and timeout["revision_after"] is None
    assert accepted["state"] == "accepted" and accepted["revision_after"] == session.revision != obs["source_sha256"]
    assert accepted["partition_before"]["S1"] == [["R1 pad 2"], ["R2 pad 1"]]
    assert accepted["partition_after"]["S1"] == [["R1 pad 2", "R2 pad 1"]]
    assert accepted["native"] is None and accepted["costs"]["gpu_s"] is None and accepted["costs"]["tokens"] == 120
    assert [o["costs"]["calls"] for o in (rejected, timeout, accepted)] == [1, 1, 1]
    records = alog.read(log.path)
    assert [r["outcome"]["state"] for r in records] == ["rejected", "timeout", "accepted"]
    labels = [alog.label(r) for r in records]
    assert [lab["positive"] for lab in labels] == [False, False, True]
    assert labels[0]["reasons"] == rejected["reasons"] and labels[1]["state"] == "timeout"
    assert all(r["seed"] == 7 and r["source_sha256"] == obs["source_sha256"] for r in records)


def test_portfolio_logs_its_alternatives(tmp_path, cad):
    session, obs, log = _start(tmp_path, {"actions": 3, "seconds": 600.0})
    out = log.portfolio(obs["state_id"], {"name": "portfolio", "version": "1", "weights_sha256": None}, k=3)
    (record,) = alog.read(log.path)
    assert record["choice"]["action_id"] is None and out["state"] == "accepted" and out["action_id"]
    assert len(out["alternatives"]) == 2 and out["costs"]["calls"] == 3
    assert {a["action_id"] for a in out["alternatives"]}.isdisjoint({out["action_id"]})


def test_not_run_and_unsupported_never_become_labels(tmp_path):
    session, obs, log = _start(tmp_path, {"actions": 0, "seconds": None})
    stop = log.decide(_pick(session, obs, "stop"), BY)
    assert stop["state"] == "not_run" and stop["partition_after"] is None
    (tmp_path / "b").mkdir()
    session, obs, log = _start(tmp_path / "b", {"actions": 1, "seconds": None})
    session.spent["actions"] = 1                     # spent elsewhere: the action is refused before it runs
    with pytest.raises(Refused):
        log.decide(_pick(session, obs, "route_group", net="S1"), BY)
    (refused,) = alog.read(log.path)
    assert refused["outcome"]["state"] == "not_run" and "budget_exhausted" in refused["outcome"]["reasons"][0]
    assert alog.label(refused) is None and alog.label(alog.read(tmp_path / "log.jsonl")[0]) is None
    for state in ("unsupported", "error", "not_run"):
        assert alog.label({**refused, "outcome": {**refused["outcome"], "state": state}}) is None
    assert alog.label({**refused, "outcome": None}) is None


def _stops(tmp_path: Path, n: int) -> Path:
    session, obs, log = _start(tmp_path)
    for _ in range(n):
        log.decide(_pick(session, obs, "stop"), BY)
    return log.path


def test_hash_chain_detects_an_edited_and_a_deleted_line(tmp_path):
    path = _stops(tmp_path, 3)
    lines = path.read_bytes().splitlines(keepends=True)
    assert len(alog.read(path)) == 3 and len(lines) == 6
    edited = json.loads(lines[1])
    edited["reasons"] = ["stop: edited later"]            # still a valid line on its own
    assert alog.validate(edited) == []
    path.write_bytes(b"".join([lines[0], json.dumps(edited).encode() + b"\n", *lines[2:]]))
    with pytest.raises(ValueError, match="line 3: hash chain broken"):
        alog.read(path)
    path.write_bytes(b"".join(lines[:2] + lines[3:]))     # an outcome deleted
    with pytest.raises(ValueError, match="hash chain broken"):
        alog.read(path)


def _decision(seed: int, pad: str) -> dict:
    state = "1" * 64
    return {"schema": alog.SCHEMA, "type": "decision", "id": uuid.uuid4().hex, "at": "2026-12-20T00:00:00+00:00",
            "family_id": "f", "source_sha256": "0" * 64, "rules_sha256": None, "state_id": state,
            "revision": "0" * 64, "observation": {"state_id": state, "pad": pad},
            "catalog": [{"id": "s", "kind": "stop", "params": {}}], "choice": {"action_id": "s", "by": BY},
            "seed": seed, "provenance": {"makepcb": None, "backend": "test"}}


def _writer(path: str, who: int) -> None:
    for i in range(50):
        alog.append(Path(path), _decision(who * 100 + i, str(who) * 20000))   # lines longer than a pipe buffer


def test_two_processes_appending_do_not_interleave(tmp_path):
    path = tmp_path / "log.jsonl"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(path), who)) for who in (1, 2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
        assert p.exitcode == 0
    records = alog.read(path)                              # every line whole, the chain unbroken
    assert sorted(r["seed"] for r in records) == [*range(100, 150), *range(200, 250)]
    assert all(len(set(r["observation"]["pad"])) == 1 for r in records)


def test_schema_rejects_an_unknown_state_and_a_zero_for_unknown(tmp_path):
    path = _stops(tmp_path, 1)
    outcome = json.loads(path.read_bytes().splitlines()[1])
    assert alog.validate(outcome) == []
    assert any("state" in e for e in alog.validate({**outcome, "state": "passed"}))
    for name in ("gpu_s", "tokens"):
        assert any(name in e for e in alog.validate({**outcome, "costs": {**outcome["costs"], name: 0}}))
    assert any("reasons" in e for e in alog.validate({**outcome, "reasons": []}))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="invalid log entry"):
        alog.append(path, {**outcome, "state": "passed"})
    assert path.read_bytes() == before


def test_schema_file_agrees_with_the_hand_validator(tmp_path, cad):
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA_FILE.read_text()))
    session, obs, log = _start(tmp_path)
    log.decide(_pick(session, obs, "route_group", net="S1"), BY)
    log.decide(_pick(session, obs, "prioritize", nets=["S1"]), BY)
    lines = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    for line in lines:
        validator.validate(line)
    bad = {**lines[1], "costs": {**lines[1]["costs"], "gpu_s": 0}}
    assert not validator.is_valid(bad) and alog.validate(bad)
