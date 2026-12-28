"""Cleanup: runs laid again as 0/45/90 segments, square pad entries, nothing blocking made worse."""

from __future__ import annotations

from pathlib import Path

from makepcb.board_gates import run_board_gates
from easyeda_conv.board_reader import read_board
from makepcb.cleanup import FabSpace, Run, apply, chamfer, clean, direction
from makepcb.synthetic import Pcb


def _gates(board) -> dict[str, tuple[str, int]]:
    return {g.id: (g.status, len(g.findings)) for g in run_board_gates(board, refill=True)}


def _two_parts(pcb: Pcb) -> None:
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)    # SIG pad at (5, 4)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)  # SIG pad at (12, 12)


def test_a_staircase_becomes_straight_and_diagonal_runs(tmp_path: Path) -> None:
    pcb = Pcb()
    _two_parts(pcb)
    steps = [(5, 4)] + [(5 + k + dx, 4 + k + dy, 0, 0.25) for k in range(7) for dx, dy in ((1, 0), (1, 1))][:-1]
    steps.append((12, 12, 0, 0.25))
    pcb.trace("SIG", steps)
    board = read_board(pcb.write(tmp_path))
    edits = clean(board)
    assert len(edits) == 1
    new = [tuple(p) for p in edits[0]["new"]]
    assert all(direction(a, b) is not None for a, b in zip(new, new[1:]))
    assert len(new) <= 4                       # a straight, a diagonal and the entry, not 14 steps
    after = _gates(apply(board, edits))
    for gate in ("PCB-ANGLES", "PCB-JOGS", "PCB-UNROUTED", "PCB-STUB", "PCB-CLEARANCE", "PCB-FABLIMITS"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_a_trace_into_a_pad_corner_enters_square_and_ends_at_the_centre(tmp_path: Path) -> None:
    pcb = Pcb()
    _two_parts(pcb)
    # into R1's SIG pad over its corner, ending off its centre
    pcb.trace("SIG", [(5.3, 4.3), (9, 8, 0, 0.25), (12, 8, 0, 0.25), (12, 11.8, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert _gates(board)["PCB-PADENTRY"][0] == "FAIL"
    edits = clean(board)
    after = apply(board, edits)
    gates = _gates(after)
    assert gates["PCB-PADENTRY"][0] == "PASS" and gates["PCB-UNROUTED"][0] == "PASS"
    ends = {tuple(round(v, 3) for v in p) for e in edits for p in (e["new"][0], e["new"][-1])}
    assert (5.0, 4.0) in ends                   # the pad's centre


def test_frozen_copper_stays_as_it_is(tmp_path: Path) -> None:
    pcb = Pcb()
    _two_parts(pcb)
    pcb.trace("SIG", [(5, 4), (6, 4, 0, 0.25), (6, 5, 0, 0.25), (12, 11, 0, 0.25), (12, 12, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert clean(board)                         # there is something to clean ...
    assert clean(board, frozen=board) == []     # ... but not in copper someone else laid


def test_a_run_keeps_the_fab_gap_to_another_net(tmp_path: Path) -> None:
    """The shortcut across would pass 0.05 mm from net C's trace: the cleaned run goes round or stays."""
    pcb = Pcb()
    _two_parts(pcb)
    pcb.trace("SIG", [(5, 4), (5, 9, 0, 0.25), (12, 9, 0, 0.25), (12, 12, 0, 0.25)])
    pcb.trace("C", [(6, 4), (11, 8.6, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    after = _gates(apply(board, clean(board)))
    assert after["PCB-CLEARANCE"][0] == "PASS" and after["PCB-FABLIMITS"][0] == "PASS"
    assert after["PCB-UNROUTED"] == _gates(board)["PCB-UNROUTED"]


def test_an_entry_off_the_grid_still_runs_straight_into_the_centre(tmp_path: Path) -> None:
    """A pad centre with more decimals than the file's rounding: the entry stays on the 0/45/90 directions."""
    from makepcb.cleanup import entries
    pcb = Pcb()
    pcb.comp("U1", "Row3", (6.385293387941108, 9.85514741994198), {1: "A", 2: "SIG", 3: "B"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    pad = next(p for p in board.pads if p.owner == "U1" and p.number == "2")
    found = entries(pad, 0.1)
    assert len(found) == 4                      # both ends and both sides
    assert all(direction(e, pad.at) is not None for e, _d in found)


def test_a_right_angle_corner_is_cut_at_45_degrees_where_a_piece_fits(tmp_path: Path) -> None:
    """Owner 2026-12-18, "углы в 90 градусов!": a free corner is cut 0.5 mm back, one beside another net's copper less,
    one with no room for any piece stays; an L-shaped trace comes out of cleanup with no 90 degree corner."""
    pts = [(5, 4), (9, 4), (9, 12), (12, 12)]
    cut = {}
    for name, other in (("free", None), ("crowded", [(8.75, 4.6), (8.75, 6.0, 0, 0.25)]),
                        ("no room", [(8.85, 4.42), (8.85, 4.43, 0, 0.25)])):
        pcb = Pcb()
        _two_parts(pcb)
        if other:
            pcb.trace("X", other)
        board = read_board(pcb.write(tmp_path))
        cut[name] = chamfer(FabSpace(board, {}), Run("SIG", 0, 0.25, pts, 0, False, False),
                            [p for p in board.pads if p.net == "SIG"], pts)
    assert cut["free"] == [(5, 4), (8.5, 4), (9, 4.5), (9, 11.5), (9.5, 12), (12, 12)]
    assert cut["crowded"][1:3] == [(8.8, 4), (9, 4.2)]
    assert cut["no room"][:2] == [(5, 4), (9, 4)]
    kink = [(5, 1), (8, 4), (8.1, 4), (8.1, 8)]     # 0.1 mm piece before the corner, too short to cut: it goes
    assert chamfer(FabSpace(board, {}), Run("SIG", 0, 0.25, kink, 0, False, False), [], kink) == \
        [(5, 1), (8.1, 4.1), (8.1, 8)]
    pcb = Pcb()
    _two_parts(pcb)
    pcb.trace("SIG", [(5, 4), (9, 4, 0, 0.25), (9, 12, 0, 0.25), (12, 12, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert _gates(board)["PCB-ANGLES"][0] == "FAIL"
    assert _gates(apply(board, clean(board)))["PCB-ANGLES"][0] == "PASS"
