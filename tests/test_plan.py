"""The plan of all nets at once (plan.py, native/plan.c) and the traces made of it."""
import dataclasses
import math
from pathlib import Path

import pytest

from makepcb import native
from makepcb.board_gates import JLCPCB_LIMITS, Layout, _pieces
from easyeda_conv.board_reader import Board, Pad
from makepcb.cleanup import FabSpace, apply
from easyeda_conv.geom import Shape, distance
from makepcb.plan import _fitted, plan, realize
from makepcb.router import Map, Policy, Route, Search, _edit, route

BOX = (0.0, 0.0, 20.0, 12.0)
pytestmark = pytest.mark.skipif(native.library() is None, reason="no C compiler")


def smd(owner, number, net, x, y, w=0.6, h=0.6, layer=0):
    pts = ((x - w / 2, y - h / 2), (x + w / 2, y - h / 2), (x + w / 2, y + h / 2), (x - w / 2, y + h / 2))
    return Pad(owner, number, net, frozenset({layer}), Shape(pts, 0.0, True), (x, y))


def board(pads, layers=(0, 1)):
    x0, y0, x1, y1 = BOX
    return Board(path=Path("made.dipxml"), source_sha256="", outline=((x0, y0), (x1, y0), (x1, y1), (x0, y1)), layers=list(layers), layer_names={0: "Top", 1: "Bottom"},
                 pads=pads, segments=[], turns=[], pours=[], texts=[], strokes=[], holes=[], ratlines=0, ratline_ends=[], clearances={},
                 silk_clearance=None, class_clearance=None, stats={})


def whole(b, nets, wide=None, planes=()):
    pol, wide = Policy(), wide or {}
    rough = plan(b, nets, BOX, policy=pol, policies=wide, planes=planes, seconds=20)
    fine = plan(b, nets, BOX, policy=pol, policies=wide, planes=planes, seconds=20, res=0.05, after=rough, slack=0.0)
    assert not any(rough.state.values()) and not any(fine.state.values())
    return fine, realize(fine, b, BOX, JLCPCB_LIMITS, pol, wide)


def crossed(n):
    """n nets whose ends stand in the opposite order on the two sides: each must pass each other on the other layer."""
    return [p for k in range(n) for p in (smd("A", str(k), f"N{k}", 3, 2 + k), smd("B", str(k), f"N{k}", 17, 1 + n - k))]


def test_crossed_nets_are_laid_whole_and_apart():
    b = board(crossed(6))
    nets = [f"N{k}" for k in range(6)]
    _plan, got = whole(b, nets, {"N2": Policy(width=0.6)})
    assert sorted(got) == nets
    after = apply(b, [_edit(r, Policy()) for rs in got.values() for r in rs])
    space, pieces = FabSpace(after, JLCPCB_LIMITS, BOX), _pieces(Layout(after), True)
    for net in nets:
        assert len({pieces[k] for k, p in enumerate(after.pads) if p.net == net and not p.via}) == 1
    for s in after.segments:
        assert space.segment_ok(s.shape, s.layer, s.net), s
    assert {s.width for s in after.segments if s.net == "N2"} >= {0.6}


def test_a_plane_nets_pads_each_get_a_via():
    b = board([*crossed(3), smd("C", "1", "GND", 10, 9), smd("C", "2", "GND", 11, 9)])
    p, got = whole(b, ["N0", "N1", "N2"], planes=("GND",))
    taps = [n for n in got if p.alias.get(n) == "GND"]
    assert sorted(taps) == ["GND#C.1", "GND#C.2"]
    assert all(sum(len(r.vias) for r in got[n]) == 1 for n in taps)


def test_the_router_takes_the_plan_and_lays_its_nets_again():
    b = board(crossed(5))
    nets = [f"N{k}" for k in range(5)]
    said = []
    routes, left = route(b, nets, BOX, policy=Policy(), search=Search(plan_seconds=10, relay=1), log=said.append)
    assert left == [] and {r.net for r in routes} == set(nets)
    assert any("polish" in line for line in said)
    space = FabSpace(apply(b, [_edit(r, Policy()) for r in routes]), JLCPCB_LIMITS, BOX)
    for r in routes:
        for a, c, layer in zip(r.points, r.points[1:], r.layers):
            assert space.segment_ok(Shape((a, c), r.width / 2), layer, r.net)


