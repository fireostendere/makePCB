"""makepcb.even: a supply in one width from pad to pad, the lighter nets make room."""
import dataclasses
import json
import math

import pytest

from makepcb import native
from makepcb.board_gates import JLCPCB_LIMITS, Layout, _pieces
from makepcb.cleanup import FabSpace, apply
from makepcb.even import _squares, _takes, even
from makepcb.fatten import fatten
from easyeda_conv.geom import Shape, distance
from makepcb.router import Policy, Route, _edit, route

from test_plan import BOX, board, smd

pytestmark = pytest.mark.skipif(native.library() is None, reason="no C compiler")
POL = Policy(width=0.25, neck=1.0)


def rules(tmp_path, **nets):
    f = tmp_path / "rules.json"
    f.write_text(json.dumps({"nets": {n: dict(amps=0.4, width_mm=0.5, **{"from": a, "to": {b: 0.4}}) for n, (a, b) in nets.items()}}))
    return f


def supply(b, routes, net="+3V3"):
    after = apply(b, [_edit(r, POL) for r in routes])
    space, pieces = FabSpace(after, JLCPCB_LIMITS, BOX), _pieces(Layout(after), True)
    assert all(space.segment_ok(s.shape, s.layer, s.net) for s in after.segments)
    for n in {p.net for p in b.pads if p.net}:
        assert len({pieces[k] for k, p in enumerate(after.pads) if p.net == n and not p.via}) == 1, n
    return [r for r in routes if r.net == net and r.layers]


def necked(net="+3V3"):
    """A supply of 0.5 mm with a neck of 0.2 mm where another trace runs beside it."""
    return [Route(net, 0.5, [(3, 6), (8, 6)], [0], [], 0.45, 0.2), Route(net, 0.2, [(8, 6), (12, 6)], [0], [], 0.45, 0.2), Route(net, 0.5, [(12, 6), (17, 6)], [0], [], 0.45, 0.2)]


def test_a_signal_makes_room_for_a_supply(tmp_path):
    walls = [smd("W", str(k), f"W{k}", 10, y, 3.0, 1.0) for k, y in enumerate((8.6, 3.4))]
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 17, 6, 1, 1), smd("C", "1", "S", 7, 7), smd("D", "1", "S", 13, 7), *walls])
    routes = [*necked(), Route("S", 0.25, [(7, 7), (7.6, 6.4), (12.4, 6.4), (13, 7)], [0, 0, 0], [], 0.45, 0.2)]
    new = supply(b, even(b, routes, BOX, JLCPCB_LIMITS, POL, rules(tmp_path, **{"+3V3": ("A.1", "B.1")})))
    assert {r.width for r in new} == {0.5}


@pytest.mark.parametrize("more, wide", [(2, True), (3, False)])
def test_a_via_more_has_to_be_worth_it(tmp_path, monkeypatch, more, wide):
    """4 mm of narrow supply: a signal that takes two vias more makes room for it, one that takes three stays where it is."""
    from makepcb import even as module
    walls = [smd("W", str(k), f"W{k}", 10, y, 3.0, 1.0) for k, y in enumerate((8.6, 3.4))]
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 17, 6, 1, 1), smd("C", "1", "S", 7, 7), smd("D", "1", "S", 13, 7), *walls])
    signal = Route("S", 0.25, [(7, 7), (7.6, 6.4), (12.4, 6.4), (13, 7)], [0, 0, 0], [], 0.45, 0.2)
    again = module._again
    monkeypatch.setattr(module, "_again", lambda *a: (got := again(*a)) and [dataclasses.replace(got[0], vias=[got[0].points[0]] * more), *got[1:]])
    new = even(b, [*necked(), signal], BOX, JLCPCB_LIMITS, POL, rules(tmp_path, **{"+3V3": ("A.1", "B.1")}))
    assert ({r.width for r in new if r.net == "+3V3"} == {0.5}) is wide
    assert (signal in new) is not wide


