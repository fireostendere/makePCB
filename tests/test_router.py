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
