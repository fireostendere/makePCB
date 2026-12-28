"""Runs slid sideways until the drawing gates find less (nudge.py)."""
import dataclasses
import math

from makepcb.board_gates import Layout, _pieces, angles, clearance, jogs, via_joint
from easyeda_conv.board_reader import read_board
from makepcb.cleanup import apply
from easyeda_conv.geom import Shape, distance
from makepcb.nudge import nudge
from makepcb.router import Policy, Route, _edit
from makepcb.synthetic import Pcb

POL = Policy(width=0.25)
BOX = (0.0, 0.0, 30.0, 20.0)


def made(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (20, 10), {1: "SIG", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    at = {p.owner: p.at for p in board.pads if p.net == "SIG"}
    return board, at["R1"], at["R2"]


def line(net, points, layers=None, vias=()):
    return Route(net, 0.25, list(points), layers or [0] * (len(points) - 1), list(vias), 0.45, 0.2)


def found(board, routes, gate):
    return len(gate(Layout(apply(board, [_edit(r, POL) for r in routes]))).findings)


def step(a, b, x, by):
    """a to b with a jog of `by` at x and back at x + 4: 45 degree steps."""
    s = math.copysign(1, by)
    return [a, (x, a[1]), (x + abs(by), a[1] + by), (x + 4, a[1] + by), (x + 4 + abs(by), a[1] + by - s * abs(by)), b]


def test_a_small_jog_is_drawn_straight(tmp_path):
    board, a, b = made(tmp_path)
    old = [line("SIG", step(a, b, 9.0, 0.3))]
    new = nudge(board, old, BOX, {}, POL)
    assert found(board, old, jogs) and not found(board, new, jogs)
    assert (new[0].points[0], new[0].points[-1]) == (a, b)


def test_a_trace_in_the_way_moves_aside(tmp_path):
    """The straight line would pass 0.15 mm from another net's trace: one gives way, and all keep the gap."""
    board, a, b = made(tmp_path)
    flat = lambda p: Shape(tuple((p.at[0] + x, p.at[1] + y) for x, y in ((-0.5, -0.1), (0.5, -0.1), (0.5, 0.1), (-0.5, 0.1))), filled=True)  # noqa: E731
    board = dataclasses.replace(board, pads=[dataclasses.replace(p, shape=flat(p)) for p in board.pads])      # no other straight line than the one between them
    other, wall = (line(net, [(9.5, a[1] + y), (12.5, a[1] + y)]) for net, y in (("Z", -0.4), ("W", 0.76)))        # the wall leaves no room for a wide step
    old = [line("SIG", step(a, b, 9.0, 0.3)), other, wall]
    new = nudge(board, old, BOX, {}, POL)
    gap = lambda rs: min(distance(Shape((p, q), 0.125), Shape((x, y), 0.125)) for p, q in zip(rs[0].points, rs[0].points[1:]) for x, y in zip(rs[1].points, rs[1].points[1:]))  # noqa: E731
    assert found(board, new, jogs) == 0 and new[1:] != old[1:]
    assert min(gap(new), gap([new[0], new[2]])) >= 0.2 and not found(board, new, clearance)


def test_a_via_beside_its_run_comes_onto_it(tmp_path):
    board, a, b = made(tmp_path)
    via = (12.0, a[1] + 0.1)
    old = [line("SIG", [a, (11.9, a[1]), via, (12.1, a[1]), b], [0, 0, 1, 1], [via]), line("SIG", [b, (b[0], b[1] + 2)])]
    new = nudge(board, old, BOX, {}, POL)
    assert found(board, new, via_joint) + found(board, new, angles) < found(board, old, via_joint) + found(board, old, angles)


def test_an_end_stays_on_its_pad_and_the_net_whole(tmp_path):
    board, a, b = made(tmp_path)
    old = [line("SIG", [a, (a[0] + 0.3, a[1] + 0.3), (b[0] - 0.3, a[1] + 0.3), b])]
    (new,) = nudge(board, old, BOX, {}, POL)
    pads = {p.owner: p.shape for p in board.pads if p.net == "SIG"}
    assert distance(Shape((new.points[0],)), pads["R1"]) <= 0 and distance(Shape((new.points[-1],)), pads["R2"]) <= 0
    laid = apply(board, [_edit(new, POL)])
    piece = _pieces(Layout(laid), False)
    assert len({piece[i] for i, p in enumerate(laid.pads) if p.net == "SIG"}) == 1


def test_a_run_too_short_to_see_does_not_hide_a_square_corner(tmp_path):
    board, a, b = made(tmp_path)
    old = [line("SIG", [a, (12.0, a[1]), (12.005, a[1] + 0.005), (12.005, a[1] + 2.0), (14.0, a[1] + 2.0)])]
    (new,) = nudge(board, old, BOX, {}, POL)
    runs = [(q[0] - p[0], q[1] - p[1]) for p, q in zip(new.points, new.points[1:])]
    assert min(math.hypot(*r) for r in runs) > 0.1
    assert all(u[0] * v[0] + u[1] * v[1] > 0.1 * math.hypot(*u) * math.hypot(*v) for u, v in zip(runs, runs[1:]))


def test_two_pads_side_by_side_are_joined_straight(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 10), {1: "X", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (10, 10.5), {1: "SIG", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    a, b = (next(p.at for p in board.pads if p.net == "SIG" and p.owner == o) for o in ("R1", "R2"))
    (new,) = nudge(board, [line("SIG", [a, (7.0, a[1]), (7.0, b[1]), b])], BOX, {}, POL)
    assert len(new.points) == 2 and new.points[0][1] == new.points[1][1]
