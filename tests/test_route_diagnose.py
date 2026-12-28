"""Diagnosis of open connections: reasons and coordinates on the router's own masks, never a route."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np

from easyeda_conv.board_reader import read_board
from makepcb.cleanup import apply
from easyeda_conv.geom import point_segment_distance
from makepcb.route_diagnose import REASONS, _without, diagnose
from makepcb.router import MARGIN, Map, Policy, _edit, route
from makepcb.synthetic import Pcb

BOX = (0.5, 0.5, 19.5, 19.5)
POL = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
RING = [(7.5, 13.5), (12.5, 13.5), (12.5, 16.5), (7.5, 16.5), (7.5, 13.5)]


def walled(tmp_path: Path, extra: bool = False):
    """SIG from R1 to R2, and R5's SIG pad inside a ring of net W on both layers (test_router's partial board)."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)     # SIG at (5, 4)
    pcb.comp("R2", "Chip", (13, 4), {1: "SIG", 2: "B"}, silk=None)    # SIG at (12, 4)
    pcb.comp("R5", "Chip", (10, 15), {1: "SIG", 2: "Z"}, silk=None)   # SIG at (9, 15)
    if extra:
        pcb.comp("R6", "Chip", (4, 9), {1: "C", 2: "S2"}, silk=None)  # S2 at (5, 9) ...
        pcb.comp("R7", "Chip", (16, 9), {1: "S2", 2: "D"}, silk=None)  # ... to (15, 9): free to route
    for layer in (0, 1):
        pcb.trace("W", [RING[0], *((x, y, layer, 0.25) for x, y in RING[1:])])
    return read_board(pcb.write(tmp_path))


def _wall_distance(at: tuple[float, float]) -> float:
    return min(point_segment_distance(at, a, b) for a, b in zip(RING, RING[1:]))


def test_a_pad_walled_in_by_another_nets_trace_names_that_net_on_the_wall(tmp_path: Path) -> None:
    board = walled(tmp_path)
    d = diagnose(board, BOX, ["SIG"], policy=POL)
    by_reason = {f.reason: f for f in d.findings}
    assert set(by_reason) == {"enclosed_by_net", "routable"}        # R5 is shut in; R1 to R2 has a legal way
    shut = by_reason["enclosed_by_net"]
    assert [t.ref for t in shut.terminals] == ["R5.1"] and shut.terminals[0].escape == {"Top": True}
    assert shut.via_site is not None and 7.5 < shut.via_site[0] < 12.5 and 13.5 < shut.via_site[1] < 16.5
    assert d.conflicts() == {("SIG", shut.group): {"W"}}             # Z's pad stands inside: no blocker
    assert {b.layer for b in shut.blockers} == {"Top", "Bottom"} and all(b.cuts for b in shut.blockers)
    for b in shut.blockers:            # on the wall: within the trace's half width and the gap of its centre line
        assert _wall_distance(b.at) <= 0.125 + POL.width / 2 + 0.2 + MARGIN + 0.05, b
    assert not by_reason["routable"].blockers
    # the owners come from a map without SIG: its nearest other copper is exactly Map.foreign
    m, om = Map(board, BOX, {}), Map(_without(board, "SIG"), BOX, {})
    assert np.array_equal(m.foreign("SIG"), om.d1)
    # congestion: the tiles under the ring hold less free room than an empty corner
    top = np.array(d.congestion["Top"])
    assert top.shape == (20, 20) and top.min() >= 0 and top.max() <= 1
    assert top[13, 7] < top[1, 17] == 1.0


