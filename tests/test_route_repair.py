"""Scoped rip-up and repair: the fewest blocking nets ripped near the conflict, rolled back unless strictly better."""

from __future__ import annotations

import time
from pathlib import Path

from easyeda_conv.board_reader import read_board
from makepcb.cleanup import apply
from makepcb.evidence import untouched_digest
from makepcb.iteration import Snapshot
from makepcb.route_diagnose import diagnose
from makepcb.route_guard import regressions
from makepcb.route_repair import actions, alternatives, attempt, best, completed, repair, revision, run_workers
from makepcb.router import Policy, _edit, route
from makepcb.synthetic import Pcb

BOX = (0.5, 0.5, 19.5, 19.5)
POL = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
RING = [(7.5, 13.5), (12.5, 13.5), (12.5, 16.5), (7.5, 16.5), (7.5, 13.5)]


def ringed(tmp_path: Path, pair: bool = False):
    """One layer. A's route from R1.2 to R2.1 runs round the ring and walls B's pad R5.1 in; S is routed apart."""
    pcb = Pcb()
    pcb.layer_names = ["Top"]
    pcb.comp("R3", "Chip", (4, 4), {1: "C", 2: "B"}, silk=None)        # B at (5, 4)
    pcb.comp("R5", "Chip", (10, 15), {1: "B", 2: "Z"}, silk=None)      # B at (9, 15): inside the ring
    pcb.comp("R1", "Chip", (6.5, 13.5), {1: "D", 2: "A"}, silk=None)   # A at (7.5, 13.5)
    pcb.comp("R2", "Chip", (13.5, 16.5), {1: "A", 2: "E"}, silk=None)  # A at (12.5, 16.5)
    pcb.comp("R6", "Chip", (11, 8), {1: "G", 2: "S"}, silk=None)       # S at (12, 8) ...
    pcb.comp("R7", "Chip", (18, 8), {1: "S", 2: "H"}, silk=None)       # ... to (17, 8)
    pcb.trace("A", [RING[0], *((x, y, 0, 0.25) for x, y in RING[1:])])
    pcb.trace("S", [(12, 8), (17, 8, 0, 0.25)])
    if pair:
        pcb.diff_pairs = [("A", "D")]
    return read_board(pcb.write(tmp_path))


def gapped(tmp_path: Path):
    """One layer, a keepout wall with a gap one trace wide; A, routed first by the router, takes it from B."""
    pcb = Pcb()
    pcb.layer_names = ["Top"]
    pcb.comp("R1", "Chip", (4, 5), {1: "C", 2: "A"}, silk=None)        # A at (5, 5) ...
    pcb.comp("R2", "Chip", (4, 15), {1: "D", 2: "A"}, silk=None)       # ... and (5, 15), across the wall
    pcb.comp("R3", "Chip", (16, 5), {1: "B", 2: "E"}, silk=None)       # B at (15, 5) ...
    pcb.comp("R4", "Chip", (16, 15), {1: "B", 2: "F"}, silk=None)      # ... and (15, 15)
    for k, (x0, y0, x1, y1) in enumerate([(0, 9.7, 9.7, 10.3), (10.3, 9.7, 20, 10.3)]):
        pcb.shapes.append(f'<Shape Id="{k}" Type="Rectangle" AllLayers="Y" Layer="Route Keepout"><Points>'
                          f'<Point X="{x0}" Y="{y0}"/><Point X="{x1}" Y="{y1}"/></Points></Shape>')
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["A"], BOX, policy=POL)
    assert left == [] and routes
    return apply(board, [_edit(r, POL) for r in routes])


def test_ripping_the_net_that_walls_another_in_completes_both(tmp_path: Path) -> None:
    board = ringed(tmp_path)
    assert {f.net for f in diagnose(board, BOX, ["A", "B"], policy=POL).findings} == {"B"}
    r = repair(board, BOX, ["A", "B"], policy=POL, max_tries=2)
    assert r.stop == "no open connections" and [t["accepted"] for t in r.tried] == [True]
    assert r.tried[0]["action"] == ("B", ("R5.1@9.000,15.000",), ("A",))
    before, after = Snapshot(board), Snapshot(r.board)
    assert r.done == completed(after) == completed(before) + 1 == 3
    assert regressions(before, after) == []
    assert diagnose(r.board, BOX, ["A", "B"], policy=POL).findings == []
    # nothing but A and B changed: S's route, the pads, the keepouts and the policy are all as they were
    assert untouched_digest(board, ["A", "B"], BOX) == untouched_digest(r.board, ["A", "B"], BOX)
    assert [s for s in r.board.segments if s.net not in ("A", "B")] == [s for s in board.segments if s.net != "A"]


def test_a_locked_frozen_or_half_pair_blocker_is_no_legal_action(tmp_path: Path) -> None:
    board = ringed(tmp_path)
    for kw in ({"locked": frozenset({"A"})}, {"frozen": board}):
        r = repair(board, BOX, ["A", "B"], policy=POL, **kw)
        assert r.stop == "no legal action" and r.tried == [] and r.board is board and r.done == 2
    paired = ringed(tmp_path, pair=True)
    d = diagnose(paired, BOX, ["A", "B"], policy=POL)
    assert [a.group for a in actions(paired, d, BOX)] == [("A", "D")]    # the whole pair, never A alone
    assert actions(paired, d, BOX, locked=frozenset({"D"})) == []


def test_a_rip_up_that_leaves_the_ripped_net_unroutable_is_rolled_back(tmp_path: Path) -> None:
    inc = gapped(tmp_path)
    digest = revision(inc)
    r = repair(inc, BOX, ["A", "B"], policy=POL, max_tries=2)
    (t,) = r.tried
    assert not t["accepted"] and "A" in t["reason"]                    # B took the gap; A could not come back
    assert r.board is inc and revision(r.board) == digest and r.done == completed(Snapshot(inc)) == 1


def test_the_same_action_on_the_same_revision_is_not_tried_again(tmp_path: Path) -> None:
    inc = gapped(tmp_path)
    r = repair(inc, BOX, ["A", "B"], policy=POL, max_tries=2, attempts=8)
    assert r.stop == "repeated state" and len(r.tried) == 1            # not 8 tries of one rolled-back action


def test_workers_are_processes_with_time_and_memory_caps(tmp_path: Path) -> None:
    board = ringed(tmp_path)
    (action,) = actions(board, diagnose(board, BOX, ["A", "B"], policy=POL), BOX)
    start = time.monotonic()
    outs = run_workers([(time.sleep, (600,), {}), (bytearray, (8 << 30,), {}),
                        (attempt, (board, BOX, action), {"policy": POL, "max_tries": 2})], seconds=10)
    assert time.monotonic() - start < 30
    assert [o["status"] for o in outs] == ["timeout", "memory", "done"]
    assert best(outs, [("a",), ("b",), action.key]) == 2 and outs[2]["value"]["done"] == 3


def test_the_result_is_the_same_on_every_run_and_in_a_worker(tmp_path: Path) -> None:
    board = ringed(tmp_path)
    first, second = (repair(board, BOX, ["A", "B"], policy=POL, max_tries=2) for _ in range(2))
    chosen, report = alternatives(board, BOX, ["A", "B"], policy=POL, max_tries=2)
    assert revision(first.board) == revision(second.board) == revision(chosen) != revision(board)
    assert [(o["status"], o["accepted"]) for o in report] == [("done", True)]
