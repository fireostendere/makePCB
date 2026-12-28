"""The route action interface: stable states, a legal catalog, strict selection, no mutation, verified apply only."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from makepcb import diptrace
from easyeda_conv.board_reader import read_board
from makepcb.route_actions import KINDS, Refused, RouteSession, heuristic_policy, portfolio
from makepcb.synthetic import Pcb

BOX = [0.5, 0.5, 19.5, 19.5]
UNBOUNDED = {"actions": 10, "seconds": None}


def two_nets() -> Pcb:
    """S1 and S2, each two pads apart on Top: routable, nothing in the way."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)
    pcb.comp("R2", "Chip", (13, 4), {1: "S1", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (4, 10), {1: "C", 2: "S2"}, silk=None)
    pcb.comp("R4", "Chip", (13, 10), {1: "S2", 2: "D"}, silk=None)
    return pcb


def crossed() -> Pcb:
    """One layer: S1 from R1 to R2 across net X's trace, which spans the scope box (as test_route_diagnose)."""
    pcb = Pcb()
    pcb.layer_names = ["Top"]
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)
    pcb.comp("R2", "Chip", (15, 15), {1: "S1", 2: "B"}, silk=None)
    pcb.trace("X", [(0.5, 10), (19.5, 10, 0, 0.25)])
    return pcb


def _write(tmp_path: Path, pcb: Pcb, name: str = "src") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return pcb.write(folder)


@pytest.fixture
def cad(monkeypatch):
    """Stand-in for DipTrace MCP: writes the planned copper on the same parts, as test_apply's adapter does."""
    async def write(plan, work, board, command, timeout):
        pcb = two_nets()
        pcb.nets = {name: [] for name in pcb.nets}
        for s in plan.after.board.segments:
            pcb.trace(s.net, [s.a, (*s.b, s.layer, s.width)])
        board.write_bytes(pcb.xml())
        return hashlib.sha256(board.read_bytes()).hexdigest()

    monkeypatch.setattr(diptrace, "_apply", write)


def _kind(catalog, kind, **match):
    return [a for a in catalog if a["kind"] == kind and all(a["params"].get(k) == v for k, v in match.items())]


def test_state_id_is_stable_and_changes_with_one_trace(tmp_path):
    path = _write(tmp_path, two_nets())
    edited = two_nets()
    edited.trace("S1", [(5, 4), (12, 4, 0, 0.25)])
    other = _write(tmp_path, edited, "edited")
    session = RouteSession(tmp_path)
    scope = {"box": BOX, "nets": ["S1", "S2"]}
    first = session.observe_route(path, scope, UNBOUNDED)
    assert session.observe_route(path, scope, UNBOUNDED) == first
    assert RouteSession(tmp_path).observe_route(read_board(path), scope, UNBOUNDED)["state_id"] == first["state_id"]
    changed = session.observe_route(other, scope, UNBOUNDED)
    assert changed["state_id"] != first["state_id"]
    assert [g["net"] for g in first["open"]] == ["S1", "S2"] and [g["net"] for g in changed["open"]] == ["S2"]
    assert first["unknown"] == ["required_current", "impedance", "native_locks", "native_drc"]
    assert first["immutable"]["nets_outside_scope"] == ["A", "B", "C", "D"]


def test_catalog_holds_stop_and_only_legal_actions(tmp_path):
    path = _write(tmp_path, crossed())
    session = RouteSession(tmp_path)
    obs = session.observe_route(path, {"box": BOX, "nets": ["S1", "X"]}, UNBOUNDED)
    (shut,) = obs["open"]
    assert shut["reason"] == "enclosed_by_net" and {b["owner"] for b in shut["blockers"] if b["cuts"]} == {"X"}
    catalog = session.enumerate_actions(obs["state_id"])
    assert _kind(catalog, "stop") and {a["kind"] for a in catalog} <= set(KINDS)
    assert len({a["id"] for a in catalog}) == len(catalog)
    assert [a["params"] for a in _kind(catalog, "rip_up")] == [{"group": shut["id"], "net": "S1", "blocker": "X"}]
    assert {a["params"]["factor"] for a in _kind(catalog, "widen_search")} == {2, 4}
    for scope in ({"box": BOX, "nets": ["S1", "X"], "locked": ["X"]}, {"box": BOX, "nets": ["S1"]}):
        other = session.observe_route(path, scope, UNBOUNDED)        # X locked, or outside the scope
        assert other["state_id"] != obs["state_id"]
        assert not _kind(session.enumerate_actions(other["state_id"]), "rip_up")
    # two layers, SMD pads on Top only: no layer action the net may not use
    obs = session.observe_route(_write(tmp_path, two_nets(), "two"), {"box": BOX}, UNBOUNDED)
    assert obs["layers"] == ["Top", "Bottom"]
    assert {a["params"]["layer"] for a in _kind(session.enumerate_actions(obs["state_id"]), "layer")} == {"Top"}