def test_a_pad_inside_a_keepout(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)     # SIG at (5, 8): fenced in by keepouts
    pcb.comp("R2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (10, 15), {1: "T", 2: "C"}, silk=None)     # T at (9, 15): under a keepout
    pcb.comp("R4", "Chip", (16, 15), {1: "T", 2: "D"}, silk=None)
    for k, (x0, y0, x1, y1) in enumerate([(1, 5, 7, 5.6), (1, 10.4, 7, 11), (1, 5, 1.6, 11), (6.4, 5, 7, 11),
                                          (8, 14, 10, 16)]):
        pcb.shapes.append(f'<Shape Id="{k}" Type="Rectangle" AllLayers="Y" Layer="Route Keepout"><Points>'
                          f'<Point X="{x0}" Y="{y0}"/><Point X="{x1}" Y="{y1}"/></Points></Shape>')
    board = read_board(pcb.write(tmp_path))
    d = diagnose(board, BOX, ["SIG", "T"], policy=POL)
    reasons = {f.net: f.reason for f in d.findings}
    assert reasons == {"SIG": "enclosed_by_keepout", "T": "no_escape"}
    fenced = next(f for f in d.findings if f.net == "SIG")
    assert {b.owner for b in fenced.blockers} == {"<keepout>"} and all(b.cuts for b in fenced.blockers)
    assert all(6.3 <= b.at[0] <= 7.1 for b in fenced.blockers)       # the side of the fence that faces R2
    under = next(f for f in d.findings if f.net == "T")
    assert under.terminals[0].escape == {"Top": False}             # an SMD pad: Top only
    assert under.via_site is None and {b.owner for b in under.blockers} == {"<keepout>"}
    assert d.conflicts() == {}


def test_a_single_layer_crossing_names_the_net_in_the_way(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.layer_names = ["Top"]                                         # no other layer: no via anywhere
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)      # S1 at (5, 4) ...
    pcb.comp("R2", "Chip", (15, 15), {1: "S1", 2: "B"}, silk=None)    # ... and (14, 15), across X
    pcb.trace("X", [(0, 10), (20, 10, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert route(board, ["S1"], BOX, policy=POL, max_tries=1) == ([], ["S1"])
    d = diagnose(board, BOX, ["S1"], policy=POL)
    (f,) = d.findings
    assert f.reason == "enclosed_by_net" and f.via_site is None
    assert d.conflicts() == {("S1", f.group): {"X"}}
    (x,) = [b for b in f.blockers if b.owner == "X"]
    assert x.cuts and abs(x.at[1] - 10) < 0.5


def test_a_routable_board_has_no_blockers_and_none_left_once_routed(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)
    pcb.comp("R2", "Chip", (15, 15), {1: "S1", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (4, 15), {1: "C", 2: "S2"}, silk=None)
    pcb.comp("R4", "Chip", (15, 4), {1: "S2", 2: "D"}, silk=None)
    pcb.diff_pairs = [("S1", "S2")]
    board = read_board(pcb.write(tmp_path))
    d = diagnose(board, BOX, ["S1", "S2"], policy=POL)
    assert sorted(f.net for f in d.findings) == ["S1", "S2"]
    assert all(f.reason == "routable" and not f.blockers for f in d.findings) and d.conflicts() == {}
    assert d.pairs == [("S1", "S2")]
    assert {f.reason for f in diagnose(board, BOX, ["S1", "S2"], policy=POL, cap=1).findings} == {"cap_hit"}
    routes, left = route(board, ["S1", "S2"], BOX, policy=POL)
    assert left == []
    after = diagnose(apply(board, [_edit(r, POL) for r in routes]), BOX, ["S1", "S2"], policy=POL)
    assert after.findings == [] and after.pairs == []


def test_diagnosis_leaves_the_board_unchanged(tmp_path: Path) -> None:
    board = walled(tmp_path)
    before = hashlib.sha256(repr(board).encode()).hexdigest()
    diagnose(board, BOX, policy=POL)
    assert hashlib.sha256(repr(board).encode()).hexdigest() == before


def test_diagnosis_agrees_with_what_the_router_leaves_open(tmp_path: Path) -> None:
    board = walled(tmp_path, extra=True)
    lines: list[str] = []
    routes, left = route(board, ["SIG", "S2"], BOX, policy=POL, max_tries=1, partial=True, log=lines.append)
    assert left == ["SIG"] and {r.net for r in routes} == {"SIG", "S2"}
    assert any("FAIL" in line and "R5.1" in line for line in lines)
    d = diagnose(apply(board, [_edit(r, POL) for r in routes]), BOX, ["SIG", "S2"], policy=POL)
    assert {f.net for f in d.findings} == set(left)                  # S2, joined, is not there
    (f,) = d.findings
    assert f.reason in REASONS and f.reason == "enclosed_by_net"
    assert [t.ref for t in f.terminals] == ["R5.1"] and d.conflicts() == {("SIG", f.group): {"W"}}


def test_diagnosis_sees_the_route_guides_the_router_obeys(tmp_path: Path) -> None:
    """router._masks is shared: a corridor that never reaches the second pad closes it in for diagnosis too."""
    import json
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("J2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "guides.json"
    rules.write_text(json.dumps({"route_guides": {"SIG": {"corridors": [{"layer": "Top", "box": [4, 6, 9, 10]}]}}}))
    assert {f.reason for f in diagnose(board, BOX, ["SIG"], policy=POL).findings} == {"routable"}
    assert route(board, ["SIG"], BOX, policy=POL, rules=rules)[1] == ["SIG"]
    reasons = [f.reason for f in diagnose(board, BOX, ["SIG"], policy=POL, rules=rules).findings]
    assert "routable" not in reasons and "no_escape" in reasons
