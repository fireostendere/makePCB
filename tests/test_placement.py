"""Placement: parts moved on the model, free places that keep courtyards and the fab's gaps."""

from __future__ import annotations

from pathlib import Path

from makepcb.board_reader import read_board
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
