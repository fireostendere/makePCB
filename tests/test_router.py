"""Router: pieces of a net joined by clean routes that keep the fab's limits."""

from __future__ import annotations

from pathlib import Path

from makepcb.board_gates import run_board_gates
from easyeda_conv.board_reader import read_board
from makepcb.cleanup import apply
from makepcb.router import Policy, Search, _edit, route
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


def test_routes_keep_the_guard_round_a_differential_pair(tmp_path: Path) -> None:
    """A pair runs between the two pads: the route keeps 0.15 mm from it (and its vias farther), not just the gap."""
    from easyeda_conv.geom import Shape, distance
    from makepcb.router import PairGuard
    pcb = Pcb()
    pcb.diff_pairs = [("D_P", "D_N")]
    pcb.comp("R1", "Chip", (3, 10), {1: "A", 2: "SIG"}, silk=None)    # SIG at (4, 10)
    pcb.comp("R2", "Chip", (17, 10), {1: "SIG", 2: "B"}, silk=None)   # SIG at (16, 10)
    pcb.comp("P1", "Chip", (10, 2), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.comp("P2", "Chip", (10, 18), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.trace("D_P", [(9, 2), (9, 18, 0, 0.2)])
    pcb.trace("D_N", [(11, 2), (11, 18, 0, 0.2)])
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.2, via_pad=0.6, via_drill=0.3)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol, guard=PairGuard())
    assert left == [] and routes
    pair = [s.shape for s in board.segments if s.net in ("D_P", "D_N")]
    for r in routes:
        for (a, b), layer in zip(zip(r.points, r.points[1:]), r.layers):
            if layer == 0:
                assert min(distance(Shape((a, b), pol.width / 2), p) for p in pair) >= 0.15 - 1e-6
        for v in r.vias:
            assert min(distance(Shape((v,), pol.via_pad / 2), p) for p in pair) >= 0.15 - 1e-6


def test_a_wide_net_narrows_into_a_fine_pitch_lead(tmp_path: Path) -> None:
    """A 0.3 mm supply cannot enter a 0.22 mm lead end square: that piece goes in as wide as the lead's end."""
    pcb = Pcb()
    pcb.clearance = 0.09          # a 0.4 mm pitch row: the leads themselves are 0.18 mm apart
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "VCC", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "VCC", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["VCC"], (0.5, 0.5, 19.5, 19.5), policy=Policy(width=0.1),
                         policies={"VCC": Policy(width=0.3, via_pad=0.45, via_drill=0.2)})
    assert left == [] and routes and {r.width for r in routes} == {0.22}   # the lead's end is 0.22 mm wide
    after = _gates(apply(board, [_edit(r, Policy(width=0.3)) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-PADENTRY", "PCB-CLEARANCE"):
        assert after[gate][0] == "PASS", (gate, after[gate])



def test_a_trunk_with_a_least_width_is_left_open_where_only_a_narrower_trace_fits(tmp_path: Path) -> None:
    """The same supply told never to go below 0.3 mm: the lead stays unjoined, it is not entered at 0.2."""
    pcb = Pcb()
    pcb.clearance = 0.09
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "VCC", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "VCC", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["VCC"], (0.5, 0.5, 19.5, 19.5), policy=Policy(width=0.1),
                         policies={"VCC": Policy(width=0.3, via_pad=0.45, via_drill=0.2, min_width=0.3)})
    assert left == ["VCC"] and not routes

def test_a_via_clears_the_copper_of_a_layer_its_net_may_not_use(tmp_path: Path) -> None:
    """A via is drilled through the whole board: another net's copper on an inner layer keeps it away, though the
    route itself stays on Top and Bottom."""
    from easyeda_conv.geom import Shape, distance
    pcb = Pcb()
    pcb.layer_names = ["Top", "Inner", "Bottom"]
    pcb.comp("R1", "Chip", (4, 10), {1: "A", 2: "SIG"}, silk=None)                    # SIG at (5, 10) on Top
    pcb.comp("R2", "Chip", (16, 10), {1: "SIG", 2: "B"}, side="Bottom", silk=None)    # SIG on Bottom
    pcb.trace("X", [(1, 10), (19, 10, 1, 6.0)])       # another net fills y 7..13 of the inner layer
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3, layers=(0, 2))
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and [v for r in routes for v in r.vias]
    inner = [s.shape for s in board.segments if s.net == "X"]
    for r in routes:
        for v in r.vias:
            assert min(distance(Shape((v,), pol.via_pad / 2), x) for x in inner) >= pcb.clearance - 1e-6


def test_an_edit_has_no_zero_length_segment() -> None:
    from makepcb.router import Route
    r = Route("A", 0.1, [(0.0, 0.0), (1.0, 0.0), (1.0, 0.0), (1.0, 1.0)], [0, 0, 3], vias=[(1.0, 0.0)])
    e = _edit(r, Policy())
    assert e["points"] == [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]] and e["layers"] == [0, 3] and e["vias"] == [[1.0, 0.0]]


