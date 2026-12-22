"""The route bench: one budget for every arm, failed model calls spend it, rows validate, replay, ALL-case summary."""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET

import pytest

from makepcb import diptrace
from makepcb.route_actions import heuristic_policy
from makepcb.route_bench import ARMS, cases, check_row, replay, run_bench, summary
from test_route_model import closed_port, serve, state

BUDGET = {"actions": 6, "seconds": 120.0}


@pytest.fixture
def cad(monkeypatch):
    """Stand-in for DipTrace MCP: the source file with each net's traces replaced by the planned copper."""
    async def write(plan, work, board, command, timeout):
        root = ET.fromstring(board.read_bytes())
        nets = {net.findtext("Name"): net.find("Traces") for net in root.find("Board/Nets")}
        for traces in nets.values():
            traces.clear()
        for s in plan.after.board.segments:
            points = ET.SubElement(ET.SubElement(nets[s.net], "Trace"), "Points")
            ET.SubElement(points, "Point", X=str(s.a[0]), Y=str(s.a[1]))
            ET.SubElement(points, "Point", X=str(s.b[0]), Y=str(s.b[1]), Lay=str(s.layer), Width=str(s.width),
                          Arc="N", ViaStyle="-1")
        board.write_bytes(ET.tostring(root))
        return hashlib.sha256(board.read_bytes()).hexdigest()

    monkeypatch.setattr(diptrace, "_apply", write)


def heuristic(body):
    return json.dumps(heuristic_policy(*state(body)))


def _bench(tmp_path, case_list, reply, arms, budget=BUDGET):
    with serve(reply) as (url, requests):
        rows = run_bench(case_list, budget, tmp_path / "rows.jsonl", tmp_path / "work", arms=arms,
                         model={"url": url, "name": "fake", "weights": None, "device": "test"}, log=lambda _: None)
    return {r["arm"]: r for r in rows}, requests


def test_a_valid_model_choice_is_used(tmp_path, cad):
    rows, requests = _bench(tmp_path, cases(1), heuristic, ("Z0-heuristic", "Z1-model"))
    model, base = rows["Z1-model"], rows["Z0-heuristic"]
    assert model["status"] == base["status"] == "complete" and model["steps"] == base["steps"]   # same state too
    assert model["failed_calls"] == model["fallbacks"] == 0 and len(model["model_calls"]) == len(requests) == 1
    assert model["model_calls"][0]["prompt_tokens"] == 10 and model["model"]["name"] == "fake"
    assert model["actions_used"] == base["actions_used"] == 1
    assert model["cad_writer"].endswith("cad.<locals>.write")      # the row names the writer that was used


def _stale(seen):
    def reply(body):
        obs, catalog = state(body)
        seen.append(obs["state_id"])
        first = next(a["id"] for a in catalog if a["kind"] == "route_group")   # routes one net only: not verified
        return json.dumps({"state_id": seen[0], "action_id": first})
    return reply


@pytest.mark.parametrize("reply, code, calls", [
    (lambda body: "garbage", "not_json", 1),
    (lambda body: json.dumps({"state_id": "0" * 64, "action_id": state(body)[1][0]["id"]}), "unknown_state", 1),
    ("stale", "not_current_state", 2),       # a state of this revision, but not the current one
])
def test_a_refused_model_call_is_counted_spends_an_action_and_falls_back(tmp_path, cad, reply, code, calls):
    rows, _ = _bench(tmp_path, cases(1), _stale([]) if reply == "stale" else reply, ("Z0-heuristic", "Z1-model"))
    model, base = rows["Z1-model"], rows["Z0-heuristic"]
    assert model["model_calls"][-1]["refused"] == code and len(model["model_calls"]) == calls
    assert model["failed_calls"] == model["fallbacks"] == 1
    assert model["status"] == "complete" and model["steps"][-1]["action_id"] == base["steps"][-1]["action_id"]
    assert model["actions_used"] == calls + 1          # the failed call, any model step, the fallback's action


def test_a_failed_call_can_spend_the_last_action(tmp_path, cad):
    rows, _ = _bench(tmp_path, cases(1), lambda body: "garbage", ("Z1-model",), {"actions": 1, "seconds": 120.0})
    row = rows["Z1-model"]
    assert row["failed_calls"] == 1 and row["status"] == "partial" and row["actions_used"] == 1
    assert any("budget_exhausted" in r for r in row["reasons"]) and row["steps"] == []


def test_no_endpoint_and_no_cadet_are_not_run(tmp_path):
    for model, reason in ((None, "no model endpoint given"),
                          ({"url": closed_port(), "name": "x"}, "no model endpoint at")):
        results = tmp_path / f"{model is None}.jsonl"
        rows = run_bench(cases(1), BUDGET, results, tmp_path / "work", arms=("Z1-model", "Z2-cadet"), model=model,
                         log=lambda _: None)
        assert [r["status"] for r in rows] == ["not_run", "not_run"] and rows[0]["reasons"][0].startswith(reason)
        assert "CADET" in rows[1]["reasons"][0] and all(check_row(r) == [] for r in rows)
    with pytest.raises(ValueError, match="budget"):
        run_bench(cases(1), {"actions": 6, "seconds": None}, tmp_path / "x.jsonl", tmp_path / "work")


def test_all_arms_one_budget_rows_validate_replay_and_summary_over_all_cases(tmp_path, cad):
    case_list = cases(4)                                   # one case of each family
    with serve(heuristic) as (url, _):
        rows = run_bench(case_list, BUDGET, tmp_path / "rows.jsonl", tmp_path / "work",
                         model={"url": url, "name": "fake", "weights": None, "device": "test"}, log=lambda _: None)
    assert len(rows) == len(case_list) * len(ARMS) and all(check_row(r) == [] for r in rows)
    assert all(r["budgets"] == BUDGET for r in rows)
    by = {(r["board_id"], r["arm"]): r for r in rows}
    assert by[("routable-0", "router")]["status"] == "complete"
    assert by[("walled-1", "router")]["status"] != "complete"            # the router alone cannot rip X
    assert by[("walled-1", "Z0-heuristic")]["status"] == "complete"
    assert not any(by[("locked_wall-3", arm)]["status"] == "complete" for arm in ARMS)
    for c in case_list:
        for arm in ("Z0-heuristic", "Z0-portfolio", "Z1-model"):
            row = by[(c["id"], arm)]
            if row["steps"]:
                work = tmp_path / "replay" / c["id"] / arm
                assert replay(c, row["steps"], BUDGET["actions"], work) == row["final_semantic_sha256"]
    ids = [c["id"] for c in case_list]
    table = summary(rows, ids)
    assert all(table[arm]["cases"] == 4 for arm in ARMS)
    assert table["Z2-cadet"] == {**table["Z2-cadet"], "complete": 0, "statuses": {"not_run": 4}}
    assert table["Z0-heuristic"]["vs_router"]["only_this"] >= 1 and table["router"]["vs_router"]["better"] is False
    tampered = [dict(r, budgets={"actions": 7, "seconds": 120.0}) if r["arm"] == "router" else r for r in rows]
    with pytest.raises(ValueError, match="different budgets"):
        summary(tampered, ids)
    # a missing row counts as not complete: the denominator stays ALL cases
    partial = summary([r for r in rows if r["board_id"] != "routable-0"], ids)
    assert partial["router"]["cases"] == 4 and partial["router"]["statuses"]["missing"] == 1
