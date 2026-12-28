"""The shorter line of a differential pair gets a loop (pair_match.py)."""
import math

from makepcb.board_gates import DIFFPAIR_LENGTH_MM, Layout, angles, jogs
from easyeda_conv.board_reader import read_board
from makepcb.cleanup import FabSpace, apply
from easyeda_conv.geom import Shape, distance
from makepcb.pair_match import HIGH_MM, match, together
from makepcb.router import Policy, Route, _edit
from makepcb.synthetic import Pcb


def made(tmp_path, wall=False):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: "USB_DP"}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: "USB_DP", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (4, 6), {1: "Z", 2: "USB_DM"}, silk=None)
    pcb.comp("R4", "Chip", (16, 6), {1: "USB_DM", 2: "W"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    at = {(p.owner, p.net): p.at for p in board.pads}
    a, b, c, d = at["R1", "USB_DP"], at["R2", "USB_DP"], at["R3", "USB_DM"], at["R4", "USB_DM"]
    long = [c, (c[0] + 1, c[1]), (c[0] + 2, c[1] - 1), (c[0] + 2, c[1] - 2.5), (c[0] + 3, c[1] - 3.5), (d[0] - 3, d[1] - 3.5), (d[0] - 2, d[1] - 2.5), (d[0] - 2, d[1] - 1), (d[0] - 1, d[1]), d]
    routes = [Route("USB_DP", 0.25, [a, b], [0], [], 0.45, 0.2), Route("USB_DM", 0.25, long, [0] * 9, [], 0.45, 0.2)]
    if wall:
        routes += [Route("X", 0.25, [(a[0] - 1, a[1] + s * 0.6), (b[0] + 1, b[1] + s * 0.6)], [0], [], 0.45, 0.2) for s in (1, -1)]
    return board, routes


def size(routes, net):
    return sum(math.dist(p, q) for r in routes if r.net == net for p, q in zip(r.points, r.points[1:]))


def test_the_shorter_line_gets_loops_that_keep_the_rules(tmp_path):
    board, routes = made(tmp_path)
    assert size(routes, "USB_DM") - size(routes, "USB_DP") > DIFFPAIR_LENGTH_MM
    new = match(board, routes, {})
    assert abs(size(new, "USB_DM") - size(new, "USB_DP")) < 0.01 and new[1] == routes[1]
    line = new[0]
    assert (line.points[0], line.points[-1]) == (routes[0].points[0], routes[0].points[-1])
    assert max(abs(y - line.points[0][1]) for _x, y in line.points) <= HIGH_MM + 1e-6
    space = FabSpace(apply(board, [_edit(new[1], Policy())]), {})
    assert all(space.segment_ok(Shape((p, q), line.width / 2), 0, "USB_DP") for p, q in zip(line.points, line.points[1:]))
    drawn = Layout(apply(board, [_edit(r, Policy()) for r in new]))
    assert not angles(drawn).findings and not jogs(drawn).findings


def test_without_room_the_lines_stay_as_they_are(tmp_path):
    board, routes = made(tmp_path, wall=True)
    assert match(board, routes, {}) == routes


def test_a_pair_laid_apart_is_laid_again_together(tmp_path):
    """The lines went round a net that has moved on since (Fixture m40, C1_DP and C1_DM: 42 of 68 mm apart, 2026-12-22)."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (3, 10), {1: "X", 2: "USB_DP"}, silk=None)
    pcb.comp("R2", "Chip", (17, 10), {1: "USB_DP", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (3, 8.5), {1: "Z", 2: "USB_DM"}, silk=None)
    pcb.comp("R4", "Chip", (17, 8.5), {1: "USB_DM", 2: "W"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    at = {(p.owner, p.net): p.at for p in board.pads}
    a, b, c, d = at["R1", "USB_DP"], at["R2", "USB_DP"], at["R3", "USB_DM"], at["R4", "USB_DM"]
    routes = [Route("USB_DP", 0.25, [a, (a[0] + 4, a[1] + 4), (b[0] - 4, b[1] + 4), b], [0, 0, 0], [], 0.45, 0.2),
              Route("USB_DM", 0.25, [c, (c[0] + 4, c[1] - 4), (d[0] - 4, d[1] - 4), d], [0, 0, 0], [], 0.45, 0.2)]
    new = together(board, routes, (0, 0, 20, 20), {}, Policy(width=0.25))
    beside = [r for r in new for p, q in zip(r.points, r.points[1:]) if math.dist(p, q) > 5]
    assert {r.net for r in new} == {"USB_DP", "USB_DM"} and len(beside) == 2
    gap = min(distance(Shape((p, q)), Shape((s, t))) for r in new if r.net == "USB_DP" for p, q in zip(r.points, r.points[1:]) for o in new if o.net == "USB_DM" for s, t in zip(o.points, o.points[1:]))
    assert gap < 0.6
    assert together(board, new, (0, 0, 20, 20), {}, Policy(width=0.25)) == new