def test_it_narrows_at_a_pin_that_takes_no_wider_and_nowhere_else(tmp_path):
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 17, 6, 1, 0.3)])
    routes = [Route("+3V3", 0.2, [(3, 6), (17, 6)], [0], [], 0.45, 0.2)]
    new = supply(b, even(b, routes, BOX, JLCPCB_LIMITS, POL, rules(tmp_path, **{"+3V3": ("A.1", "B.1")})))
    assert [r.width for r in sorted(new, key=lambda r: min(r.points)[0])] == [0.5, 0.3]
    assert sum(math.dist(*r.points[::len(r.points) - 1]) for r in new if r.width == 0.3) < 1.2


def test_a_pair_does_not_make_room(tmp_path):
    """Pads all round leave no other way, and the line beside it is one of a pair: the supply stays as it is."""
    walls = [smd("W", str(k), f"W{k}", 10, y, 4.0, h, layer) for k, (y, h, layer) in enumerate(((9.4, 5.0, 0), (2.7, 5.4, 0), (6.0, 12.0, 1)))]
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 17, 6, 1, 1), smd("C", "1", "D_P", 7, 7), smd("D", "1", "D_P", 13, 7), smd("C", "2", "D_N", 7, 8), smd("D", "2", "D_N", 13, 8), *walls])
    b = dataclasses.replace(b, diff_pairs=[("D_P", "D_N", 0.2)])
    line = Route("D_P", 0.25, [(7, 7), (7.6, 6.4), (12.4, 6.4), (13, 7)], [0, 0, 0], [], 0.45, 0.2)
    other = Route("D_N", 0.25, [(7, 8), (7.0, 11.9), (13.0, 11.9), (13, 8)], [0, 0, 0], [], 0.45, 0.2)
    got = even(b, [*necked(), line, other], BOX, JLCPCB_LIMITS, POL, rules(tmp_path, **{"+3V3": ("A.1", "B.1")}))
    assert [r for r in got if r.net == "D_P"] == [line]


def test_it_is_only_as_narrow_as_a_square_finger_and_the_bar_keeps_its_width(tmp_path):
    """A bar over fine pins with a finger to each: the bar and its last finger meet squarely and stay two widths."""
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 12, 4.5, 0.25, 1)])
    routes = [Route("+3V3", 0.5, [(3, 6), (12, 6)], [0], [], 0.45, 0.2), Route("+3V3", 0.25, [(12, 6), (12, 4.5)], [0], [], 0.45, 0.2)]
    assert even(b, routes, BOX, JLCPCB_LIMITS, POL, rules(tmp_path, **{"+3V3": ("A.1", "B.1")})) == routes


def test_the_net_by_net_part_lays_a_supply_whole_and_a_signal_round_it(tmp_path):
    """The signal lies in the only gap wide enough for the supply; there is a way round for the signal alone."""
    walls = [smd("W", str(k), f"W{k}", 10, y, 1.0, h, layer) for k, (y, h, layer) in enumerate(((9.2, 5.0, 0), (2.6, 5.0, 0), (9.2, 5.0, 1), (2.6, 5.0, 1)))]
    b = board([smd("A", "1", "+3V3", 3, 6, 1, 1), smd("B", "1", "+3V3", 17, 6, 1, 1), smd("C", "1", "S", 7, 6), smd("D", "1", "S", 13, 6), *walls])
    routes, left = route(b, ["S", "+3V3"], BOX, rules=rules(tmp_path, **{"+3V3": ("A.1", "B.1")}), policy=POL)
    assert not left and {r.width for r in supply(b, routes)} == {0.5}


def test_a_supply_does_not_grow_into_the_way_on_from_its_capacitor(tmp_path):
    """The narrow way in and the wide way out of the capacitor lie 1 mm apart: as wide as the other the way in would touch it before the capacitor."""
    b = board([smd("A", "1", "+5V", 3, 10, 0.6, 1), smd("C9", "1", "+5V", 12, 6.8, 1.1, 1.5), smd("B", "1", "+5V", 3, 3, 1, 1), smd("W", "1", "W", 11, 10, 6, 3), smd("W", "2", "W", 7.5, 9.6, 1, 2.2)])
    routes = [Route("+5V", 0.5, [(3, 10), (3, 7), (12, 7)], [0, 0], [], 0.45, 0.2), Route("+5V", 1.4, [(12, 6.8), (12, 6), (6, 6), (3, 3)], [0, 0, 0], [], 0.45, 0.2)]
    f = tmp_path / "rules.json"
    f.write_text(json.dumps({"nets": {"+5V": {"amps": 3.0, "width_mm": 1.4, "from": ["A.1"], "to": {"B.1": 3.0}}}}))
    got = [r for r in even(b, routes, BOX, JLCPCB_LIMITS, POL, f) if r.layers]
    out = [r for r in got if any(math.dist(p, (3, 3)) < 1e-6 for p in r.points)]
    way_in = [r for r in got if not any(r is o for o in out)]
    assert out and any(math.dist(p, (12, 6.8)) < 0.8 for r in way_in for p in (r.points[0], r.points[-1])) and all(distance(Shape((p, q), r.width / 2), Shape((c, d), s.width / 2)) > 0 for r in way_in for s in out for p, q in zip(r.points, r.points[1:]) for c, d in zip(s.points, s.points[1:]) if max(p[0], q[0]) < 11)


