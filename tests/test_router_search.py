"""Synthetic routing regressions. No external CAD or private board required."""

from collections import Counter, deque
import dataclasses
import json

import numpy as np
import pytest

from makepcb import router
from makepcb.board_gates import run_board_gates
from easyeda_conv.board_reader import read_board
from easyeda_conv.geom import Shape, distance
from makepcb.cleanup import apply
from makepcb.router import Policy, Search, route
from makepcb.synthetic import Pcb


BOX = (0.5, 0.5, 19.5, 19.5)


def wall(lo=0, hi=20, net="SIG"):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: net}, silk=None)
    pcb.comp("R2", "Chip", (16, 8), {1: net, 2: "B"}, silk=None)
    pcb.shapes.append('<Shape Id="0" Type="Rectangle" AllLayers="Y" Layer="Route Keepout">'
                      f'<Points><Point X="9" Y="{lo}"/><Point X="11" Y="{hi}"/></Points></Shape>')
    return pcb


def test_same_failure_is_not_retried_after_refill(tmp_path, monkeypatch):
    """Neither the patience loop nor a pour check should restart the same failed search."""
    board = read_board(wall().write(tmp_path))
    monkeypatch.setattr(router, "astar", lambda *a, **kw: pytest.fail("unbroken barrier was ignored"))
    for limit in (1, 2):
        log = []
        result = route(board, ["SIG"], BOX, log=log.append, rounds=100, patience=40,
                       search=Search(unchanged_attempts=limit))
        assert result == ([], ["SIG"])
        failures = [line for line in log if "FAIL:" in line]
        assert len(failures) == limit
        assert "defer unchanged" in failures[-1] and "disconnected=" in failures[-1]


