"""The mains side of the rules file: the router, the pours and PCB-MAINS keep its gap, and no copper enters a slot."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from easyeda_conv.board_reader import Board, read_board
from easyeda_conv.geom import Shape, distance, rectangle
from makepcb.board_gates import run_board_gates
from makepcb.cleanup import FabSpace, apply
from makepcb.mains import mark
from makepcb.pour_fill import refill
from makepcb.router import Policy, Search, _edit, plan_route, route
from makepcb.synthetic import Pcb

BOX = (0.5, 0.5, 39.5, 19.5)
SLOT = [9.0, 8.0, 10.5, 12.0]
POL = Policy(width=0.25, via_pad=0.6, via_drill=0.3)


def board_of(folder: Path, rule: dict | None, pour: bool = False, header: bool = False) -> tuple[Board, Path]:
    """Mains net M from (16, 10) to (30, 10); the straight way of S at x = 15 passes its pad, that of T at y = 10 runs into it."""
    pcb = Pcb((40.0, 20.0))
    for k, (net, at) in enumerate((("M", (16, 10)), ("M", (30, 10)), ("N", (24, 15)), ("N", (30, 15)), ("S", (15, 2)), ("S", (15, 18.5)), ("T", (3, 10)), ("T", (38, 10)))):
        pcb.comp(f"P{k}", "Dot", at, {1: net}, silk=None)
    pcb.via("G", (37, 18))           # the board has a via
    if header:                       # a part across the sides whose pins stand nearer than the gap
        pcb.comp("K1", "Header", (22, 5), {1: "M", 2: "T"}, silk=None, angle=-1.5707963)
    if pour:
        pcb.pour(0, net="T", box=(0.5, 0.5, 39.5, 19.5))
    rules = folder / "rules.json"
    rules.write_text(json.dumps({"mains": rule} if rule else {}))
    return read_board(pcb.write(folder)), rules


RULE = {"nets": ["M", "N"], "wires": ["M", "N"], "gap_mm": 4.0, "between_mm": 2.5, "slots": [SLOT]}


def copper(board: Board, *nets: str) -> list[tuple[Shape, object, bool]]:
    return [(s.shape, s.layer, False) for s in board.segments if s.net in nets] + [(p.shape, None, not p.via) for p in board.pads if p.net in nets]


def gap(board: Board, a: tuple[str, ...], b: tuple[str, ...], layers: bool = False) -> float:
    """The least distance between laid copper of the two groups, pad to pad left out; `layers`: on one layer only."""
    return min(distance(p, q) for p, k, x in copper(board, *a) for q, m, y in copper(board, *b) if not (x and y) and not (layers and None not in (k, m) and k != m))


@pytest.mark.parametrize("relay", [0, 1])
@pytest.mark.parametrize("plan", [0.0, 5.0])
def test_the_router_keeps_the_gap_and_goes_round_the_slot(tmp_path: Path, plan: float, relay: int) -> None:
    board, rules = board_of(tmp_path, RULE)
    bare, _left = route(board, ["M", "N", "S", "T"], BOX, policy=POL)
    assert gap(apply(board, [_edit(r, POL) for r in bare]), ("M", "N"), ("S", "T")) < 1.0             # without the rule it passes close by
    found, _nets, left = plan_route(board, BOX, nets=["M", "N", "S", "T"], rules=rules, search=Search(plan_seconds=plan, relay=relay))
    after = found.after.board
    assert left == [] and found.edits and not found.rejected
    assert gap(after, ("M", "N"), ("S", "T")) >= 4.0 and gap(after, ("M",), ("N",), layers=True) >= 2.5
    assert min(distance(s.shape, rectangle(tuple(SLOT))) for s in after.segments) >= 0.3
    gates = {g.id: g for g in run_board_gates(apply(read_board(board.path), found.edits), rules=rules)}
    assert gates["PCB-MAINS"].status == "PASS", gates["PCB-MAINS"].findings
    space = FabSpace(after, {})
    assert not space.segment_ok(Shape(((16.0, 5.0), (30.0, 5.0)), 0.1), 1, "M") or gap(after, ("M",), ("S", "T")) >= 4.0


def test_a_trace_leaves_a_pin_that_was_placed_nearer(tmp_path: Path) -> None:
    board, rules = board_of(tmp_path, RULE, header=True)
    routes, left = route(board, ["M", "T"], BOX, rules=rules, policy=POL)
    assert left == []
    gate = next(g for g in run_board_gates(apply(board, [_edit(r, POL) for r in routes]), rules=rules) if g.id == "PCB-MAINS")
    assert [sorted(f.objects) for f in gate.findings] == [["M", "T"]] and "K1 itself is too narrow" in gate.findings[0].message


def test_the_pour_keeps_the_gap_and_the_check_sees_the_other_layer(tmp_path: Path) -> None:
    board, rules = board_of(tmp_path, RULE, pour=True)
    fill, = (p.fill for p in refill(mark(board, rules)).pours)
    pens = [Shape(((lo, fill.top - k * fill.pitch), (hi, fill.top - k * fill.pitch)), fill.half_line) for k, row in fill.rows.items() for lo, hi, _ in row]
    assert 4.0 <= min(distance(pen, s) for pen in pens for s, *_ in copper(board, "M", "N")) < 4.02
    assert min(distance(pen, rectangle(tuple(SLOT))) for pen in pens) >= 0.3 - 1e-6

    def status(points: list, net: str) -> str:
        pcb_edit = {"net": net, "width": 0.25, "points": points, "layers": [1] * (len(points) - 1), "vias": [], "via": {"pad": 0.6, "drill": 0.3}, "op": "add"}
        return next(g for g in run_board_gates(apply(board, [pcb_edit]), rules=rules, refill=True) if g.id == "PCB-MAINS").status

    assert status([(12.5, 3.0), (12.5, 6.0)], "S") == "PASS" and status([(13.0, 9.0), (13.0, 11.0)], "S") == "FAIL"


@pytest.mark.parametrize("rule", [{"nets": ["M"]}, {"nets": ["X"], "gap_mm": 4}, {"nets": [], "gap_mm": 4}, {"nets": ["M"], "gap_mm": 4, "gap": 5},
                                  {"nets": ["M"], "gap_mm": 4, "slots": [[3, 3, 1, 1]]}, ["M"]])
def test_a_rule_that_cannot_be_used_stops_the_router_and_fails_the_check(tmp_path: Path, rule: dict) -> None:
    board, rules = board_of(tmp_path, rule)
    with pytest.raises(ValueError, match="mains"):
        route(board, ["S"], BOX, rules=rules, policy=POL)
    assert next(g for g in run_board_gates(board, rules=rules) if g.id == "PCB-MAINS").status == "FAIL"
