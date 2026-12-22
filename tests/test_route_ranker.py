"""The route ranker: outcome-free features, real-checker labels, a hard training budget, exact checkpoints and
lineage, shadow never drives, canary only on the explicit flag."""

from __future__ import annotations

import hashlib
import inspect
import itertools
import json
from pathlib import Path

import numpy as np
import pytest

from makepcb import action_log as alog
from makepcb import diptrace, route_ranker
from makepcb.route_actions import RouteSession
from makepcb.route_ranker import (FEATURES, TEACHER, dagger_round, features, labels, load, pairs, paired_ci,
                                  ranker_policy, rollback, run_case, save, score, shadow_report, train)
from makepcb.synthetic import Pcb

BOX = [0.5, 0.5, 19.5, 19.5]
SCOPE = {"box": BOX, "nets": ["S1", "S2"]}
UNBOUNDED = {"actions": 6, "seconds": None}
SHA = "0" * 64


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


def _source(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir(exist_ok=True)
    return two_nets().write(tmp_path / "src")


def _teacher_log(tmp_path: Path) -> Path:
    """The portfolio on the two-net board: its kept action and two alternatives, judged by the real checker."""
    session = RouteSession(tmp_path)
    obs = session.observe_route(_source(tmp_path), SCOPE, {"actions": 3, "seconds": None})
    log = tmp_path / "log.jsonl"
    alog.ActionLog(log, session, "two-nets", 1).portfolio(obs["state_id"], TEACHER, k=3)
    return log


def _diffs(n: int = 40) -> np.ndarray:
    rng = np.random.default_rng(3)
    x = rng.normal(size=(n, len(FEATURES)))
    return x * np.sign(x[:, :1])          # separable: feature 0 always favours the better action


def _model(**kw) -> dict:
    return train(_diffs(), **{"seed": 1, "max_epochs": 50, "max_seconds": 60.0, "data_sha256": SHA, **kw})


def _favouring(kind: str, folder: Path) -> dict:
    model = _model()
    model["weights"] = np.zeros(len(FEATURES))
    model["weights"][FEATURES.index(f"kind:{kind}")] = 1.0
    save(model, folder)
    return model


def test_features_are_built_from_observation_and_entry_only(tmp_path, cad):
    assert list(inspect.signature(features).parameters) == ["observation", "entry"]
    outcome_words = ("state", "reason_code", "accepted", "partition", "open_groups_after", "left", "edits",
                     "seconds_taken", "alternatives", "native", "revision_after")
    assert not [f for f in FEATURES if f.split(":")[0] in outcome_words]
    (record,) = alog.read(_teacher_log(tmp_path))
    vectors = [features(record["observation"], a) for a in record["catalog"]]
    assert all(len(v) == len(FEATURES) for v in vectors) and len({tuple(v) for v in vectors}) > 1


def test_labels_come_from_real_outcomes_and_not_run_gives_no_pair(tmp_path, cad):
    (record,) = alog.read(_teacher_log(tmp_path))
    states = labels([record])
    (state,) = states.values()
    out = record["outcome"]
    assert state["outcomes"][out["action_id"]]["valid"] is True and out["state"] == "accepted"
    # the portfolio's alternatives route one net each: the checker refuses them
    assert [o["valid"] for a, o in state["outcomes"].items() if a != out["action_id"]] == [False, False]
    diffs = pairs(states)
    assert diffs.shape == (2, len(FEATURES))
    best = features(record["observation"], state["catalog"][out["action_id"]])
    assert all(np.allclose(best - d, features(record["observation"], state["catalog"][a]))
               for d, a in zip(diffs, sorted(a for a in state["outcomes"] if a != out["action_id"])))
    silent = {**record, "outcome": {**out, "state": "not_run", "alternatives": [
        {**a, "state": s} for a, s in zip(out["alternatives"], ("not_run", "error"))]}}
    assert labels([silent]) == {} and pairs(labels([silent])).shape == (0, len(FEATURES))
    with pytest.raises(ValueError, match="no training pairs"):
        train(pairs(labels([silent])), seed=1, max_epochs=5, max_seconds=5.0, data_sha256=SHA)


def test_training_stops_on_the_epoch_and_on_the_time_budget(monkeypatch):
    model = _model(max_epochs=7)
    assert model["stop"] == "max_epochs" and len(model["loss"]) == len(model["grad_norm"]) == model["steps"] == 7
    assert model["loss"][-1] < model["loss"][0]
    clock = itertools.count()                             # one second per look at the clock
    monkeypatch.setattr(route_ranker.time, "monotonic", lambda: float(next(clock)))
    timed = _model(max_epochs=10**9, max_seconds=4.0)
    assert timed["stop"] == "max_seconds" and 0 < len(timed["loss"]) < 10


def test_weights_change_reload_is_bit_identical_and_the_seed_fixes_training(tmp_path, cad):
    model = _model()
    assert not np.array_equal(model["weights"], model["initial"])
    sha = save(model, tmp_path / "ck")
    again = load(tmp_path / "ck" / f"{sha}.json")
    assert again["weights"].tobytes() == model["weights"].tobytes()
    assert again["velocity"].tobytes() == model["velocity"].tobytes()
    assert again["loss"] == model["loss"] and again["data_sha256"] == SHA and again["seed"] == 1
    (record,) = alog.read(_teacher_log(tmp_path))
    assert score(again, record["observation"], record["catalog"]).tobytes() == \
        score(model, record["observation"], record["catalog"]).tobytes()
    assert _model()["weights"].tobytes() == model["weights"].tobytes()
    assert _model(seed=2)["weights"].tobytes() != model["weights"].tobytes()


def test_a_different_schema_or_an_edited_checkpoint_is_refused(tmp_path, monkeypatch):
    model = _model()
    path = tmp_path / f"{save(model, tmp_path)}.json"
    monkeypatch.setattr(route_ranker, "SCHEMA_SHA256", "f" * 64)
    with pytest.raises(ValueError, match="feature schema"):
        load(path)
    monkeypatch.undo()
    path.write_bytes(path.read_bytes().replace(b'"seed": 1', b'"seed": 2'))
    with pytest.raises(ValueError, match="sha256"):
        load(path)


def test_lineage_and_rollback(tmp_path):
    parent = _model()
    save(parent, tmp_path)
    with pytest.raises(ValueError, match="no parent"):
        rollback(parent, tmp_path)
    child = train(_diffs(60), seed=1, max_epochs=20, max_seconds=60.0, data_sha256="1" * 64, parent=parent)
    save(child, tmp_path)
    assert child["parent"] == parent["sha256"] and child["data_sha256"] == "1" * 64
    assert child["steps"] == parent["steps"] + 20 and child["initial"].tobytes() == parent["weights"].tobytes()
    back = rollback(load(tmp_path / f"{child['sha256']}.json"), tmp_path)
    assert back["sha256"] == parent["sha256"] and back["weights"].tobytes() == parent["weights"].tobytes()


def test_shadow_never_changes_what_is_applied(tmp_path, cad):
    model = _favouring("route_group", tmp_path / "ck")    # would route one net only
    plain = run_case(_source(tmp_path), SCOPE, UNBOUNDED, tmp_path / "a", tmp_path / "a.jsonl", "two-nets", 1)
    shadow = run_case(_source(tmp_path), SCOPE, UNBOUNDED, tmp_path / "b", tmp_path / "b.jsonl", "two-nets", 1,
                      model=model)
    assert plain["status"] == shadow["status"] == "complete"
    assert [s["action_id"] for s in shadow["steps"]] == [s["action_id"] for s in plain["steps"]]
    assert shadow["shadow"] and not any(s["agree"] for s in shadow["shadow"])
    assert {r["choice"]["by"]["name"] for r in alog.read(tmp_path / "b.jsonl")} == {"Z0-heuristic"}


def test_canary_drives_only_on_the_explicit_flag_and_dagger_relabels_its_failures(tmp_path, cad):
    model = _favouring("route_group", tmp_path / "ck")
    with pytest.raises(ValueError, match="canary"):
        run_case(_source(tmp_path), SCOPE, UNBOUNDED, tmp_path / "x", tmp_path / "x.jsonl", "two-nets", 1, canary=True)
    log = tmp_path / "canary.jsonl"
    result = run_case(_source(tmp_path), SCOPE, UNBOUNDED, tmp_path / "c", log, "two-nets", 1, model=model,
                      canary=True)
    records = alog.read(log)
    assert result["status"] == "partial" and {r["choice"]["by"]["name"] for r in records} == {"L-ranker"}
    assert all(r["choice"]["by"]["weights_sha256"] == model["sha256"] for r in records)
    assert shadow_report(model, records)["agree_logged"] == len(records)
    case = {"id": "two-nets-1", "family": "two-nets", "seed": 1, "scope": SCOPE}
    before = len(log.read_bytes().splitlines())
    child = dagger_round(model, [(case, result)], {"actions": 3, "seconds": None}, log, tmp_path / "ck",
                         tmp_path / "t", k=3, max_epochs=30, max_seconds=60.0)
    taught = [r for r in alog.read(log) if r["choice"]["by"] == TEACHER]
    assert taught and taught[0]["outcome"]["state"] == "accepted" and len(log.read_bytes().splitlines()) > before
    assert child["parent"] == model["sha256"] and child["data_sha256"] == route_ranker.log_sha256(log)
    assert (tmp_path / "ck" / f"{child['sha256']}.json").exists()
    obs = taught[0]["observation"]
    assert ranker_policy(child)(obs, taught[0]["catalog"])["action_id"] == taught[0]["outcome"]["action_id"]


def test_paired_ci_resamples_whole_clusters():
    assert paired_ci([0, 0, 0, 0], ["a", "a", "b", "b"]) == {"mean": 0.0, "ci95": [0.0, 0.0], "clusters": 2,
                                                             "cases": 4}
    r = paired_ci([1, 1, 0, 0], ["a", "a", "b", "b"])
    assert r["mean"] == 0.5 and r["ci95"] == [0.0, 1.0]