def test_changed_geometry_releases_deferred_net_but_max_tries_still_holds(tmp_path):
    pcb = wall()
    pcb.comp("R3", "Chip", (2, 4), {1: "C", 2: "OTHER"}, silk=None)
    pcb.comp("R4", "Chip", (8, 4), {1: "OTHER", 2: "D"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    for cap in (1, 8):
        log = []
        routes, left = route(board, ["SIG", "OTHER"], BOX, log=log.append, max_tries=cap)
        assert left == ["SIG"] and [r.net for r in routes] == ["OTHER"]
        assert "SIG" in log[0] and "OTHER" in log[1]
        assert sum("FAIL:" in line for line in log) == (1 if cap == 1 else 2)


def test_automatic_supply_can_still_try_distinct_width_and_via_sizes(tmp_path):
    """A declared current has narrower tries (PCB-WIDTH judges a neck by its heating); the house default has none."""
    board = read_board(wall(net="VBUS").write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"nets": {"VBUS": 2.0}}')
    tried = {}
    for name, given in (("declared", rules), ("default", None)):
        log = []
        assert route(board, ["VBUS"], BOX, rules=given, policy=Policy(width=0.15), log=log.append) == ([], ["VBUS"])
        tried[name] = [float(line.split("width=")[1].split(",")[0]) for line in log if "FAIL:" in line]
    assert len(tried["declared"]) > 1 and tried["declared"] == sorted(set(tried["declared"]), reverse=True)
    assert tried["declared"][-1] == 0.15
    # PCB-WIDTH fails any segment of such a net under 0.5 mm and the route guard then turns down the whole plan
    assert tried["default"] == [0.5]


def test_missing_layer_never_loops_and_does_not_claim_a_connection(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None, side="Bottom")
    board = read_board(pcb.write(tmp_path))
    log = []
    assert route(board, ["SIG"], BOX, policy=Policy(layers=(0,)), log=log.append) == ([], ["SIG"])
    assert len(log) == 1 and "allowed layers" in log[0]


def test_only_explicit_escalation_can_go_around_long_keepout(tmp_path):
    board = read_board(wall(4, 12).write(tmp_path))
    log = []
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3)
    assert route(board, ["SIG"], BOX, policy=pol, search=Search(escalate=False),
                 log=log.append) == ([], ["SIG"])
    assert "local-cut=" in log[-1] and "full=" not in log[-1]
    routes, left = route(board, ["SIG"], BOX, policy=pol, log=log.append, budget=70_000)
    assert not left and len(routes) == 1 and "full=1" in log[-1]
    after = apply(board, [router._edit(r, pol) for r in routes])
    gates = {g.id: g.status for g in run_board_gates(after, refill=True)}
    assert all(gates[g] == "PASS" for g in ("PCB-UNROUTED", "PCB-CLEARANCE", "PCB-STUB"))


def test_preflight_uses_inner_obstacles_but_allows_same_layer_escape(tmp_path):
    pcb = Pcb()
    pcb.layer_names = ["Top", "Inner", "Bottom"]
    # 0.5 mm pitch; a buried track blocks every local drill, but not our top track.
    pcb.comp("U1", "Pair", (6, 10), {1: "OTHER", 2: "SIG"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "SIG", 2: "NC"}, silk=None)
    pcb.trace("BLOCK", [(3, 10), (9, 10, 1, 5.0)])
    board = read_board(pcb.write(tmp_path))
    log = []
    routes, left = route(board, ["SIG"], BOX, policy=Policy(layers=(0, 2)), log=log.append)
    assert "preflight U1.2: no reachable via" in log[0] and "advisory" in log[0]
    assert routes and not left and all(not r.vias and set(r.layers) == {0} for r in routes)
    assert "pads-checked=1" in log[-1]


@pytest.mark.parametrize("search", [Search(power_first=True), Search(priority_nets=("VBUS",))])
def test_priority_power_route_cannot_be_ripped_up_by_ordinary_signal(tmp_path, search):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (3, 10), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (17, 10), {1: "SIG", 2: "B"}, silk=None)
    pcb.comp("P1", "Chip", (9, 5.25), {1: "C", 2: "VBUS"}, silk=None)
    pcb.comp("P2", "Chip", (9, 14.75), {1: "D", 2: "VBUS"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    log = []
    routes, left = route(board, ["SIG", "VBUS"], (1, 5, 19, 15), policy=Policy(layers=(0,)),
                         log=log.append, search=search)
    assert "VBUS" in log[0] and "ok " in log[0]
    assert [r.net for r in routes] == ["VBUS"] and left == ["SIG"]
    assert not any("across VBUS" in line for line in log)


def test_cli_local_limits_include_weighted_retry_and_leave_source_alone(tmp_path, capsys):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)
    board = pcb.write(tmp_path)
    original = board.read_bytes()
    out = tmp_path / "plan.json"
    args = [str(board), "--out", str(out), "--box", "0,0,20,20", "--local-only",
            "--local-budget", "5", "--verbose", "--unchanged-attempts", "1"]
    assert router.main(args) == 0
    captured = capsys.readouterr()
    assert "expanded=10" in captured.err and "budget=2" in captured.err and "full=" not in captured.err
    assert "left in pieces: ['SIG']" in captured.out and json.loads(out.read_text())["edits"] == []
    assert board.read_bytes() == original
    assert router.main([*args, "--local-margin", "nan"]) == 2
    assert router.main([*args, "--relay", "-1"]) == 2 and router.main([*args, "--plan", "-5"]) == 2


def test_cli_plans_all_nets_and_draws_them_clean(tmp_path, capsys):
    """The two nets cross: the plan takes one of them through vias, the closing step leaves nothing for the drawing gates."""
    from makepcb.board_gates import Layout, angles, appendix, jogs, pad_entry, via_joint
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 6), {1: "N1", 2: "A"}, silk=None)
    pcb.comp("R2", "Chip", (16, 14), {1: "A", 2: "N2"}, silk=None)
    pcb.comp("R3", "Chip", (4, 14), {1: "N3", 2: "B"}, silk=None)
    pcb.comp("R4", "Chip", (16, 6), {1: "B", 2: "N4"}, silk=None)
    source, out = pcb.write(tmp_path), tmp_path / "plan.json"
    assert router.main([str(source), "--out", str(out), "--box", "0,0,20,20", "--plan", "5", "--relay", "1"]) == 0
    assert "left in pieces: []" in capsys.readouterr().out
    board = Layout(apply(read_board(source), json.loads(out.read_text())["edits"]))
    assert not [f for gate in (angles, appendix, jogs, pad_entry, via_joint) for f in gate(board).findings]


