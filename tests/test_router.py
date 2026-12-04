"""Router: pieces of a net joined by clean routes that keep the fab's limits."""

from __future__ import annotations

from pathlib import Path

from makepcb.board_gates import run_board_gates
from makepcb.board_reader import read_board
from makepcb.cleanup import apply
from makepcb.router import Policy, _edit, route
from makepcb.synthetic import Pcb


def _gates(board) -> dict[str, tuple[str, int]]:
    return {g.id: (g.status, len(g.findings)) for g in run_board_gates(board, refill=True)}


def test_two_pads_are_joined_round_another_net_with_clean_copper(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)    # SIG pad at (5, 4)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)  # SIG pad at (12, 12)
    pcb.comp("R3", "Chip", (2, 8), {1: "D", 2: "C"}, silk=None)       # net C from R3 (3, 8) ...
    pcb.comp("R4", "Chip", (18, 8), {1: "C", 2: "E"}, silk=None)      # ... to R4 (17, 8): a wall on Top
    pcb.trace("C", [(3, 8), (17, 8, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert _gates(board)["PCB-UNROUTED"][0] == "FAIL"
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and routes
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    assert after["PCB-UNROUTED"][0] == "PASS"
    for gate in ("PCB-STUB", "PCB-CLEARANCE", "PCB-FABLIMITS", "PCB-ANGLES", "PCB-PADENTRY",
                 "PCB-VIAJOINT", "PCB-JOGS", "PCB-VIAS"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_rip_takes_the_routing_in_the_window_and_leaves_frozen_copper(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)
    pcb.trace("SIG", [(5, 4), (8, 4, 0, 0.25), (8, 8, 1, 0.25, "via"), (12, 12, 0, 0.25, "via")])
    board = read_board(pcb.write(tmp_path))
    from makepcb.router import rip
    edits = rip(board, (0.5, 0.5, 19.5, 19.5))
    after = apply(board, edits)
    assert not [s for s in after.segments if s.net == "SIG"]
    assert not [p for p in after.pads if p.via and p.net == "SIG"]
    assert rip(board, (0.5, 0.5, 19.5, 19.5), frozen=board) == []


def test_a_second_net_goes_round_the_first_without_negotiating(tmp_path: Path) -> None:
    """Two nets whose straight ways cross: both join, and neither runs over the other."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)     # S1 at (5, 4)
    pcb.comp("R2", "Chip", (15, 15), {1: "S1", 2: "B"}, silk=None)   # S1 at (14, 15)
    pcb.comp("R3", "Chip", (4, 15), {1: "C", 2: "S2"}, silk=None)    # S2 at (5, 15)
    pcb.comp("R4", "Chip", (15, 4), {1: "S2", 2: "D"}, silk=None)    # S2 at (14, 4)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
    lines: list[str] = []
    routes, left = route(board, ["S1", "S2"], (0.5, 0.5, 19.5, 19.5), policy=pol, log=lines.append)
    assert left == [] and len(lines) == 2          # one pass each: nothing ripped, nothing retried
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-CLEARANCE", "PCB-FABLIMITS", "PCB-VIAS", "PCB-ANGLES"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_a_rounded_lead_in_a_tight_row_is_entered_through_its_end(tmp_path: Path) -> None:
    """QFN-like leads 0.4 mm apart with rounded ends: the only way in is the end, which counts whole."""
    pcb = Pcb()
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "SIG", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "SIG", 2: "C"}, silk=None)    # SIG at (13, 10)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.127, via_pad=0.45, via_drill=0.2)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and routes
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-PADENTRY", "PCB-CLEARANCE", "PCB-FABLIMITS"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_vias_count_when_negotiated_routes_cross() -> None:
    from makepcb.router import Route, _crosses
    a = Route("A", 0.127, [(0.0, 0.0), (1.0, 0.0)], [0])
    b = Route("B", 0.127, [(0.5, 1.0), (0.5, 2.0)], [3], vias=[(0.5, 0.2)])
    assert _crosses(a, b, 0.225, 0.09)       # B's via lands on A's trace, on another layer than B's trace


def test_routes_keep_the_guard_round_a_differential_pair(tmp_path: Path) -> None:
    """A pair runs between the two pads: the route keeps 0.15 mm from it (and its vias farther), not just the gap."""
    from makepcb.geom import Shape, distance
    from makepcb.router import PairGuard
    pcb = Pcb()
    pcb.diff_pairs = [("D_P", "D_N")]
    pcb.comp("R1", "Chip", (3, 10), {1: "A", 2: "SIG"}, silk=None)    # SIG at (4, 10)
    pcb.comp("R2", "Chip", (17, 10), {1: "SIG", 2: "B"}, silk=None)   # SIG at (16, 10)
    pcb.comp("P1", "Chip", (10, 2), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.comp("P2", "Chip", (10, 18), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.trace("D_P", [(9, 2), (9, 18, 0, 0.2)])
    pcb.trace("D_N", [(11, 2), (11, 18, 0, 0.2)])
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.2, via_pad=0.6, via_drill=0.3)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol, guard=PairGuard())
    assert left == [] and routes
    pair = [s.shape for s in board.segments if s.net in ("D_P", "D_N")]
    for r in routes:
        for (a, b), layer in zip(zip(r.points, r.points[1:]), r.layers):
            if layer == 0:
                assert min(distance(Shape((a, b), pol.width / 2), p) for p in pair) >= 0.15 - 1e-6
        for v in r.vias:
            assert min(distance(Shape((v,), pol.via_pad / 2), p) for p in pair) >= 0.15 - 1e-6


def test_a_wide_net_narrows_into_a_fine_pitch_lead(tmp_path: Path) -> None:
    """A 0.3 mm supply cannot enter a 0.22 mm lead end square: that piece goes in at 0.2, the rest stays wide."""
    pcb = Pcb()
    pcb.clearance = 0.09          # a 0.4 mm pitch row: the leads themselves are 0.18 mm apart
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "VCC", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "VCC", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["VCC"], (0.5, 0.5, 19.5, 19.5), policy=Policy(width=0.1),
                         policies={"VCC": Policy(width=0.3, via_pad=0.45, via_drill=0.2)})
    assert left == [] and routes and {r.width for r in routes} == {0.2}   # 0.2 fits the lead's 0.22 mm end
    after = _gates(apply(board, [_edit(r, Policy(width=0.3)) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-PADENTRY", "PCB-CLEARANCE"):
        assert after[gate][0] == "PASS", (gate, after[gate])



def test_a_trunk_with_a_least_width_is_left_open_where_only_a_narrower_trace_fits(tmp_path: Path) -> None:
    """The same supply told never to go below 0.3 mm: the lead stays unjoined, it is not entered at 0.2."""
    pcb = Pcb()
    pcb.clearance = 0.09
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "VCC", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "VCC", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["VCC"], (0.5, 0.5, 19.5, 19.5), policy=Policy(width=0.1),
                         policies={"VCC": Policy(width=0.3, via_pad=0.45, via_drill=0.2, min_width=0.3)})
    assert left == ["VCC"] and not routes

def test_a_via_clears_the_copper_of_a_layer_its_net_may_not_use(tmp_path: Path) -> None:
    """A via is drilled through the whole board: another net's copper on an inner layer keeps it away, though the
    route itself stays on Top and Bottom."""
    from makepcb.geom import Shape, distance
    pcb = Pcb()
    pcb.layer_names = ["Top", "Inner", "Bottom"]
    pcb.comp("R1", "Chip", (4, 10), {1: "A", 2: "SIG"}, silk=None)                    # SIG at (5, 10) on Top
    pcb.comp("R2", "Chip", (16, 10), {1: "SIG", 2: "B"}, side="Bottom", silk=None)    # SIG on Bottom
    pcb.trace("X", [(1, 10), (19, 10, 1, 6.0)])       # another net fills y 7..13 of the inner layer
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3, layers=(0, 2))
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and [v for r in routes for v in r.vias]
    inner = [s.shape for s in board.segments if s.net == "X"]
    for r in routes:
        for v in r.vias:
            assert min(distance(Shape((v,), pol.via_pad / 2), x) for x in inner) >= pcb.clearance - 1e-6


def test_an_edit_has_no_zero_length_segment() -> None:
    from makepcb.router import Route
    r = Route("A", 0.1, [(0.0, 0.0), (1.0, 0.0), (1.0, 0.0), (1.0, 1.0)], [0, 0, 3], vias=[(1.0, 0.0)])
    e = _edit(r, Policy())
    assert e["points"] == [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]] and e["layers"] == [0, 3] and e["vias"] == [[1.0, 0.0]]


def test_fanout_drops_a_ground_pad_into_its_plane_with_a_short_stub(tmp_path: Path) -> None:
    """GND poured on Bottom only: R1's top-side GND pad gets a via into it right beside the pad."""
    from makepcb.router import fanout
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10, 10), {1: "SIG", 2: "GND"}, silk=None)    # GND pad at (11, 10) on Top
    pcb.pour(1, net="GND")
    board = read_board(pcb.write(tmp_path))
    routes = fanout(board, (0.5, 0.5, 19.5, 19.5), ["GND"], policy=Policy(width=0.25, via_pad=0.6, via_drill=0.3))
    assert len(routes) == 1
    (r,) = routes
    assert r.points[0] == next(p.at for p in board.pads if p.owner == "R1" and p.number == "2")
    assert 0.5 < ((r.vias[0][0] - 11) ** 2 + (r.vias[0][1] - 10) ** 2) ** 0.5 < 1.3
    after = _gates(apply(board, [_edit(r, Policy(width=0.25, via_pad=0.6, via_drill=0.3))]))
    assert after["PCB-CLEARANCE"][0] == "PASS" and after["PCB-VIAINPAD"][0] == "PASS"


def test_a_free_way_is_laid_with_few_bends_and_no_via(tmp_path: Path) -> None:
    """Nothing in the way: one layer, at most the two bends a 45-degree leg needs."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)    # SIG pad at (5, 4)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)  # SIG pad at (12, 12)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3, layer_dir={0: "h", 1: "v"})
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and len(routes) == 1
    assert not routes[0].vias and len(routes[0].points) <= 4, routes[0].points