def test_fanout_drops_a_ground_pad_into_its_plane_with_a_short_stub(tmp_path: Path) -> None:
    """GND poured on Bottom only: R1's top-side GND pad gets a via into it right beside the pad."""
    from makepcb.router import fanout
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10, 10), {1: "SIG", 2: "GND"}, silk=None)    # GND pad at (11, 10) on Top
    pcb.pour(1, net="GND")
    board = read_board(pcb.write(tmp_path))
    routes = fanout(board, (0.5, 0.5, 19.5, 19.5), ["GND"], policy=Policy(width=0.25, via_pad=0.6, via_drill=0.3))
    assert len(routes) == 1
    (r,) = routes
    assert r.points[0] == next(p.at for p in board.pads if p.owner == "R1" and p.number == "2")
    assert 0.5 < ((r.vias[0][0] - 11) ** 2 + (r.vias[0][1] - 10) ** 2) ** 0.5 < 1.3
    after = _gates(apply(board, [_edit(r, Policy(width=0.25, via_pad=0.6, via_drill=0.3))]))
    assert after["PCB-CLEARANCE"][0] == "PASS" and after["PCB-VIAINPAD"][0] == "PASS"


def test_a_free_way_is_laid_with_few_bends_and_no_via(tmp_path: Path) -> None:
    """Nothing in the way: one layer, at most the two bends a 45-degree leg needs."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)    # SIG pad at (5, 4)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)  # SIG pad at (12, 12)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3, layer_dir={0: "h", 1: "v"})
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and len(routes) == 1
    assert not routes[0].vias and len(routes[0].points) <= 4, routes[0].points


def test_a_differential_pair_runs_coupled_between_its_two_parts(tmp_path: Path) -> None:
    """The two nets of a pair named as one get a common way: two lines a pitch apart, each pad joined to its own."""
    import math
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 4), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.comp("U1", "Chip", (14, 15), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.comp("R3", "Chip", (9, 9), {1: "X", 2: "Y"}, silk=None)      # in the straight way between them
    pcb.diff_pairs.append(("USB_DP", "USB_DM"))                       # declared, as PCB-DIFFPAIR asks
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.2, via_pad=0.6, via_drill=0.3)
    lines: list[str] = []
    routes, left = route(board, ["USB_DM", "USB_DP"], (0.5, 0.5, 19.5, 19.5), policy=pol, log=lines.append, pairs=True)
    assert left == [] and "coupled on Top, pitch 0.45 mm" in lines[0]
    trunk = {r.net: r for r in routes[:2]}
    assert set(trunk) == {"USB_DP", "USB_DM"} and not any(r.vias for r in routes)
    # the middle of every run of one line has the other line a pitch away
    from easyeda_conv.geom import point_segment_distance
    runs = [(a, b) for a, b in zip(trunk["USB_DP"].points, trunk["USB_DP"].points[1:]) if math.dist(a, b) > 1.0]
    assert len(runs) >= 3
    for q in [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in runs]:
        near = min(point_segment_distance(q, a, b) for a, b in zip(trunk["USB_DM"].points, trunk["USB_DM"].points[1:]))
        assert math.isclose(near, 0.45, abs_tol=0.001), near
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-DIFFPAIR", "PCB-PAIRFANOUT", "PCB-CLEARANCE", "PCB-ANGLES", "PCB-APPENDIX",
                 "PCB-PADENTRY", "PCB-JOGS", "PCB-STUB"):
        assert after[gate][0] == "PASS", (gate, after[gate])
    # without the pair's way the two nets are routed as before, each on its own
    apart, left = route(board, ["USB_DM", "USB_DP"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and len(apart) == 2


def test_widths_follow_the_impedance_the_rules_ask(tmp_path: Path) -> None:
    """50 ohm on 1.6 mm FR-4 is the textbook 2.9 mm; a 90 ohm pair over 0.21 mm of prepreg gets its width and gap."""
    import json
    import math
    from makepcb.router import microstrip_width, pair_geometry
    w = microstrip_width(50.0, 1.6, 4.5)
    assert math.isclose(w, 2.91, abs_tol=0.01)
    assert math.isclose(87 / math.sqrt(4.5 + 1.41) * math.log(5.98 * 1.6 / (0.8 * w + 0.035)), 50.0, abs_tol=1e-6)
    width, gap = pair_geometry(90.0, 0.21, 4.4, 0.035, 0.127, 0.09)
    z0 = 87 / math.sqrt(4.4 + 1.41) * math.log(5.98 * 0.21 / (0.8 * width + 0.035))
    assert gap == 0.127 and math.isclose(2 * z0 * (1 - 0.48 * math.exp(-0.96 * gap / 0.21)), 90.0, abs_tol=1e-6)
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 4), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.comp("U1", "Chip", (14, 15), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"impedance": {"height_mm": 0.21, "er": 4.4, "nets": {"USB_D?": 90}}}))
    lines: list[str] = []
    routes, left = route(board, ["USB_DM", "USB_DP"], (0.5, 0.5, 19.5, 19.5), rules=rules, policies={}, log=lines.append,
                         pairs=True)
    assert left == [] and "coupled on Top" in lines[0]
    # the board's own clearance is 0.2 mm: the pair's gap, and the lines as wide as that gap asks
    assert {r.width for r in routes[:2]} == {round(pair_geometry(90.0, 0.21, 4.4, 0.035, 0.2, 0.1)[0], 3)} == {0.292}


def test_two_pins_of_one_net_side_by_side_are_joined_straight(tmp_path: Path) -> None:
    """Pins 1 and 2 of the row carry one net and share the entry point between them: the route of the second starts
    at its own pad, not at the first's (the net was called joined with the pin left open)."""
    pcb = Pcb()
    pcb.comp("U1", "Row3", (6, 10), {1: "SIG", 2: "SIG", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "SIG", 2: "C"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.127, via_pad=0.45, via_drill=0.2)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == []
    assert [(6.0, 10.0), (6.0, 10.4)] in [sorted(r.points) for r in routes]
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-CLEARANCE", "PCB-FABLIMITS", "PCB-ANGLES"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_a_long_way_over_a_free_board_is_found_when_the_budget_runs_out(tmp_path: Path) -> None:
    """Cells of equal promise fill a free board, and opening them all spends the budget before a long route's end is
    reached: the search is then made once more leaning to the goal, and the route is laid."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "SIG", 2: "A"}, silk=None)
    pcb.comp("R2", "Chip", (17, 12), {1: "B", 2: "SIG"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.127, via_pad=0.45, via_drill=0.2)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol, budget=4000)
    assert left == [] and len(routes) == 1
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    for gate in ("PCB-UNROUTED", "PCB-CLEARANCE", "PCB-ANGLES"):
        assert after[gate][0] == "PASS", (gate, after[gate])


def test_a_route_goes_round_a_route_keepout(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)     # SIG pad at (5, 8)
    pcb.comp("R2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)    # SIG pad at (15, 8)
    pcb.shapes.append('<Shape Id="0" Type="Rectangle" AllLayers="Y" Layer="Route Keepout">'
                      '<Points><Point X="9" Y="4"/><Point X="11" Y="12"/></Points></Shape>')
    board = read_board(pcb.write(tmp_path))
    assert board.keepouts
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
    routes, left = route(board, ["SIG"], (0.5, 0.5, 19.5, 19.5), policy=pol)
    assert left == [] and routes
    after = apply(board, [_edit(r, pol) for r in routes])
    half = 0.125
    for s in (s for s in after.segments if s.net == "SIG"):
        (ax, ay), (bx, by) = s.a, s.b
        outside = (max(ax, bx) <= 9 - half or min(ax, bx) >= 11 + half or max(ay, by) <= 4 - half or min(ay, by) >= 12 + half)
        assert outside, (s.a, s.b)


def test_partial_keeps_the_routes_of_a_net_with_one_walled_in_pad(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)     # SIG at (5, 4)
    pcb.comp("R2", "Chip", (13, 4), {1: "SIG", 2: "B"}, silk=None)    # SIG at (12, 4)
    pcb.comp("R5", "Chip", (10, 15), {1: "SIG", 2: "Z"}, silk=None)   # SIG at (9, 15): inside a ring on both layers
    ring = [(7.5, 13.5), (12.5, 13.5), (12.5, 16.5), (7.5, 16.5), (7.5, 13.5)]
    for layer in (0, 1):
        pcb.trace("W", [ring[0], *((x, y, layer, 0.25) for x, y in ring[1:])])
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
    box = (0.5, 0.5, 19.5, 19.5)
    routes, left = route(board, ["SIG"], box, policy=pol, max_tries=1)
    assert left == ["SIG"] and routes == []                 # all or nothing
    lines: list[str] = []
    routes, left = route(board, ["SIG"], box, policy=pol, max_tries=1, partial=True, log=lines.append)
    assert left == ["SIG"] and len(routes) == 1             # R1 to R2 is laid, R5 is named
    assert "R5.1" in lines[-1] and "1 route(s) kept" in lines[-1]
    after = _gates(apply(board, [_edit(r, pol) for r in routes]))
    assert after["PCB-CLEARANCE"][0] == "PASS"


def test_a_bend_inside_a_vias_pad_slides_out_so_the_trace_goes_straight_into_the_centre(tmp_path: Path) -> None:
    from makepcb.board_gates import JLCPCB_LIMITS
    from makepcb.cleanup import FabSpace
    from makepcb.router import _straight_in

    space = FabSpace(read_board(Pcb().write(tmp_path)), JLCPCB_LIMITS)
    via = (7.95, 12.8)       # the fixture's LED_DATA_5V, 2026-12-16: a 0.2 mm run into the via from a bend in its pad
    away = [via, (8.155, 12.8), (8.3, 12.945), (8.3, 13.55)]
    new = _straight_in(space, away, 0, 0.15, "SIG", 0.235)
    assert new is not None and [(round(x, 3), round(y, 3)) for x, y in new] == [via, (8.3, 13.15), (8.3, 13.55)]
    assert _straight_in(space, [via, (8.3, 12.8), (9.0, 12.8)], 0, 0.15, "SIG", 0.235) is None     # no bend in the pad


def test_a_signal_is_laid_round_a_converters_switching_node(tmp_path: Path) -> None:
    """Its straight way passes 1 mm above the inductor's switched pad: the router goes round without being told, with a plan and without."""
    pcb = Pcb((30.0, 24.0))
    pcb.comp("U1", "Row3", (10, 10), {1: "+5V", 2: "SW", 3: "GND"}, silk=None)
    pcb.comp("L1", "Chip", (13, 10), {1: "SW", 2: "+3V3"}, silk=None)
    pcb.comp("R1", "Chip", (3, 11.2), {1: "A", 2: "EN"}, silk=None)
    pcb.comp("R2", "Chip", (24, 11.2), {1: "EN", 2: "B"}, silk=None)
    pcb.trace("SW", [(10, 10), (12, 10, 0, 0.5)])
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.2, via_pad=0.6, via_drill=0.3)
    for search in (Search(), Search(plan_seconds=5, relay=1)):
        routes, left = route(board, ["EN"], (0.5, 0.5, 29.5, 23.5), policy=pol, search=search)
        after = _gates(apply(board, [_edit(r, pol) for r in routes]))
        assert left == [] and after["PCB-NOISE"][0] == "PASS"