def test_simulate_leaves_the_board_unchanged_and_reports_real_outcomes(tmp_path):
    path = _write(tmp_path, crossed())
    source = path.read_bytes()
    session = RouteSession(tmp_path)
    obs = session.observe_route(path, {"box": BOX, "nets": ["S1", "X"]}, UNBOUNDED)
    board = session.states[obs["state_id"]].board
    before = hashlib.sha256(repr(board).encode()).hexdigest()
    rip = _kind(session.enumerate_actions(obs["state_id"]), "rip_up")[0]
    cand = session.simulate_action(obs["state_id"], rip["id"])
    assert hashlib.sha256(repr(board).encode()).hexdigest() == before and path.read_bytes() == source
    out = cand["outcome"]
    assert out["status"] == "candidate" and out["open_groups_before"] == 1 and out["open_groups_after"] == 0
    assert out["left"] == [] and out["edits"] > 0 and out["seconds"] >= 0
    ops = [e["op"] for e in cand["proposal"]["plan"]["edits"]]
    assert "remove" in ops and "add" in ops and cand["proposal"]["acceptance"] is False
    assert session.remaining(obs["state_id"])["actions"] == UNBOUNDED["actions"] - 1


@pytest.mark.parametrize("text, code", [
    ("{", "not_json"),
    (None, "not_json"),
    ('["s", "a"]', "not_object"),
    ('{"state_id": "S"}', "missing_key"),
    ('{"state_id": "S", "action_id": "A", "why": "x"}', "extra_key"),
    ('{"state_id": "S", "state_id": "S", "action_id": "A"}', "duplicate_key"),
    ('{"state_id": "S", "action_id": 3}', "wrong_type"),
    ('{"state_id": "nope", "action_id": "A"}', "unknown_state"),
    ('{"state_id": "S", "action_id": "nope"}', "unknown_action"),
])
def test_select_rejects_each_malformed_choice(tmp_path, text, code):
    session = RouteSession(tmp_path)
    obs = session.observe_route(_write(tmp_path, two_nets()), {"box": BOX}, UNBOUNDED)
    stop = _kind(session.enumerate_actions(obs["state_id"]), "stop")[0]["id"]
    good = json.dumps({"state_id": obs["state_id"], "action_id": stop})
    assert session.select(good) == json.loads(good)
    if text is not None:
        text = text.replace('"S"', json.dumps(obs["state_id"])).replace('"A"', json.dumps(stop))
    with pytest.raises(Refused) as err:
        session.select(text)
    assert err.value.code == code


def test_apply_takes_only_a_current_verified_candidate(tmp_path, cad):
    path = _write(tmp_path, two_nets())
    session = RouteSession(tmp_path)
    obs = session.observe_route(path, {"box": BOX, "nets": ["S1", "S2"]}, UNBOUNDED)
    sid, base = obs["state_id"], obs["source_sha256"]
    catalog = session.enumerate_actions(sid)
    one, two = (session.simulate_action(sid, _kind(catalog, "prioritize", nets=[n])[0]["id"])["id"]
                for n in ("S1", "S2"))
    partial = session.simulate_action(sid, _kind(catalog, "route_group", net="S1")[0]["id"])
    assert partial["outcome"]["status"] == "candidate" and partial["outcome"]["open_groups_after"] == 1

    def refused(cid, revision):
        with pytest.raises(Refused) as err:
            session.apply_verified(cid, revision)
        return err.value.code

    assert refused("nope", base) == "unknown_candidate"
    assert refused(one, base) == "unverified"                         # not verified yet
    # S2 still open: PCB-UNROUTED fails, the evidence refuses it
    assert any(r.startswith("PCB-UNROUTED: FAIL") for r in session.verify_candidate(partial["id"]))
    assert refused(partial["id"], base) == "unverified"
    assert session.verify_candidate(one) == [] and session.verify_candidate(two) == []
    assert refused(one, "0" * 64) == "wrong_revision"
    applied = session.apply_verified(one, base)
    assert applied["revision"] != base and applied["evidence"]["outcome"] == "verified"
    assert read_board(path).source_sha256 == base                    # the source file is never written
    assert refused(two, base) == "stale_state"                       # verified, but the board moved on
    assert refused(one, base) == "stale_state"                       # nor twice
    with pytest.raises(Refused) as err:
        session.select(json.dumps({"state_id": sid, "action_id": catalog[0]["id"]}))
    assert err.value.code == "stale_state"
    with pytest.raises(Refused) as err:
        session.simulate_action(sid, catalog[0]["id"])
    assert err.value.code == "stale_state"


def test_spent_budget_leaves_only_stop(tmp_path):
    path = _write(tmp_path, two_nets())
    session = RouteSession(tmp_path)
    budget = {"actions": 1, "seconds": 600.0}
    obs = session.observe_route(path, {"box": BOX}, budget)
    action = _kind(session.enumerate_actions(obs["state_id"]), "route_group")[0]["id"]
    with pytest.raises(Refused) as err:
        session.simulate_action(obs["state_id"], action, 601.0)        # more seconds than remain
    assert err.value.code == "budget_exhausted"
    session.simulate_action(obs["state_id"], action)
    with pytest.raises(Refused) as err:
        session.simulate_action(obs["state_id"], action)
    assert err.value.code == "budget_exhausted"
    after = session.observe_route(path, {"box": BOX}, budget)
    assert after["budget"]["actions"] == 0 and after["state_id"] != obs["state_id"]
    assert [a["kind"] for a in session.enumerate_actions(after["state_id"])] == ["stop"]
    with pytest.raises(Refused) as err:
        session.simulate_action(after["state_id"], session.enumerate_actions(after["state_id"])[0]["id"])
    assert err.value.code == "stop"