def test_run_flood_matches_reference_cell_flood():
    """Differential test: random starts, holes, goals, planes and via masks on small grids."""
    rng = np.random.default_rng(583)
    for _ in range(100):
        free = rng.random((3, 8, 9)) > 0.6
        free[1] = False
        via = rng.random((8, 9)) > 0.7
        starts, goals = [(0, 0, 0), (2, 7, 0)], [(0, 7, 8), (2, 0, 8)]
        goal = np.zeros_like(free)
        for cell in goals:
            goal[cell] = True
        open_cells = free | goal
        todo = deque(starts)
        reached = set(starts)
        while todo:
            L, i, j = todo.popleft()
            neighbours = [(L, i + di, j + dj) for dj, di in router.DIRS]
            if via[i, j]:
                neighbours.append((2 - L, i, j))
            for other, ii, jj in neighbours:
                cell = other, ii, jj
                if 0 <= ii < 8 and 0 <= jj < 9 and cell not in reached and open_cells[cell]:
                    reached.add(cell)
                    todo.append(cell)
        assert router._reachable(free, starts, goal, via, [0, 2]) == bool(reached.intersection(goals))


def test_a_supply_runs_into_its_capacitors_and_on_to_the_pins(tmp_path):
    """Reviewer, 2026-12-18: "а чо он не кладет конденсаторы прям на дорожки?". The router chains C2 -> C1 -> U1's pads and brings the rest of +5V to C2 only: PCB-DECOUPLING passes."""
    from makepcb import router
    from makepcb.board_gates import decoupling
    from makepcb.cleanup import apply
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 2: "+5V", 9: "GND"}, silk=None)
    pcb.comp("C1", "Chip", (6.0, 10.25), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("C2", "Chip", (6.0, 12.0), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("R5", "Chip", (16, 4), {1: "X", 2: "+5V"}, silk=None)
    pcb.via("GND", (4.3, 10.25))
    pcb.via("GND", (4.3, 12.0))
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"nets": {"+5V": 0.5}}')
    plan, _nets, left = router.plan_route(board, (0, 0, 20, 20), nets=["+5V"], rules=rules)
    assert not left and not plan.rejected
    first, second, bar, *fingers = [e["points"] for e in plan.edits[1:]]
    assert (first, second) == ([[7.0, 12.0], [7.0, 10.25]], [[7.0, 10.25], bar[1]])         # C2, C1, the bar beside U1's pins,
    assert fingers == [[[8.35, y], [bar[0][0], y]] for y in (10.25, 9.75)]                  # and each pin from there
    c2 = next(p for p in board.pads if p.owner == "C2" and p.net == "+5V")
    assert distance(Shape((tuple(plan.edits[0]["points"][-1]),), plan.edits[0]["width"] / 2), c2.shape) <= 0.0      # the rest of the supply comes to C2,
    assert abs(plan.edits[0]["points"][-1][1] - 12.0) < 0.5                                                         # on its own line, beside the middle or on it
    assert not decoupling(apply(board, plan.edits), rules).findings


def test_an_ordinary_signal_is_never_laid_narrower_than_the_signal_width(tmp_path):
    """Run m28 (2026-12-18): with no way at 0.25 mm the router laid I2C_SDA at a 0.2 mm fall-back, PCB-WIDTH failed it
    and the route guard turned down every net of the plan. Now such a net is left in pieces and the rest is kept."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 5), {1: "A", 2: "X"}, silk=None)
    pcb.comp("R2", "Chip", (15, 5), {1: "A", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    plan, _nets, left = router.plan_route(board, (0, 0, 20, 10), nets=["A"])
    assert not plan.rejected and not left
    assert {e["width"] for e in plan.edits} == {0.25}


def test_a_capacitor_laid_before_at_its_pin_keeps_the_supply_coming_into_it(tmp_path):
    """Run m28: C76 was laid into U18's VCC pin before the router, which then brought +3V3 to the pin itself. The rest
    of the supply now comes to the capacitor."""
    from makepcb.board_gates import decoupling
    from makepcb.cleanup import apply
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"}, silk=None)
    pcb.comp("C1", "Chip", (6.0, 10.25), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("R5", "Chip", (16, 14), {1: "X", 2: "+5V"}, silk=None)
    pcb.via("GND", (4.3, 10.25))
    pcb.trace("+5V", [(7.0, 10.25), (8.35, 10.25, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"nets": {"+5V": 0.5}}')
    plan, _nets, left = router.plan_route(board, (0, 0, 20, 20), nets=["+5V"], rules=rules)
    assert not left and not plan.rejected
    assert not [f for f in decoupling(apply(board, plan.edits), rules).findings if "without" in f.message]


def test_copper_laid_at_a_pin_short_of_its_capacitor_is_still_joined(tmp_path):
    """Run m28: J8's VBUS pins ran to their vias before the router, C51 beside them unjoined. The pins' copper was taken
    for a chain laid up to C51, given a net of its own, and never joined: UP_VBUS in two pieces."""
    from makepcb.board_gates import Layout, unrouted
    from makepcb.cleanup import apply
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"}, silk=None)
    pcb.comp("C1", "Chip", (6.0, 10.25), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("R5", "Chip", (16, 16), {1: "X", 2: "+5V"}, silk=None)
    pcb.via("GND", (4.3, 10.25))
    pcb.via("+5V", (8.35, 13.0))
    pcb.trace("+5V", [(8.35, 10.25), (8.35, 13.0, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    plan, _nets, left = router.plan_route(board, (0, 0, 20, 20), nets=["+5V"])
    assert not left and not plan.rejected
    after = apply(board, plan.edits)
    assert not [f for f in unrouted(Layout(after)).findings if "+5V" in str(f.objects)]


def test_give_up_reasons_are_distinct(tmp_path):
    """Proved unreachable, expansion cap and wall clock are told apart in the stats of the failed net."""
    import re
    (tmp_path / "closed").mkdir()
    (tmp_path / "gapped").mkdir()
    closed = read_board(wall().write(tmp_path / "closed"))
    log = []
    route(closed, ["SIG"], BOX, log=log.append, max_tries=1)
    assert "fail-unreachable=" in log[-1] and "fail-cap" not in log[-1]
    gapped = read_board(wall(hi=15).write(tmp_path / "gapped"))
    log = []
    route(gapped, ["SIG"], BOX, log=log.append, max_tries=1, budget=50, search=Search(local_budget=50))
    assert "fail-cap=" in log[-1] and "budget=" in log[-1]
    stages = dict(re.findall(r"(t-[a-z]+)=([0-9.]+)", log[-1]))
    assert {"t-map", "t-refill", "t-masks", "t-search"} <= set(stages)


def test_no_path_is_an_exhausted_search_not_a_cap():
    """The flood reaches the goal, but only by leaving the pad backwards, which astar never does."""
    m = type("M", (), {"layers": [0], "res": 0.05, "ny": 1, "nx": 3})()
    free = np.zeros((1, 1, 3), bool)
    goal = np.zeros_like(free)
    goal[0, 0, 0] = True
    stats = Counter()
    assert router._search(m, free, np.zeros((1, 3), bool), [(0, 0, 1)], goal, Policy(), [0], None, None,
                          10_000, {(0, 0, 1): 4}, {}, Search(escalate=False), stats) is None
    assert stats["fail-no-path"] == 1 and stats["no-path"] == 1 and stats["fail-cap"] == 0


def test_a_deadline_stops_the_run_and_leaves_the_rest_in_pieces(tmp_path):
    import time
    board = read_board(wall(hi=15).write(tmp_path))
    log = []
    t = time.monotonic()
    routes, left = route(board, ["SIG"], BOX, log=log.append, search=Search(seconds=1e-6))
    assert time.monotonic() - t < 30
    assert (routes, left) == ([], ["SIG"]) and log == ["deadline: 1e-06 s spent, 1 net(s) waiting"]
    with pytest.raises(ValueError):
        Search(seconds=0)


def test_astar_honours_a_deadline_inside_the_search():
    m = type("M", (), {"layers": [0], "res": 0.05, "ny": 400, "nx": 400})()
    free = np.ones((1, 400, 400), bool)
    free[0, 397:, 397:] = False     # the goal walled off: astar would expand the whole grid
    goal = np.zeros_like(free)
    goal[0, 399, 399] = True
    stats = Counter()
    assert router.astar(m, free, np.zeros((400, 400), bool), [(0, 0, 0)], goal, Policy(turn_cost=50.0), [0],
                        budget=10_000_000, stats=stats, deadline=0.0) is None
    assert stats["deadline"] == 1 and stats["expanded"] == 4096 and stats["budget"] == 0


def test_a_map_with_routes_added_equals_the_map_of_the_board_with_them(tmp_path):
    """route() rasterises the board once and adds each net's other routes to a copy: what the search reads off the
    map (other nets' distance, holes, pads, keepouts) must be what a map of the routed board gives."""
    import numpy.testing as npt
    from makepcb.router import Map, Route, _edit
    pcb = wall(hi=15)
    pcb.comp("R3", "Chip", (4, 14), {1: "C", 2: "S2"}, silk=None)
    pcb.comp("R4", "Chip", (16, 3), {1: "S2", 2: "D"}, silk=None)
    pcb.trace("S3", [(2, 18), (18, 18, 1, 0.3)])
    board = read_board(pcb.write(tmp_path))
    pol = Policy(width=0.25, via_pad=0.6, via_drill=0.3, layer_dir={0: "h", 1: "v"})
    routes, left = route(board, ["SIG", "S2"], BOX, policy=pol)
    routes.append(Route("S4", 0.3, [(2.0, 2.0), (6.0, 2.0), (6.0, 6.0)], [0, 1], [(6.0, 2.0)], 0.7, 0.35))
    edits = [_edit(r, pol) for r in routes]
    assert not left
    spec = {}
    built = Map(apply(board, edits), BOX, spec)
    grown = Map(board, BOX, spec).copy()
    for e in edits:
        grown.add_edit(e)
    for net in ("SIG", "S2", "S3", "A", "nobody"):
        npt.assert_array_equal(grown.foreign(net), built.foreign(net))
    npt.assert_array_equal(grown.holes, built.holes)
    npt.assert_array_equal(grown.pads, built.pads)
    npt.assert_array_equal(grown.d1, built.d1)


def test_a_chain_goes_round_what_stands_between_the_capacitor_and_the_pin(tmp_path):
    """The Fixture m40 board, 2026-12-22: 20 of its 36 chains had no straight way from pad to pad and were left out, and the
    supply came to the pins past their capacitors."""
    from makepcb import router
    from makepcb.board_gates import decoupling
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"}, silk=None)
    pcb.comp("C1", "Chip", (5.6, 11.6), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("R5", "Chip", (16, 4), {1: "X", 2: "+5V"}, silk=None)
    for y in (8.9, 9.6, 10.3, 11.0, 11.7, 12.4, 13.1, 13.8):
        pcb.via("X", (7.5, y))
    pcb.via("GND", (3.9, 11.6))
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"nets": {"+5V": 0.5}}')
    plan, _nets, left = router.plan_route(board, (0, 0, 20, 20), nets=["+5V"], rules=rules)
    assert not left and not plan.rejected
    assert not [f for f in decoupling(apply(board, plan.edits), rules).findings if "without passing" in f.message]


def test_two_pads_all_but_on_one_line_are_joined_by_a_straight_trace(tmp_path):
    """A trace leaves the pad on the line it keeps, beside the pad's middle, and does not step aside at once (PCB-JOGS)."""
    from makepcb.board_gates import Layout, jogs
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 5), {1: "X", 2: "A"}, silk=None)
    pcb.comp("R2", "Chip", (15, 5.2), {1: "A", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    routes, left = route(board, ["A"], (0, 0, 20, 10), policy=Policy(width=0.25))
    assert not left and [len(r.points) for r in routes] == [2]
    assert not jogs(Layout(apply(board, [router._edit(r, Policy(width=0.25)) for r in routes]))).findings


def test_no_via_under_the_boards_own_silk_text(tmp_path):
    """The Fixture m40 board, 2026-12-22: ink on a via does not print, and a legend is drawn before the routing. A part's RefDes is moved later."""
    from makepcb.cleanup import INK_MM, FabSpace, board_ink
    pcb = Pcb()
    pcb.comp("R1", "Chip", (3, 5), {1: "X", 2: "A"}, silk=None)
    pcb.comp("R2", "Chip", (17, 5), {1: "A", 2: "Y"}, silk=None)
    pcb.via("GND", (1, 1))
    board = read_board(pcb.write(tmp_path))
    board.strokes.append(("Top Silk", Shape(((8, 2), (8, 8)), 0.075), "Top Silk line #1"))
    board.strokes.append(("Top Silk", Shape(((5, 2), (5, 8)), 0.075), "R1 Top Silk line"))
    assert len(board_ink(board)) == 1
    space = FabSpace(board, {})
    assert not space.via_ok((8.3, 5), 0.45, 0.2, "A") and space.via_ok((8.0 + 0.075 + 0.225 + INK_MM + 0.01, 5), 0.45, 0.2, "A")
    assert space.via_ok((5.6, 5), 0.45, 0.2, "A") and space.via_ok((5.0, 6.5), 0.45, 0.2, "A")
    routes, left = route(board, ["A"], (0, 0, 20, 10), policy=Policy(width=0.25))
    assert not left and all(distance(Shape((v,), 0.225), s) >= INK_MM - 1e-3 for r in routes for v in r.vias for s in board_ink(board))


def test_a_chain_leaves_the_pins_beside_it_a_way_out(tmp_path):
    """The Fixture m40 board, 2026-12-22: 0.5 mm of VBUS straight from a USB-C contact to its capacitor shut the SBU contact beside it in, on
    every port. Beside fine-pitch pins of other nets the chain stays narrow."""
    from makepcb import router
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "X", 2: "+5V", 3: "Y", 9: "GND"}, silk=None)
    pcb.comp("C1", "Chip", (5.4, 9.75), {1: "GND", 2: "+5V"}, silk=None)
    pcb.comp("R5", "Chip", (16, 4), {1: "Z", 2: "+5V"}, silk=None)
    pcb.comp("R6", "Chip", (16, 15), {1: "X", 2: "Y"}, silk=None)
    pcb.via("GND", (3.0, 9.75))
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"nets": {"+5V": 1.5}}')
    pol = Policy(width=0.25)
    pin = next(p for p in board.pads if p.owner == "U1" and p.number == "2")
    beside = router._ways_out(board, [pin], 0, pol.width)
    assert beside and "+5V" not in {s.net for s in beside}
    assert all(s.b[0] == s.a[0] or s.b[1] == s.a[1] for s in beside)
    chains, _work, _feeds = router._decoupling_chains(board, ["+5V"], rules, pol, {})
    laid = [Shape((tuple(a), tuple(b)), e["width"] / 2) for e in chains for a, b in zip(e["points"], e["points"][1:])]
    assert laid and all(distance(s.shape, t) >= 0.1 for s in beside for t in laid)