def test_the_lines_of_a_pair_stay_beside_each_other():
    """Planned side by side, each was then laid straighter for itself and they parted (the Fixture m40 board, 2026-12-22: 17 % of their way together)."""
    pads = [smd("A", "1", "USB_DP", 3, 3.0, h=0.3), smd("A", "2", "USB_DM", 3, 3.5, h=0.3), smd("B", "1", "USB_DP", 17, 8.0, h=0.3), smd("B", "2", "USB_DM", 17, 8.5, h=0.3),
            smd("K", "1", "X", 9, 5.6, w=1.5, h=4.0), smd("K", "2", "X", 9, 11.0, w=1.5, h=1.2)]
    b = board(pads)
    _, got = whole(b, ["USB_DP", "USB_DM"], wide={n: Policy(width=0.2) for n in ("USB_DP", "USB_DM")})
    segs = {n: [(p, q, lay) for r in got[n] for p, q, lay in zip(r.points, r.points[1:], r.layers)] for n in got}
    spots = [((p[0] + (q[0] - p[0]) * t / 20, p[1] + (q[1] - p[1]) * t / 20), lay, math.dist(p, q) / 20) for p, q, lay in segs["USB_DP"] for t in range(20)]
    near = sum(size for at, lay, size in spots if any(k == lay and distance(Shape((at,)), Shape((p, q))) < 0.6 for p, q, k in segs["USB_DM"]))
    assert near > 0.7 * sum(size for _, _, size in spots)


def test_a_trace_is_planned_no_wider_than_it_is():
    """Each copper size was taken one step (0.0125 mm each side) too large, and three USB-C fields of the Fixture m40 board could not be planned:
    two 0.225 mm lines 0.35 mm apart, 0.1 mm to keep, run straight beside each other."""
    b = board([smd(o, str(k), f"N{k}", x, 6 + 0.35 * k, h=0.2) for o, x in (("A", 3), ("B", 17)) for k in (0, 1)])
    assert Map(b, BOX, JLCPCB_LIMITS, 0.05).space == 0.1
    wide = {n: Policy(width=0.225) for n in ("N0", "N1")}
    fine = plan(b, ["N0", "N1"], BOX, policy=Policy(width=0.225), policies=wide, seconds=20, res=0.05, slack=0.0)
    assert [len({(layer, i) for w in fine.ways[n] for layer, i, _ in w.cells}) for n in ("N0", "N1")] == [1, 1]


