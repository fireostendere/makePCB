"""A plane pad's via stands where the pour closes round it (seat.py)."""
import dataclasses
import math

from easyeda_conv.board_reader import Pour, read_board
from makepcb.router import Policy, Route
from makepcb.seat import seat
from makepcb.synthetic import Pcb

POL = Policy(width=0.25)


def test_a_via_on_the_edge_of_its_pour_moves_into_it(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (6, 10), {1: "X", 2: "GND"}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: "GND", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    edge = ((0.3, 0.3), (23.7, 0.3), (23.7, 19.7), (0.3, 19.7))
    board = dataclasses.replace(board, pours=[Pour("GND", max(board.layers), True, "4 spoke", edge, clearance=0.35, line_width=0.2)])
    a = next(p.at for p in board.pads if p.owner == "R1" and p.net == "GND")
    b = next(p.at for p in board.pads if p.owner == "R2" and p.net == "GND")
    via = (a[0] + 1.2, a[1])
    beside = Route("SIG", 0.25, [(via[0] + 0.7, via[1])], [], [(via[0] + 0.7, via[1])], 0.45, 0.2)          # 0.25 mm from ring to ring: the pour's gap is 0.35
    tap, far = Route("GND", 0.25, [a, via], [0], [via], 0.45, 0.2), Route("GND", 0.25, [b, (b[0], b[1] + 1.2)], [0], [(b[0], b[1] + 1.2)], 0.45, 0.2)
    out = seat(board, [beside, tap, far], (0, 0, 24, 20), {}, POL)
    assert out[0] == beside and out[2] == far                       # nothing to mend there
    moved = out[1]
    assert moved.points[0] == a and moved.points[-1] == moved.vias[0] and math.dist(moved.vias[0], beside.vias[0]) >= 0.45 + 0.4
    assert seat(dataclasses.replace(board, pours=[]), [beside, tap], (0, 0, 24, 20), {}, POL) == [beside, tap]