def test_a_via_moves_a_hair_to_end_its_traces_on_its_middle(tmp_path):
    """A bend inside a via's land is an off-centre joint (PCB-VIAJOINT): the via goes a little aside and its traces come in straight."""
    from makepcb.board_gates import Layout, via_joint
    from makepcb.cleanup import FabSpace
    from makepcb.router import Route, _snap_vias
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 5), {1: "X", 2: "A"}, silk=None)
    pcb.comp("R2", "Chip", (15, 9), {1: "A", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    a, b = (next(p.at for p in board.pads if p.owner == r and p.net == "A") for r in ("R1", "R2"))
    v = (9.0, a[1] + 0.15)
    pts = [a, (v[0] - 0.15, a[1]), v, (v[0] + 0.1, v[1] + 0.1), (v[0] + 0.1, b[1] - 1.0), (v[0] + 1.1, b[1]), b]
    rough = Route("A", 0.25, pts, [0, 0, 1, 1, 1, 1], [v], 0.45, 0.2)
    pol = Policy(width=0.25, via_pad=0.45, via_drill=0.2)
    count = lambda r: len(via_joint(Layout(apply(board, [router._edit(r, pol)]))).findings)  # noqa: E731
    assert count(rough)
    assert not count(_snap_vias(FabSpace(board, {}), rough, [p for p in board.pads if p.net == "A"], pol))


def test_a_net_is_laid_as_wide_as_it_is_asked_to_be(tmp_path):
    rules = tmp_path / "rules.json"
    feed = {"amps": 1.0, "from": ["R1.2"], "to": {"R2.1": 1.0}}
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "X", 2: "+3V3"}, silk=None)
    pcb.comp("R2", "Chip", (16, 10), {1: "+3V3", 2: "Y"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    width = {}
    for asked in (None, 0.8, 0.1):
        rules.write_text(json.dumps({"nets": {"+3V3": feed if asked is None else {**feed, "width_mm": asked}}}))
        width[asked] = router.supply_policies(board, ["+3V3"], rules)["+3V3"].width
    assert width[None] == width[0.1] < width[0.8] == 0.8          # never less than its current needs
    for asked, wide in ((0.8, 0.8), (0.1, width[None])):            # and its branches with it
        rules.write_text(json.dumps({"nets": {"+3V3": {**feed, "width_mm": asked}}}))
        branch = router.branches(board, ["+3V3"], rules)["+3V3"]
        assert abs(branch.width(1.0) - wide) < 0.011 and branch.width(0.5) < branch.width(1.0)
    rules.write_text(json.dumps({"nets": {"+3V3": {**feed, "width_mm": -1}}}))
    with pytest.raises(ValueError):
        router.supply_policies(board, ["+3V3"], rules)


def test_the_way_out_of_the_farthest_capacitor_is_shut_to_the_supply():
    from easyeda_conv.board_reader import Pad
    from easyeda_conv.geom import rectangle
    cap = Pad("C1", "1", "+3V3", frozenset({0}), rectangle((-0.5, -0.5, 0.5, 0.5)), (0.0, 0.0))
    near, far = (min(p[0] for _on, s in router._shut((0.0, 0.0), (3.0, 0.0), 0, 0.3, cap, trunk, 0.2) for p in s.points) for trunk in (0.3, 2.0))
    assert abs(near - 0.51) < 0.02                 # from the pad's edge on
    assert 0.6 < far < 0.7                         # a trunk as wide as the pad still ends on its middle


def test_the_drains_of_a_switch_are_joined_by_one_wide_bar():
    """Four 0.5 to 0.775 mm links from pin to pin carried 3 A out of Q2 of the Fixture m40 board; the capacitor stood 0.02 mm off the pin's middle."""
    from easyeda_conv.board_reader import Pad
    from easyeda_conv.geom import rectangle
    pins = [Pad("Q2", str(5 + k), "+5V", frozenset({0}), rectangle((1.27 * k - 0.4, 2.0, 1.27 * k + 0.4, 4.2)), (1.27 * k, 3.1)) for k in range(4)]
    cap = Pad("C5", "1", "+5V", frozenset({0}), rectangle((0.5, 0.0, 2.0, 1.1)), (1.25, 0.55))
    first, last, width = next(router._bars(pins, 1.37))
    assert (first, last, width) == (pins[0].at, pins[3].at, 1.37)
    foot, room = router._onto((first, last, width), cap, pins[1])
    assert foot == (1.25, 3.1) and abs(room - 0.76) < 1e-6
    assert router._onto((first, last, width), dataclasses.replace(cap, at=(6.0, 0.55)), pins[3]) is None
    assert not list(router._bars([pins[0], dataclasses.replace(pins[0], number="9")], 1.37))        # the two names of one land


def test_fine_pins_of_a_supply_get_a_finger_each_from_a_bar_beside_them():
    """1.8 A went to the four 0.2 mm pins of U8 of the Fixture m40 board by one 0.2 mm link from pin to pin."""
    from easyeda_conv.board_reader import Pad
    from easyeda_conv.geom import rectangle
    pins = [Pad("U8", str(2 + k), "+5V", frozenset({0}), rectangle((0.5 * k - 0.1, 0.0, 0.5 * k + 0.1, 0.6)), (0.5 * k, 0.3)) for k in range(4)]
    combs = list(router._combs(pins, 0.72, (0.5, 2.6)))
    assert [c[2] for c in combs] == [0.72, 0.5, 0.4, 0.3]
    for first, last, width in combs:
        assert (first[0], last[0]) == (0.0, 1.5) and first[1] == last[1] and abs(first[1] - width / 2 - 0.6 - router.FINGER_MM) < 1e-6
    assert next(router._combs(pins, 0.72, (0.5, -2.0)))[0][1] < 0.0        # on the capacitor's side
    assert not list(router._combs(pins, 0.72, (5.0, 0.3)))                 # none for a capacitor at the row's end
