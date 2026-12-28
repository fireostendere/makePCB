"""Copper without a job goes, and nothing the net needs goes with it (spare.py)."""
import dataclasses

from makepcb.board_gates import Layout, appendix
from easyeda_conv.board_reader import Pour, read_board
from makepcb.cleanup import apply
from makepcb.router import Policy, Route, _edit
from makepcb.spare import drop, tuck
from makepcb.synthetic import Pcb

POL = Policy(width=0.25)


def made(tmp_path, net="SUP"):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: net}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: net, 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    at = {p.owner: p.at for p in board.pads if p.net == net}
    return board, at["R1"], at["R2"]


def line(net, width, points, vias=(), layers=None):
    return Route(net, width, list(points), layers or [0] * (len(points) - 1), list(vias), 0.45, 0.2)


def test_of_two_ways_the_wide_one_stays(tmp_path):
    board, a, b = made(tmp_path)
    wide = line("SUP", 1.0, [a, b])
    thin = line("SUP", 0.25, [a, (a[0] + 2, a[1] + 2), (b[0] - 2, b[1] + 2), b])
    for order in ([wide, thin], [thin, wide]):
        assert drop(board, order, POL) == [wide]


def test_an_end_past_the_last_joint_is_cut(tmp_path):
    board, a, b = made(tmp_path)
    tail = line("SUP", 0.25, [a, b, (b[0], b[1] + 3)])
    (kept,) = drop(board, [tail], POL)
    assert kept.points == [a, b]


def test_a_way_into_the_plane_is_a_job(tmp_path):
    """Neither pad is joined to the other by a trace: both reach the plane by their own vias."""
    board, a, b = made(tmp_path, "GND")
    routes = [line("GND", 0.25, [p, (p[0], p[1] + 1)], [(p[0], p[1] + 1)]) for p in (a, b)]
    plane = Pour("GND", 1, True, "4 spoke", ((0, 0), (20, 0), (20, 20), (0, 20)))
    assert drop(dataclasses.replace(board, pours=[plane]), routes, POL) == routes


def test_a_round_end_does_not_look_out_over_a_narrow_pin(tmp_path):
    board, a, b = made(tmp_path)
    from easyeda_conv.geom import Shape
    slim = Shape(tuple((b[0] + x, b[1] + y) for x, y in ((-0.1, -0.4), (0.1, -0.4), (0.1, 0.4), (-0.1, 0.4))), filled=True)
    board = dataclasses.replace(board, pads=[dataclasses.replace(p, shape=slim) if p.at == b else p for p in board.pads])
    over = lambda r: [f for f in appendix(Layout(apply(board, [_edit(r, POL)]))).findings if "past the edge" in f.message]  # noqa: E731
    was = line("SUP", 0.25, [a, b])
    (now,) = tuck(board, [was])
    assert over(was) and not over(now) and b[0] - now.points[-1][0] < 0.05


def test_a_short_piece_that_reaches_the_pad_stays(tmp_path):
    """The long trace ends beside the pad, its round end grazing it: the piece on into the pad is the joint."""
    board, a, b = made(tmp_path)
    edge = next(p.shape.box[2] for p in board.pads if p.at == a)
    beside = (edge + 0.1, a[1])
    routes = [line("SUP", 0.25, [beside, b]), line("SUP", 0.2, [a, beside])]
    assert drop(board, routes, POL) == routes


def test_the_way_through_the_capacitor_stays(tmp_path):
    board, a, b = made(tmp_path)
    chain = dataclasses.replace(line("SUP", 0.25, [a, (a[0] + 2, a[1] + 2), (b[0] - 2, b[1] + 2), b]), chain=True)
    assert drop(board, [line("SUP", 1.0, [a, b]), chain], POL) == [chain]


def test_a_supply_that_comes_to_its_capacitor_ends_there(tmp_path):
    """The trunk from R3 to R1 crosses R1's own trace to R2: cut back to the crossing it would feed R2 past R1."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: "SUP"}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: "SUP", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (8, 16), {1: "SUP", 2: "Z"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    a, b, c = ({p.owner: p.at for p in board.pads if p.net == "SUP"}[k] for k in ("R1", "R2", "R3"))
    trunk = line("SUP", 0.5, [c, (c[0], a[1]), a])
    chain = dataclasses.replace(line("SUP", 0.5, [a, b]), chain=True)
    assert drop(board, [trunk, chain], POL) == [trunk, chain]


def test_a_via_in_a_pocket_of_the_plane_joins_nothing(tmp_path):
    """R1's via stands inside a ring of another net's vias: the plane does not reach it, and the trace to R2's via stays."""
    from makepcb.spare import _in_the_plane
    pcb = Pcb()
    pcb.comp("R1", "Chip", (6, 10), {1: "X", 2: "GND"}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: "GND", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (16, 16), {1: "GND", 2: "Z"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    board = dataclasses.replace(board, pours=[Pour("GND", max(board.layers), True, "4 spoke", ((0.3, 0.3), (23.7, 0.3), (23.7, 19.7), (0.3, 19.7)), clearance=0.35, line_width=0.2)])
    a, b, c = ({p.owner: p.at for p in board.pads if p.net == "GND"}[k] for k in ("R1", "R2", "R3"))
    via = lambda net, at, to: Route(net, 0.25, [at, to], [0], [to], 0.45, 0.2)  # noqa: E731
    at = (a[0] + 1.5, a[1])
    ring = [Route("SIG", 0.25, [(at[0] + 0.7 * dx, at[1] + 0.7 * dy)], [], [(at[0] + 0.7 * dx, at[1] + 0.7 * dy)], 0.45, 0.2) for dx, dy in ((1, 0), (.7, .7), (0, 1), (-.7, .7), (-1, 0), (-.7, -.7), (0, -1), (.7, -.7))]
    routes = [*ring, via("GND", a, at), via("GND", b, (b[0], b[1] + 1)), via("GND", c, (c[0], c[1] + 1)), Route("GND", 0.25, [a, (a[0], a[1] - 3), (b[0], b[1] - 3), b], [0] * 3, [], 0.45, 0.2)]
    deep = _in_the_plane(apply(board, [_edit(r, POL) for r in routes]))["GND"]
    assert len(deep) == 2 and (round(at[0] * 100), round(at[1] * 100)) not in deep
    assert routes[-1] in drop(board, routes, POL)
