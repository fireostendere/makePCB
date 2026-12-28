"""Placement: parts moved on the model, free places that keep courtyards and the fab's gaps."""

from __future__ import annotations

from pathlib import Path

from easyeda_conv.board_reader import read_board
from makepcb.cleanup import apply
from makepcb.placement import courtyard, free_places
from makepcb.synthetic import Pcb


def test_a_move_turns_and_shifts_the_parts_pads(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 5), {1: "A", 2: "B"}, silk=None)      # pads at (4, 5) and (6, 5)
    board = read_board(pcb.write(tmp_path))
    after = apply(board, [{"op": "move", "ref": "R1", "dx": 2.0, "dy": 1.0, "rotate": 90.0, "about": [5, 5]}])
    at = sorted((p.number, p.at) for p in after.pads if p.owner == "R1")
    assert at == [("1", (7.0, 5.0)), ("2", (7.0, 7.0))]


def test_a_part_on_another_finds_a_free_place_nearby(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("C1", "Chip", (10, 10), {1: "VCC", 2: "GND"}, silk=None)
    pcb.comp("C2", "Chip", (8.2, 10), {1: "SIG", 2: "VCC"}, silk=None)   # on top of C1
    board = read_board(pcb.write(tmp_path))
    found = free_places(board, "C2", (8.2, 10), 3.0)
    assert found
    best = apply(board, [found[0]])
    yards = [courtyard([p for p in best.pads if p.owner == r]) for r in ("C1", "C2")]
    a, b = yards
    assert a[0] >= b[2] or b[0] >= a[2] or a[1] >= b[3] or b[1] >= a[3]   # courtyards apart


def test_a_free_place_keeps_room_for_a_soldering_iron_unless_machine_assembled(tmp_path: Path) -> None:
    """Hand soldering is the default (owner, 2026-12-18): the nearest place keeps 1 mm between the two parts' pads;
    for machine assembly the courtyards alone (0.25 mm each) set it."""
    from easyeda_conv.geom import distance
    pcb = Pcb()
    pcb.comp("C1", "Chip", (10, 10), {1: "VCC", 2: "GND"}, silk=None)
    pcb.comp("C2", "Chip", (8.2, 10), {1: "SIG", 2: "VCC"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    gap = {}
    for hand in (True, False):
        best = apply(board, [free_places(board, "C2", (8.2, 10), 3.0, hand=hand)[0]])
        gap[hand] = min(distance(p.shape, q.shape) for p in best.pads if p.owner == "C1"
                        for q in best.pads if q.owner == "C2")
    assert gap[True] >= 1.0 - 1e-6 and gap[False] < 1.0


def test_place_puts_a_part_next_to_what_it_connects_to_and_clear_of_the_rest(tmp_path: Path) -> None:
    from makepcb.placement import place
    pcb = Pcb()
    pcb.comp("U1", "Chip", (5, 5), {1: "S1", 2: "S2"}, silk=None)
    pcb.comp("R1", "Chip", (16, 16), {1: "S2", 2: "S3"}, silk=None)    # far away, connected to U1 pad 2
    pcb.comp("R2", "Chip", (16, 5), {1: "S3", 2: "S4"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    after, edits, unplaced = place(board, ["R1"], spacing=0.4, radii=(6.0,), step=0.25)
    assert unplaced == []
    assert len(edits) == 1
    r1 = [p for p in after.pads if p.owner == "R1"]
    u1_2 = next(p for p in after.pads if p.owner == "U1" and p.number == "2")
    assert min(((p.at[0] - u1_2.at[0]) ** 2 + (p.at[1] - u1_2.at[1]) ** 2) ** 0.5 for p in r1) < 4.0
    yards = {r: courtyard([p for p in after.pads if p.owner == r]) for r in ("U1", "R1", "R2")}
    a = yards["R1"]
    for r in ("U1", "R2"):
        b = yards[r]
        assert a[0] >= b[2] + 0.4 - 1e-6 or b[0] >= a[2] + 0.4 - 1e-6 or a[1] >= b[3] + 0.4 - 1e-6 \
            or b[1] >= a[3] + 0.4 - 1e-6


def test_place_keeps_parts_off_copper_left_on_the_board(tmp_path: Path) -> None:
    """After a rip-up the copper that stays (a connector's escapes) is fixed: no part lands on it."""
    from easyeda_conv.geom import distance
    from makepcb.placement import place
    pcb = Pcb()
    pcb.comp("U1", "Chip", (5, 10), {1: "S1", 2: "S2"}, silk=None)
    pcb.comp("R1", "Chip", (15, 15), {1: "S2", 2: "S3"}, silk=None)
    pcb.trace("X", [(6.0, 7.0), (6.0, 13.0, 0, 0.25)])        # another net's trace right where R1 would go
    board = read_board(pcb.write(tmp_path))
    after, edits, unplaced = place(board, ["R1"], spacing=0.2, radii=(6.0,), step=0.25)
    assert unplaced == [] and edits
    trace = next(s for s in after.segments if s.net == "X")
    assert all(distance(p.shape, trace.shape) >= 0.09 for p in after.pads if p.owner == "R1")


def test_no_free_place_lies_outside_the_outline(tmp_path: Path) -> None:
    pcb = Pcb()                                                         # a 20 x 20 mm board
    pcb.comp("C1", "Chip", (10, 10), {1: "VCC", 2: "GND"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    xs, ys = [p[0] for p in board.outline], [p[1] for p in board.outline]
    found = free_places(board, "C1", (max(xs) + 3.0, 10.0), 6.0, step=0.5)   # asked for beyond the edge
    assert found
    for place in found:
        for pad in apply(board, [place]).pads:
            if pad.owner == "C1":
                assert min(xs) < pad.at[0] < max(xs) and min(ys) < pad.at[1] < max(ys)


def test_legalize_moves_the_smaller_part_until_a_soldering_iron_fits(tmp_path: Path) -> None:
    """R3 stands 0.3 mm from U1's pads: legalize moves R3 (fewer pads), not U1, and PCB-SPACING passes after."""
    from makepcb.board_gates import spacing
    from makepcb.placement import legalize
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "A", 2: "B", 9: "GND"}, silk=None)
    pcb.comp("R3", "Chip", (6.6, 10), {1: "A", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    assert spacing(board).status == "FAIL"
    after, edits, left = legalize(board)
    assert [e["ref"] for e in edits] == ["R3"] and not left
    assert spacing(after).status == "PASS"