def test_a_supply_drawn_again_keeps_off_the_capacitors_way_to_the_pin(tmp_path):
    """The trunk comes to R1 from above; the shorter way would run on R1's own trace to R2 and feed R2 past R1."""
    from easyeda_conv.board_reader import read_board
    from makepcb.plan import _beside_chains, settle
    from makepcb.router import Policy, Route
    from makepcb.synthetic import Pcb
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: "SUP"}, silk=None)
    pcb.comp("R2", "Chip", (12, 10), {1: "SUP", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (16, 14), {1: "SUP", 2: "Z"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    a, b, c = ({p.owner: p.at for p in board.pads if p.net == "SUP"}[k] for k in ("R1", "R2", "R3"))
    chain = Route("SUP", 0.3, [a, b], [0], [], 0.45, 0.2, chain=True)
    trunk = Route("SUP", 0.3, [c, (c[0] - 1, c[1]), (c[0] - 2, c[1] - 1), (a[0] + 1.7, c[1] - 1), (a[0] + 0.7, a[1] + 2), (a[0], a[1] + 1.3), a], [0] * 6, [], 0.45, 0.2)
    new = settle(board, [trunk, chain], (0, 0, 24, 20), {}, Policy(width=0.25))
    assert new[1] == chain and _beside_chains(board, new[0], [chain]) <= _beside_chains(board, trunk, [chain]) + 1e-6
    over = Route("SUP", 0.3, [c, (c[0] - 4, a[1]), a], [0, 0], [], 0.45, 0.2)
    assert _beside_chains(board, over, [chain]) > 1.0
    through = Route("SUP", 0.3, [c, (c[0], b[1]), b, (b[0], b[1] - 3)], [0, 0, 0], [], 0.45, 0.2)        # past the capacitor onto the pin it feeds, and on
    assert _beside_chains(board, through, [chain]) > 1.0


def test_a_via_keeps_out_of_an_area_shut_on_a_layer_not_planned_on():
    """The planner looked at the keep-outs of the layers it lays traces on; a via goes through all of them (Fixture m40, J9 pin A2, 2026-12-22)."""
    b = board([smd("A", "1", "N", 5, 6), smd("B", "1", "N", 15, 6, layer=3)], layers=(0, 1, 2, 3))
    b.layer_names.update({2: "In2", 3: "Bottom"})
    shut = Shape(((4, 1), (13, 1), (13, 11), (4, 11)), 0.0, True)
    b.keepouts.append((frozenset({1}), shut))
    b.plane_layers = frozenset({1, 2})
    fine, got = whole(b, ["N"])
    (via,) = [v for r in got["N"] for v in r.vias]
    assert distance(Shape((via,), 0.225), shut) > 0.0


def test_a_part_too_wide_at_its_pin_is_wide_only_before_it():
    """The planner does not judge a trace on its own pad: drawn as wide there as before it, it came too near the pins beside, and the whole net was
    left out of the plan (Fixture m40, J1 pin A4)."""
    pins = [smd("J", str(k), net, 10 + 0.8 * k, 3, w=0.5, h=1.2) for k, net in enumerate(("GND", "V", "CC"), -1)]
    space = FabSpace(board(pins), JLCPCB_LIMITS, BOX)
    old = Route("V", 1.0, [(10, 9), (10, 3)], [0], [], 0.45, 0.2)
    assert not space.segment_ok(Shape(((10, 9), (10, 3)), 0.5), 0, "V")
    new = _fitted(space, [old], "V", 0.2)
    assert new[0].points[0] == (10, 9) and new[-1].points[-1] == (10, 3) and all(a.points[-1] == b.points[0] for a, b in zip(new, new[1:]))
    assert all(space.segment_ok(Shape((a, b), r.width / 2), 0, "V") for r in new for a, b in zip(r.points, r.points[1:]))
    assert sum(math.dist(*r.points) for r in new if r.width == 1.0) > 4.0


def test_a_line_of_a_pair_drawn_again_stays_beside_the_other(monkeypatch):
    """Each line was drawn again by its own straightest way: the pair laid together ran apart (Fixture m40, C2_DP and C2_DM, 2026-12-22)."""
    from makepcb import plan
    b = board([smd("A", "1", "USB_DP", 2, 8), smd("B", "1", "USB_DP", 18, 8), smd("A", "2", "USB_DM", 2, 7), smd("B", "2", "USB_DM", 18, 7), smd("A", "3", "X", 2, 4), smd("B", "3", "X", 18, 4)])
    plus = Route("USB_DP", 0.25, [(2, 8), (4, 10), (16, 10), (18, 8)], [0, 0, 0], [], 0.45, 0.2)
    minus = Route("USB_DM", 0.25, [(2, 7), (4.55, 9.55), (15.45, 9.55), (18, 7)], [0, 0, 0], [], 0.45, 0.2)
    alone = Route("X", 0.25, [(2, 4), (4, 2), (16, 2), (18, 4)], [0, 0, 0], [], 0.45, 0.2)
    monkeypatch.setattr(plan, "_clean", lambda _space, r, *_: dataclasses.replace(r, points=[r.points[0], r.points[-1]], layers=[0]))
    new = plan.settle(b, [plus, minus, alone], BOX, {}, Policy(width=0.25))
    assert new[:2] == [plus, minus] and new[2].points == [(2, 4), (18, 4)]


def test_two_traces_of_a_net_without_a_pad_are_joined():
    """Copper that is no pad lets in any width: the joint is as wide as the net, not infinitely so."""
    b = apply(board([]), [_edit(Route("S", 0.25, [(x, 4), (x, 8)], [0], [], 0.45, 0.2), Policy(width=0.25)) for x in (5, 15)])
    got = plan(b, ["S"], BOX, policy=Policy(width=0.25))
    assert got is not None and got.ways["S"]


def test_a_trace_drawn_again_keeps_the_pin_its_middle_line_runs_over():
    """The four drains of a transistor: the way down runs over the edge of the third, and the bars on both sides of it graze each other with their round ends."""
    from makepcb.plan import settle
    from makepcb.spare import LINE_MM
    b = board([*(smd("Q", str(k), "+5V", x, 8, 0.8, 2.2) for k, x in enumerate((3.0, 4.27, 5.54, 6.81), 5)), smd("T", "1", "+5V", 5.515, 5.0, 1.0, 0.8)])
    routes = [Route("+5V", w, points, [0] * (len(points) - 1), [], 0.45, 0.2) for w, points in (
        (0.8, [(4.618, 8), (5.515, 7.102), (5.515, 6.16)]), (1.4, [(5.515, 6.16), (5.515, 5.268)]), (1.4, [(4.27, 8), (3.0, 8)]), (1.4, [(6.81, 8), (5.54, 8)]))]
    new = settle(b, routes, BOX, JLCPCB_LIMITS, Policy(width=0.25))
    after = apply(b, [_edit(dataclasses.replace(r, width=LINE_MM), Policy(width=0.25)) for r in new])
    pieces = _pieces(Layout(after), False)
    assert len({pieces[k] for k in range(len(b.pads))}) == 1