def _run(session: RouteSession, path: Path, choices: list[str] | None = None) -> tuple[list[str], str]:
    """observe -> enumerate -> select -> simulate -> verify -> apply until stop; replay `choices` if given."""
    scope, log, revision = {"box": BOX, "nets": ["S1", "S2"]}, [], None
    for step in range(5):
        obs = session.observe_route(path, scope, UNBOUNDED)
        catalog = session.enumerate_actions(obs["state_id"])
        text = choices[step] if choices else json.dumps(heuristic_policy(obs, catalog))
        log.append(text)
        choice = session.select(text)
        if next(a for a in catalog if a["id"] == choice["action_id"])["kind"] == "stop":
            return log, revision or obs["source_sha256"]
        cand = session.simulate_action(choice["state_id"], choice["action_id"])
        assert session.verify_candidate(cand["id"]) == []
        applied = session.apply_verified(cand["id"], obs["source_sha256"])
        path, revision = Path(applied["path"]), applied["revision"]
    raise AssertionError("no stop")


def test_heuristic_completes_a_board_and_its_log_replays_to_the_same_board(tmp_path, cad):
    path = _write(tmp_path, two_nets())
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    log, final = _run(RouteSession(tmp_path / "a"), path)
    assert len(log) == 2                                               # one route for both nets, then stop
    done = RouteSession(tmp_path / "c").observe_route(next((tmp_path / "a").glob("*.dipxml")), {"box": BOX}, UNBOUNDED)
    assert done["open"] == [] and done["source_sha256"] == final
    replayed, again = _run(RouteSession(tmp_path / "b"), path, log)
    assert replayed == log and again == final


def test_a_widened_search_routes_every_open_net_so_it_can_verify(tmp_path, cad):
    """heuristic_policy widens on a cap_hit; widening one net alone left the others open and never verified."""
    session = RouteSession(tmp_path)
    obs = session.observe_route(_write(tmp_path, two_nets()), {"box": BOX, "nets": ["S1", "S2"]}, UNBOUNDED)
    widen = _kind(session.enumerate_actions(obs["state_id"]), "widen_search", net="S1", factor=2)[0]
    cand = session.simulate_action(obs["state_id"], widen["id"])
    assert cand["outcome"]["status"] == "candidate" and cand["outcome"]["open_groups_after"] == 0
    assert session.verify_candidate(cand["id"]) == []


def test_portfolio_keeps_a_verified_candidate(tmp_path, cad):
    session = RouteSession(tmp_path)
    obs = session.observe_route(_write(tmp_path, two_nets()), {"box": BOX, "nets": ["S1", "S2"]},
                                {"actions": 3, "seconds": 600.0})
    best = portfolio(session, obs["state_id"], k=3)
    assert best is not None and best["outcome"]["open_groups_after"] == 0
    assert session.verify_candidate(best["id"]) == [] and session.remaining(obs["state_id"])["actions"] == 0


def test_mcp_tools_pass_the_choice_through_the_selector(tmp_path):
    mcp = pytest.importorskip("mcp")
    import asyncio
    import sys

    from mcp.client.stdio import stdio_client

    path = _write(tmp_path, two_nets())
    source = path.read_bytes()

    async def call():
        params = mcp.StdioServerParameters(command=sys.executable,
                                           args=["-c", "from makepcb.mcp_server import main; main()"])
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as client:
            await client.initialize()

            async def tool(name, **args):
                result = await client.call_tool(name, args)
                return result.isError, result.content[0].text

            error, text = await tool("observe_route", path=str(path), box="0.5,0.5,19.5,19.5", nets=["S1"])
            obs = json.loads(text)
            assert not error and [g["net"] for g in obs["open"]] == ["S1"]
            error, text = await tool("enumerate_actions", state_id=obs["state_id"])
            route = next(a for a in json.loads(text)["actions"] if a["kind"] == "route_group")
            choice = {"state_id": obs["state_id"], "action_id": route["id"]}
            error, text = await tool("simulate_action", choice=json.dumps({**choice, "why": "extra"}))
            assert error and "extra_key" in text
            error, text = await tool("simulate_action", choice=json.dumps(choice))
            cand = json.loads(text)
            assert not error and cand["outcome"]["status"] == "candidate"
            error, text = await tool("verify_candidate", candidate_id=cand["id"])
            checked = json.loads(text)   # no DipTrace MCP here: nothing is written, nothing verified
            assert not error and not checked["verified"] and checked["refusals"][0].startswith("write refused")
            error, text = await tool("apply_verified", candidate_id=cand["id"], expected_revision=cand["base_revision"])
            assert error and "unverified" in text

    asyncio.run(call())
    assert path.read_bytes() == source