def test_a_wider_way_in_keeps_apart_from_the_way_on_from_the_capacitor(tmp_path):
    """The same two ways with nothing between them: widened for the current the way in would touch the way out before the capacitor."""
    b = board([smd("A", "1", "+5V", 3, 10, 0.6, 1), smd("C9", "1", "+5V", 12, 6.8, 1.1, 1.5), smd("C9", "2", "GND", 14, 6.8, 1.1, 1.5), smd("B", "1", "+5V", 3, 3, 1, 1), smd("B", "2", "X", 3, 1), smd("B", "3", "Y", 5, 1)])
    routes = [Route("+5V", 0.5, [(3, 10), (3, 7), (12, 7)], [0, 0], [], 0.45, 0.2), Route("+5V", 1.4, [(12, 6.8), (12, 6), (6, 6), (3, 3)], [0, 0, 0], [], 0.45, 0.2)]
    f = tmp_path / "rules.json"
    f.write_text(json.dumps({"nets": {"+5V": {"amps": 3.0, "width_mm": 1.4, "from": ["A.1"], "to": {"B.1": 3.0}}}}))
    got = [r for r in fatten(b, routes, BOX, JLCPCB_LIMITS, POL, f) if r.layers]
    out = [r for r in got if any(q[1] < 6.5 for q in r.points)]
    way_in = [r for r in got if not any(r is o for o in out)]
    assert way_in and out and all(distance(Shape((p, q), r.width / 2), Shape((c, d), s.width / 2)) > 0 for r in way_in for s in out for p, q in zip(r.points, r.points[1:]) for c, d in zip(s.points, s.points[1:]) if max(p[0], q[0]) < 11 and max(c[0], d[0]) < 11)


def test_one_width_is_no_more_of_a_resistance_where_the_current_asks_for_more(tmp_path):
    """A short way out of a pin with one tight spot: as thin as that all along it would be even, and worse."""
    b = board([smd("A", "1", "+5V", 5, 10, 0.6, 0.6), smd("B", "1", "+5V", 5, 8.2, 2, 0.8), smd("W", "1", "W", 3.6, 9.1, 2.24, 0.2), smd("W", "2", "W", 6.4, 9.1, 2.24, 0.2), smd("W", "3", "W", 3.0, 10, 2.6, 1.4), smd("W", "4", "W", 7.0, 10, 2.6, 1.4)])
    parts = [Route("+5V", w, [(5, y), (5, z)], [0], [], 0.45, 0.2) for w, y, z in ((0.57, 10, 9.5), (0.28, 9.5, 9.3), (0.2, 9.3, 8.9), (0.37, 8.9, 8.6))]
    f = tmp_path / "rules.json"
    f.write_text(json.dumps({"nets": {"+5V": {"amps": 3.0, "width_mm": 1.4, "from": ["A.1"], "to": {"B.1": 3.0}}}}))
    got = [r for r in even(b, parts, BOX, JLCPCB_LIMITS, POL, f) if r.layers]
    assert _squares(got) <= 1.03 * _squares(parts)


def test_a_pad_takes_as_much_as_the_side_the_trace_leaves_through():
    pad = smd("C9", "1", "+5V", 10, 6, 1.1, 1.5)
    assert _takes(pad, (10, 6), (5, 6)) == pytest.approx(1.5) and _takes(pad, (10, 6), (10, 2)) == pytest.approx(1.1) and _takes(pad, (10, 6), (8, 4)) == pytest.approx(1.1)
