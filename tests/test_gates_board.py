"""Each board gate on a synthetic board that passes and on one that fails for one reason."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import pytest
from makepcb.synthetic import Pcb, base_board, board_schematic, native_board_run

from makepcb import GateResult, board_gates, run_gates
from makepcb.board_gates import Layout, ipc2221_width_mm, neck_rise_c, unrouted
from easyeda_conv.board_reader import read_board


def failed(path: Path, **options: Path) -> set[str]:
    return {gate.id for gate in run_gates(path, **options)
            if gate.status in ("FAIL", "REMARK")}


def gate(path: Path, gate_id: str, **options: Path) -> GateResult:
    return next(g for g in run_gates(path, **options) if g.id == gate_id)


def messages(result: GateResult) -> str:
    return " | ".join(finding.message for finding in result.findings)


def test_the_base_board_passes_every_gate(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)
    results = run_gates(path, native=native_board_run(tmp_path / "native", path),
                        schematic=board_schematic().write(tmp_path))
    assert [g.id for g in results] == [
        "PCB-UNROUTED", "PCB-ANGLES", "PCB-WIDTH", "PCB-VIAS", "PCB-POUR", "PCB-STITCH",
        "PCB-SILK", "PCB-DIFFPAIR", "PCB-REFPLANE", "PCB-RETURNPATH", "PCB-CLEARANCE", "PCB-FAB", "PCB-FABLIMITS",
        "PCB-LANDPATTERN", "PCB-VIAINPAD",
        "PCB-THERMAL", "PCB-STUB", "PCB-APPENDIX", "PCB-PADENTRY", "PCB-SLIVER", "PCB-PIN1",
        "PCB-POUREDGE", "PCB-VIAJOINT", "PCB-JOGS", "PCB-REFDES", "PCB-PAIRFANOUT", "PCB-SPACING", "PCB-DECOUPLING",
        "PCB-NOISE", "PCB-PROTECTION", "PCB-NETLIST", "PCB-NATIVE"]
    assert {g.id: g.status for g in results if g.status != "PASS"} == {}


def test_the_reader_places_pads_as_diptrace_draws_them(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10, 10), {1: "A", 2: "B"}, angle=math.pi / 2)
    pcb.comp("R2", "Chip", (10, 15), {1: "A", 2: "B"}, side="Bottom")
    pcb.trace("A", [(1, 1), (2, 1, 0, 0.25, "via"), (3, 1, 1, 0.3)])
    board = read_board(pcb.write(tmp_path))
    at = {pad.label: pad for pad in board.pads}
    assert at["R1 pad 1"].at == pytest.approx((10, 9))  # counter-clockwise, Y up
    assert at["R1 pad 2"].at == pytest.approx((10, 11))
    assert at["R2 pad 1"].at == pytest.approx((11, 15))  # mirrored in X on the bottom side
    assert at["R2 pad 1"].layers == frozenset({1}) and at["R1 pad 1"].layers == frozenset({0})
    # A point carries the layer and width of the segment that ends in it, and its via.
    assert [(s.layer, s.width) for s in board.segments] == [(0, 0.25), (1, 0.3)]
    assert [(t.at, t.has_via) for t in board.turns] == [((2.0, 1.0), True)]


def test_the_two_nets_of_a_declared_pair_keep_its_gap(tmp_path: Path) -> None:
    """DipTrace holds a pair's DifClearance between its nets even in a class without DRC: a via
    0.17 mm from its partner fails a 0.2 mm gap though the board's clearance is 0.09."""
    pcb = base_board()
    pcb.clearance = 0.09
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.trace("LANE_P", [(2, 12), (8, 12, 0, 0.2)])
    pcb.trace("LANE_N", [(2, 12.67), (8, 12.67, 0, 0.2)])  # 0.47 mm apart: copper gap 0.27
    pcb.via("LANE_P", (10.0, 14.0))
    pcb.via("LANE_N", (10.0, 14.77))  # vias 0.6: copper gap 0.17
    found = gate(pcb.write(tmp_path), "PCB-CLEARANCE")
    assert {(f.where, f.message, f.limit) for f in found.findings} == {
        (side, "the two nets of a differential pair are closer than the pair's gap", 0.2)
        for side in ("Top", "Bottom")}  # the vias, on both layers they go through
    pairs = gate(tmp_path / "board.dipxml", "PCB-DIFFPAIR")
    assert "LANE_P / LANE_N" in pairs.numbers["lengths_mm"]


def _lanes_over(tmp_path: Path, boxes: list[tuple[float, float, float, float, int]], **pour: Any) -> GateResult:
    """A declared pair on Top, 0.5 mm apart, over a Bottom pour filled with these boxes."""
    pcb = Pcb()
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.trace("LANE_P", [(3, 10), (17, 10, 0, 0.2)])
    pcb.trace("LANE_N", [(3, 10.5), (17, 10.5, 0, 0.2)])
    pcb.pour(1, net="GND", fill=(boxes, []), **pour)
    return gate(pcb.write(tmp_path), "PCB-REFPLANE")


def test_a_pair_runs_over_unbroken_plane_copper(tmp_path: Path) -> None:
    assert _lanes_over(tmp_path, [(1, 1, 19, 19, 0)]).status == "PASS"


def test_a_pair_over_a_split_in_the_plane_fails(tmp_path: Path) -> None:
    found = _lanes_over(tmp_path, [(1, 1, 9, 19, 0), (10, 1, 19, 19, 1)])
    assert found.status == "FAIL"
    assert sorted(f.objects[0] for f in found.findings) == ["LANE_N", "LANE_P"]
    assert all("over a gap in the copper of Bottom" in f.message for f in found.findings)


def test_a_hole_narrower_than_the_lane_is_counted_not_failed(tmp_path: Path) -> None:
    found = _lanes_over(tmp_path, [(1, 1, 9.8, 19, 0), (10.05, 1, 19, 19, 1)])  # 0.15 mm
    assert found.status == "PASS" and found.numbers["centre_over_holes_mm"] > 0


def test_the_line_round_an_island_is_plane_copper_too(tmp_path: Path) -> None:
    """DipTrace ends the hatch lines short of a round clearance hole and draws the island's outline there:
    a lane beside a via at the rule's clearance is over that line, not over a gap."""
    boxes = [(1, 1, 9.8, 19, 0), (10.4, 1, 19, 19, 0)]
    assert _lanes_over(tmp_path, boxes, line_width=0.2).status == "FAIL"
    edge = [(((x, 9.0), (x, 11.5)), 0) for x in (10.0, 10.2)]
    assert _lanes_over(tmp_path, boxes, outlines=edge, line_width=0.2).status == "PASS"


def test_without_poured_copper_the_plane_is_not_judged(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.trace("LANE_P", [(3, 10), (17, 10, 0, 0.2)])
    pcb.trace("LANE_N", [(3, 10.5), (17, 10.5, 0, 0.2)])
    assert gate(pcb.write(tmp_path), "PCB-REFPLANE").status == "NOT_RUN"


def test_a_line_named_after_a_supply_is_no_supply() -> None:
    from easyeda_conv.text import SUPPLY_NAME
    assert all(SUPPLY_NAME.match(n) for n in ("+5V", "5V 2", "VBUS", "3V3", "VCC_IO"))
    assert not any(SUPPLY_NAME.match(n) for n in ("5V_EN", "VBUS_SENSE", "3V3_PG", "VIN_OK"))


def test_clearances_are_read_as_diptrace_5_3_writes_them(tmp_path: Path) -> None:
    """Layer clearances as attributes of one <ClearanceDetails/>; a net class's clearance only when
    the class asks for DRC (PerformDRC)."""
    path = base_board().write(tmp_path)
    xml = path.read_text()
    xml = re.sub(r'<LayClearance Lay="(\d)"[^>]*/>',
                 r'<LayClearance Lay="\1"><ClearanceDetails TraceToTrace="0.09" TraceToPad="0.09" '
                 r'TraceToSmd="0.09" TraceToVia="0.09"/></LayClearance>', xml)
    classes = ('<NetClasses><NetClass Id="0" PerformDRC="{}"><Name>Default</Name><LayProperties>'
               '<LayProperty Width="0.2" Clearance="0.3"/></LayProperties></NetClass></NetClasses>')
    for perform, expected in (("N", None), ("Y", 0.3)):
        path.write_text(xml.replace("<Components>", classes.format(perform) + "<Components>", 1))
        board = read_board(path)
        assert board.clearances[0]["TraceToTrace"] == 0.09 and board.class_clearance == expected


def test_pads_marked_as_joined_inside_a_part_still_need_copper(tmp_path: Path) -> None:
    """A flow-through ESD array: the line enters on one pin and leaves on its partner. DipTrace marks
    the two pads with one InternalConnection group; the data sheet may call the partner NC, so only
    a trace between them makes the net whole."""
    for strap, status in ((True, "PASS"), (False, "FAIL")):
        pcb = Pcb()
        pcb.comp("U1", "Chip", (10, 10), {1: "SIG", 2: "SIG"}, internal={1: 0, 2: 0})
        pcb.comp("R1", "Chip", (5, 10), {1: "A", 2: "SIG"})
        pcb.comp("R2", "Chip", (15, 10), {1: "SIG", 2: "B"})
        pcb.trace("SIG", [(6, 10), (9, 10, 0, 0.25)])
        pcb.trace("SIG", [(11, 10), (14, 10, 0, 0.25)])
        if strap:
            pcb.trace("SIG", [(9, 10), (11, 10, 0, 0.25)])
        layout = Layout(read_board(pcb.write(tmp_path)))
        gate = unrouted(layout)
        assert gate.status == status
        assert strap or "not copper" in gate.findings[0].message
    (tmp_path / "rules.json").write_text('{"joined_inside": ["U1", "U9"]}')   # U1's data sheet joins them
    assert [f.objects for f in unrouted(layout, tmp_path / "rules.json").findings] == [("U9",)]


def test_a_via_mark_is_drilled_only_where_copper_changes_layer(tmp_path: Path) -> None:
    """DipTrace writes ViaStyle on trace points where nothing changes layer and draws no via there."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10, 10), {1: "A", 2: "B"})
    pcb.trace("A", [(1, 1), (2, 1, 0, 0.25, "via"), (3, 1, 0, 0.25, "via"), (4, 1, 1, 0.25)])
    # (2, 1): a mark where the trace stays on Top; (3, 1): the turn to Bottom
    pcb.trace("B", [(5, 5), (6, 5, 0, 0.25, "via")])            # a mark on a free end
    board = read_board(pcb.write(tmp_path))
    marks = {p.at: p.drilled for p in board.pads if p.via}
    assert marks[(2.0, 1.0)] is False and marks[(3.0, 1.0)] is True and marks[(6.0, 5.0)] is False
    assert board.stats["via_marks_not_drilled"] == 2


def test_a_via_mark_on_an_end_in_a_pour_of_its_net_is_not_drilled(tmp_path: Path) -> None:
    """DipTrace drills no via where a trace ends in a pour of its own net on another layer: on the
    KVM board other nets' copper was poured right over seven such marks. A static via is drilled."""
    pcb = Pcb()
    pcb.trace("GND", [(5, 5), (6, 5, 0, 0.25, "via")])
    pcb.pour(1, net="GND")
    pcb.via("GND", (8.0, 5.0))
    board = read_board(pcb.write(tmp_path))
    marks = {p.at: p.drilled for p in board.pads if p.via}
    assert marks[(6.0, 5.0)] is False and marks[(8.0, 5.0)] is True


# ------------------------------------------------------------------------- PCB-FABLIMITS


def _fab_board(tmp_path: Path, via_size: tuple[float, float], trace_y: float,
               rules: dict | None = None) -> GateResult:
    """A via of net A at (10, 10) and a trace of net B passing above it at trace_y."""
    pcb = Pcb()
    pcb.clearance = 0.09
    pcb.via_size = via_size
    pcb.via("A", (10.0, 10.0))
    pcb.trace("B", [(5, trace_y), (15, trace_y, 0, 0.2)])
    path = pcb.write(tmp_path)
    kwargs = {}
    if rules is not None:
        kwargs["rules"] = tmp_path / "rules.json"
        kwargs["rules"].write_text(json.dumps(rules))
    return gate(path, "PCB-FABLIMITS", **kwargs)


def test_a_trace_too_near_a_via_hole_fails_the_fab_limits(tmp_path: Path) -> None:
    """JLCPCB keeps a trace 0.2 mm from a via's hole. A 0.38/0.2 via with 0.10 mm of copper
    between it and a trace meets the board's clearance and puts the hole 0.19 mm away."""
    found = _fab_board(tmp_path, (0.38, 0.2), 10.0 + 0.19 + 0.10 + 0.1)
    assert [f.message for f in found.findings] == ["a trace is closer to a via hole than the fab allows"]
    assert round(found.findings[0].measured, 3) == 0.19 and found.findings[0].limit == 0.2
    assert found.numbers["vias_at_extra_cost"] == 1   # a 0.2 mm drill under a 0.45 mm pad


def test_a_standard_via_with_room_passes_the_fab_limits(tmp_path: Path) -> None:
    found = _fab_board(tmp_path, (0.45, 0.3), 10.0 + 0.225 + 0.15 + 0.1)
    assert found.status == "PASS" and found.numbers["vias_at_extra_cost"] == 0


def test_two_via_holes_too_close_fail_the_fab_limits(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.via("A", (10.0, 10.0))
    pcb.via("B", (10.0, 10.45))   # 0.3 mm holes: 0.15 mm apart, JLCPCB drills 0.2
    found = gate(pcb.write(tmp_path), "PCB-FABLIMITS")
    assert "two holes are closer than the fab drills them" in messages(found)


def test_a_via_marked_on_each_trace_point_on_it_is_one_hole(tmp_path: Path) -> None:
    """DipTrace saves a via's mark on the trace that changes layer there and on each trace ending on it."""
    pcb = Pcb()
    pcb.trace("A", [(5, 10), (10, 10, 0, 0.2, "via"), (15, 10, 1, 0.2)])
    pcb.trace("A", [(10, 14), (10, 10, 0, 0.2, "via")])
    found = gate(pcb.write(tmp_path), "PCB-FABLIMITS")
    assert "two holes" not in messages(found)
    pcb.via("A", (10.0, 10.0))
    pcb.via("A", (10.0, 10.0))    # two via components on one spot are two drill hits
    assert "two holes" in messages(gate(pcb.write(tmp_path), "PCB-FABLIMITS"))


def test_pads_of_two_parts_on_one_net_that_touch_fail_the_fab_limits(tmp_path: Path) -> None:
    """Two parts placed on one spot: their pads touch, and being one net, no copper rule sees it."""
    pcb = Pcb()
    pcb.comp("C1", "Chip", (10, 10), {1: "VCC", 2: "GND"})
    pcb.comp("C2", "Chip", (8.2, 10), {1: "SIG", 2: "VCC"})   # C2 pad 2 lands on C1 pad 1
    found = gate(pcb.write(tmp_path), "PCB-FABLIMITS")
    assert "pads of two parts are closer than the fab allows" in messages(found)


def test_the_rules_file_names_another_fab_or_none(tmp_path: Path) -> None:
    y = 10.0 + 0.225 + 0.15 + 0.1
    assert _fab_board(tmp_path, (0.45, 0.3), y, {"fab": "none"}).status == "NOT_RUN"
    strict = _fab_board(tmp_path, (0.45, 0.3), y, {"fab": {"name": "strict", "trace_mm": 0.25}})
    assert [f.message for f in strict.findings] == ["trace is narrower than the fab makes"]


# ------------------------------------------------------------------------- PCB-UNROUTED


def test_a_net_without_its_trace_fails_the_unrouted_gate(tmp_path: Path) -> None:
    path = base_board(signal=False).write(tmp_path)
    assert failed(path) == {"PCB-UNROUTED"}
    finding = gate(path, "PCB-UNROUTED").findings[0]
    assert finding.objects[0] == "SIG" and "net is in 2 pieces" in finding.message


def test_ratlines_in_the_file_fail_the_unrouted_gate(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.ratlines = "<Ratline/><Ratline/>"
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-UNROUTED"}
    assert gate(path, "PCB-UNROUTED").numbers["ratlines"] == 2


@pytest.mark.parametrize(("poured", "status", "through_pour"), [(True, "PASS", 1),
                                                                (False, "FAIL", 0)])
def test_only_a_poured_pour_joins_pads(tmp_path: Path, poured, status, through_pour) -> None:
    pcb = base_board(poured=poured)
    pcb.nets["GND"] = []
    result = unrouted(Layout(read_board(pcb.write(tmp_path))))
    assert result.status == status
    assert result.numbers["joined_only_through_a_pour"] == through_pour


def as_saved(path: Path) -> GateResult:
    """PCB-UNROUTED on the fill saved in the file. These synthetic fills cover other nets'
    traces, which a run of every gate takes for a stale fill and pours anew."""
    return unrouted(Layout(read_board(path)))


def _poured(fill_top: tuple[list[tuple[float, ...]], list[tuple[float, ...]]],
            ratlines: str = "") -> Pcb:
    """The base board with GND carried by the pours alone, the top one with its fill in the
    file. The bottom fill covers the through-hole J1.2 at (4.27, 5)."""
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.pours.clear()
    pcb.pour(0, fill=fill_top)
    pcb.pour(1, fill=([(1.0, 1.0, 19.0, 19.0, 0)], []))
    pcb.ratlines = ratlines
    return pcb


def test_a_pad_the_poured_copper_does_not_reach_is_not_joined(tmp_path: Path) -> None:
    # R2.2 (GND) lies at (15, 10), its land from 14.5 to 15.5; J1.2 is a through-hole pad
    whole = ([(1.0, 1.0, 19.0, 19.0, 0)], [])
    assert as_saved(_poured(whole).write(tmp_path)).status == "PASS"
    short = ([(1.0, 1.0, 13.0, 19.0, 0)], [])  # the copper stops 1.5 mm from the land
    result = as_saved(_poured(short).write(tmp_path))
    assert result.status == "FAIL" and "net is in 2 pieces" in messages(result)
    assert result.findings[0].objects == ("GND", "R2 pad 2")
    spoke = ([(1.0, 1.0, 13.0, 19.0, 0)], [(13.0, 10.0, 15.0, 10.0, 0.3, 0)])
    assert as_saved(_poured(spoke).write(tmp_path)).status == "PASS"
    island = ([(1.0, 1.0, 13.0, 19.0, 0), (14.0, 9.0, 16.0, 11.0, 1)], [])  # copper of its own
    assert as_saved(_poured(island).write(tmp_path)).status == "FAIL"
    # a run of every gate pours the stale fill anew: the computed copper reaches the land
    result = gate(_poured(short).write(tmp_path), "PCB-UNROUTED")
    assert result.status == "PASS" and result.numbers["pour_fill"] == "computed: the saved fill is stale"


def test_a_via_the_poured_copper_does_not_reach_is_a_piece_of_its_own(tmp_path: Path) -> None:
    # DipTrace's connectivity check counts a stitching via in a pocket the fill left out as an
    # area of the net; every pad is still joined, so only the via is reported
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.pours.clear()
    for layer in (0, 1):
        pcb.pour(layer, fill=([(1.0, 1.0, 19.0, 16.0, 0)], []))
    assert as_saved(pcb.write(tmp_path)).status == "PASS"
    pcb.via("GND", (10.0, 18.0))
    result = as_saved(pcb.write(tmp_path))
    assert result.status == "FAIL" and result.numbers["loose_copper"] == 1
    assert result.findings[0].objects == ("GND", "via GND (10.00, 18.00)")
    assert "joins none of the net's pads" in messages(result)


def test_a_ratline_over_poured_copper_is_not_an_open(tmp_path: Path) -> None:
    line = '<Ratline X1="15" Y1="10" X2="4.27" Y2="5"/>'
    whole = ([(1.0, 1.0, 19.0, 19.0, 0)], [])
    result = as_saved(_poured(whole, line).write(tmp_path))
    assert result.status == "PASS"  # DipTrace leaves the ratline in the file after pouring
    assert (result.numbers["ratlines"], result.numbers["ratlines_between_joined_pads"]) == (1, 1)
    # a hidden ratline keeps the X, Y it had before its part was moved: its ends are the pads it names
    moved = '<Ratline X1="15.9" Y1="12.3" X2="4.27" Y2="5" Comp1="2" Pad1="2" Comp2="0" Pad2="2"/>'
    result = as_saved(_poured(whole, moved).write(tmp_path))
    assert result.status == "PASS" and result.numbers["ratlines_between_joined_pads"] == 1
    short = ([(1.0, 1.0, 13.0, 19.0, 0)], [])
    result = as_saved(_poured(short, line).write(tmp_path))
    assert result.status == "FAIL" and "the file holds ratlines" in messages(result)
    assert result.numbers["ratlines_between_joined_pads"] == 0
    pcb = base_board()  # pours without their fill: every ratline counts
    pcb.ratlines = line
    result = as_saved(pcb.write(tmp_path))
    assert result.status == "FAIL" and result.numbers["pours_without_their_fill_in_the_file"] == 2
    result = gate(pcb.write(tmp_path), "PCB-UNROUTED")  # unless the copper is computed
    assert result.status == "PASS" and result.numbers["ratlines_between_joined_pads"] == 1
    assert result.numbers["pour_fill"] == "computed: the file holds no poured copper"


def test_a_rounded_land_is_read_with_its_corners_cut() -> None:
    from collections import Counter
    from xml.etree import ElementTree as ET

    from easyeda_conv.board_reader import _pad_shape

    style = ET.fromstring('<PadStyle><MainStack Shape="Rectangle" Width="2" Height="1" '
                          'Corner="25"/></PadStyle>')
    ring = _pad_shape(style, Counter())
    assert isinstance(ring, list)
    # the radius is 25 % of the shorter side: the sharp corner (1, 0.5) lies 0.104 mm outside
    nearest = min(math.dist(p, (1.0, 0.5)) for p in ring)
    assert nearest == pytest.approx(0.25 * (2 ** 0.5 - 1), abs=0.005)
    assert max(x for x, _ in ring) == pytest.approx(1.0)
    assert max(y for _, y in ring) == pytest.approx(0.5)


# ------------------------------------------------------------------------- PCB-ANGLES


def test_a_trace_off_the_45_degree_directions_fails_the_angle_gate(tmp_path: Path) -> None:
    path = base_board(supply_bend=(4, 10)).write(tmp_path)
    assert failed(path) == {"PCB-ANGLES", "PCB-PADENTRY"}   # it also leaves J1.1 obliquely
    result = gate(path, "PCB-ANGLES")
    assert [f.objects for f in result.findings] == [("trace +5V #0",)]
    assert result.findings[0].measured == pytest.approx(20.58, abs=0.01)
    assert result.numbers["off_grid_mm"] == pytest.approx(5.5, abs=0.05)


def test_a_45_degree_segment_passes(tmp_path: Path) -> None:
    # the angle gate passes it; it runs into R1.1 at 45 degrees, which PCB-PADENTRY does not
    assert failed(base_board(supply_bend=(6.73, 10)).write(tmp_path)) == {"PCB-PADENTRY"}


# ------------------------------------------------------------------------- PCB-WIDTH


def test_a_narrow_supply_trace_fails_the_width_gate(tmp_path: Path) -> None:
    path = base_board(supply_width=0.25).write(tmp_path)
    assert failed(path) == {"PCB-WIDTH"}
    result = gate(path, "PCB-WIDTH")
    assert result.numbers["narrowest_mm"] == {"+5V": 0.25}
    assert (result.findings[0].measured, result.findings[0].limit) == (0.25, 0.5)
    assert "house default" in result.findings[0].message


def test_a_supply_may_neck_into_a_pin_too_narrow_for_its_width(tmp_path: Path) -> None:
    """Owner 2026-12-20: without a rules file a supply net may be narrower only within 1 mm of a pad its 0.5 mm cannot
    enter (U1.1 is 0.25 mm across); a longer neck, or one at a pad wide enough, still fails."""
    def board(cut: float, tail: list[tuple[Any, ...]] = []) -> Path:
        pcb = Pcb()
        pcb.comp("R1", "Chip", (4, 10.25), {1: "A", 2: "VBUS"}, silk=None)
        pcb.comp("U1", "Qfn", (10, 10), {1: "VBUS"}, silk=None)
        pcb.trace("VBUS", [(5, 10.25), (cut, 10.25, 0, 0.5), (8.35, 10.25, 0, 0.25), *tail])
        return pcb.write(tmp_path)

    assert gate(board(7.45), "PCB-WIDTH").status == "PASS"
    long = gate(board(6.5), "PCB-WIDTH")
    assert long.status == "FAIL" and "1 segment(s), 1.8 mm" in long.findings[0].message
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10.25), {1: "A", 2: "VBUS"}, silk=None)
    pcb.comp("R2", "Chip", (9, 10.25), {1: "VBUS", 2: "B"}, silk=None)
    pcb.trace("VBUS", [(5, 10.25), (7.4, 10.25, 0, 0.5), (8, 10.25, 0, 0.25)])
    assert gate(pcb.write(tmp_path), "PCB-WIDTH").status == "FAIL"        # R2.1 takes the full width


def test_a_supply_net_in_a_narrow_net_class_fails_the_width_gate(tmp_path: Path) -> None:
    """Owner 2026-12-20, net classes left unused: DipTrace's router and DRC go by a net's class, so a supply net's class
    lays it as wide as its current needs. +5V's traces are 0.5 mm, its class (the base's pair class) 0.2 mm."""
    path = base_board().write(tmp_path)
    assert gate(path, "PCB-WIDTH").status == "PASS"             # no class given: not judged
    path.write_text(path.read_text().replace('<Net Id="0"><Name>+5V', '<Net Id="0" NetClass="1"><Name>+5V', 1))
    result = gate(path, "PCB-WIDTH")
    assert result.status == "FAIL" and [f.objects for f in result.findings] == [("+5V", "Pair")]
    assert (result.findings[0].measured, result.findings[0].limit) == (0.2, 0.5)


def test_every_ordinary_signal_runs_at_the_one_signal_width(tmp_path: Path) -> None:
    """Reviewer, 2026-12-18: "толщина дорожек сигнальных разная". SIG at 0.15 mm on a board whose signals run 0.25 mm
    fails; the rules file's signal_width_mm sets the width."""
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (9, 12, 0, 0.15)])
    path = pcb.write(tmp_path)
    result = gate(path, "PCB-WIDTH")
    assert result.status == "FAIL" and result.numbers["signal_width_mm"] == 0.25
    assert "signal net runs 2.0 mm at 0.15 mm, not the board's one signal width 0.25 mm" in messages(result)
    rules = tmp_path / "thin.json"
    rules.write_text('{"signal_width_mm": 0.15}')
    assert "signal net runs 4.0 mm at 0.25 mm" in messages(gate(path, "PCB-WIDTH", rules=rules))


def test_a_pair_named_with_a_tail_keeps_its_own_width(tmp_path: Path) -> None:
    """Fixture Rev I, owner 2026-12-18: ESP_DP_SER / ESP_DM_SER, the USB pair past its series resistors, at the 0.28 mm
    its impedance sets, is a pair, not two signals off the 0.25 mm width. A lone *_DP_SER is not a pair."""
    assert board_gates.named_pairs({"ESP_DP_SER", "ESP_DM_SER", "USB_DP", "USB_DM", "X_DP_SER", "A_DPX", "A_DMX"}) == [
        ("ESP_DP_SER", "ESP_DM_SER"), ("USB_DP", "USB_DM")]
    pcb = base_board()
    pcb.trace("ESP_DP_SER", [(9, 10), (9, 12, 0, 0.28)])
    pcb.trace("ESP_DM_SER", [(9.5, 10), (9.5, 12, 0, 0.28)])
    assert "ESP_D" not in messages(gate(pcb.write(tmp_path), "PCB-WIDTH"))


def test_ipc_2221_gives_the_known_widths() -> None:
    assert ipc2221_width_mm(1.0, 1.0, 10.0) == pytest.approx(0.300, abs=0.003)
    assert ipc2221_width_mm(2.0, 1.0, 10.0) == pytest.approx(0.781, abs=0.005)
    assert ipc2221_width_mm(1.0, 2.0, 10.0) == pytest.approx(0.150, abs=0.002)
    assert ipc2221_width_mm(1.0, 1.0, 10.0, outer=False) > 2 * ipc2221_width_mm(1.0, 1.0, 10.0)


def _rules(folder: Path, content: object) -> Path:
    path = folder / "rules.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def test_a_rules_file_sets_the_width_by_current(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)  # +5V is 0.5 mm wide
    assert failed(path, rules=_rules(tmp_path, {"nets": {"+5V": 1.0}})) == set()
    rules = _rules(tmp_path, {"nets": {"+5*": 2.0}, "copper_oz": 1, "temperature_rise_c": 10})
    assert failed(path, rules=rules) == {"PCB-WIDTH"}
    result = gate(path, "PCB-WIDTH", rules=rules)
    assert result.findings[0].limit == pytest.approx(0.781, abs=0.005)
    assert "IPC-2221 for 2 A" in result.findings[0].message
    assert result.limits["source"] == "IPC-2221"


@pytest.mark.parametrize(("content", "said"), [
    ({"nets": {"+5V": -1}}, "must be a finite number above zero"),
    ('{"nets": {"+5V": NaN}}', "must be a finite number above zero"),
    ({"copper_oz": 1}, "it needs"),
    ({"nets": {"+5V": {"amps": 2.0, "from": ["J1.1"]}}}, '"to"'),
    ({"nets": {"+5V": {"from": ["J1.1"], "to": {"R1.1": 0}}}},
     "must be a finite number above zero"),
    ("not json", "rules file cannot be used"),
    ({"nets": {"+5V": 1.0, "VMOTOR": 3.0}}, "rule matches no net of the board"),
])
def test_a_rules_file_that_cannot_be_trusted_fails_the_width_gate(tmp_path, content, said) -> None:
    path = base_board().write(tmp_path)
    result = gate(path, "PCB-WIDTH", rules=_rules(tmp_path, content))
    assert result.status == "FAIL" and said in messages(result)


def _fed_board(neck_mm: float, tap_width: float = 0.2) -> Pcb:
    """+5V from J1.1 to R1.1 in a 1 mm trace with a 0.2 mm run in it at its end, and a thin
    tap from J1.1 to R3.1 that carries nothing to speak of."""
    pcb = base_board()
    pcb.nets["+5V"] = []
    pcb.trace("+5V", [(1.73, 5), (1.73, 10, 0, 1.0), (7 - neck_mm, 10, 0, 1.0), (7, 10, 0, 0.2)])
    pcb.comp("R3", "Chip", (8, 16), {1: "+5V", 2: "GND"})
    pcb.trace("+5V", [(1.73, 5), (1.73, 16, 0, tap_width), (7, 16, 0, tap_width)])
    pcb.trace("GND", [(9, 16), (11, 16, 0, 0.25), (11, 18, 0, 0.25)])
    return pcb


FEED = {"nets": {"+5V": {"amps": 2.0, "from": ["J1.1"], "to": {"R1.1": 2.0}}}}


def test_the_current_is_followed_from_its_source_to_its_loads(tmp_path: Path) -> None:
    path = _fed_board(neck_mm=2.0).write(tmp_path)
    assert "PCB-WIDTH" in failed(path, rules=_rules(tmp_path, {"nets": {"+5V": 2.0}}))  # the tap
    result = gate(path, "PCB-WIDTH", rules=_rules(tmp_path, FEED))
    assert result.status == "PASS"  # the thin tap to R3 carries none of the 2 A
    assert result.numbers["narrowest_on_the_path_mm"] == {"+5V": {"R1.1": 0.2}}


def test_a_short_narrow_run_passes_and_a_long_one_fails(tmp_path: Path) -> None:
    # 2 A in 0.2 mm of 1 oz copper cooled from one end: 10 K at 2.2 mm
    assert neck_rise_c(2.0, 0.2, 2.2, 1.0, 1) == pytest.approx(10.3, abs=0.2)
    assert neck_rise_c(2.0, 0.2, 2.2, 1.0, 2) == pytest.approx(10.3 / 4, abs=0.1)
    rules = _rules(tmp_path, FEED)
    assert gate(_fed_board(neck_mm=2.0).write(tmp_path), "PCB-WIDTH", rules=rules).status == "PASS"
    result = gate(_fed_board(neck_mm=4.0).write(tmp_path), "PCB-WIDTH", rules=rules)
    assert result.status == "FAIL"
    assert "K hotter than the wider copper at 1 end(s)" in messages(result)
    assert result.findings[0].measured == 0.2
    assert result.findings[0].limit == pytest.approx(0.781, abs=0.005)


def test_a_load_must_be_a_pad_of_the_net_and_joined_to_the_source(tmp_path: Path) -> None:
    pcb = _fed_board(neck_mm=2.0)
    rules = {"nets": {"+5V": {"amps": 2.0, "from": "J1.1", "to": {"R1.1": 1.0, "R9.1": 1.0}}}}
    assert "rule names no pad of this net" in messages(
        gate(pcb.write(tmp_path), "PCB-WIDTH", rules=_rules(tmp_path, rules)))
    pcb.nets["+5V"].pop()  # R3 loses its tap
    rules["nets"]["+5V"]["to"] = {"R3.1": 0.1}
    assert "no copper joins this load" in messages(
        gate(pcb.write(tmp_path), "PCB-WIDTH", rules=_rules(tmp_path, rules)))


# ------------------------------------------------------------------------- PCB-VIAS


def test_a_layer_change_without_a_via_fails_the_via_gate(tmp_path: Path) -> None:
    path = base_board(ground_via=False).write(tmp_path)
    # Nothing stitches the planes any more; the poured Top plane still joins the GND pads.
    assert failed(path) == {"PCB-VIAS", "PCB-STITCH"}
    assert gate(path, "PCB-UNROUTED").numbers["joined_only_through_a_pour"] == 1
    said = messages(gate(path, "PCB-VIAS"))
    assert "trace changes layer where there is no via" in said
    assert "traces run on both layers and the board has no via" in said


@pytest.mark.parametrize(("via_x", "expected"), [(17.0, set()), (17.4, {"PCB-VIAS"})])
def test_two_traces_on_two_layers_must_meet_on_a_via(tmp_path: Path, via_x, expected) -> None:
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.trace("GND", [(15, 10), (17, 10, 0, 0.25)])
    pcb.trace("GND", [(17, 10), (17, 6, 1, 0.25), (16, 5, 1, 0.25), (4.27, 5, 1, 0.25)])
    pcb.via("GND", (via_x, 10))
    path = pcb.write(tmp_path)
    assert failed(path) == expected
    if expected:
        assert "meet where there is no via" in messages(gate(path, "PCB-VIAS"))


def test_a_corner_of_a_trace_under_the_end_of_another_is_no_layer_change(tmp_path: Path) -> None:
    pcb = base_board()
    # a Bottom GND trace turns a corner right under R2.2 (15, 10), where the Top trace ends
    pcb.trace("GND", [(17, 5), (15, 5, 1, 0.25), (15, 10, 1, 0.25), (16, 12, 1, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-VIAS")
    assert result.status == "PASS"


# ------------------------------------------------------------------------- PCB-POUR


@pytest.mark.parametrize(("options", "said"), [
    ({"poured": False}, "Update All Copper Pours"),
    ({"spoke": "Direct"}, "not by thermal spokes"),
])
def test_an_unpoured_or_solid_pour_fails_the_pour_gate(tmp_path: Path, options, said) -> None:
    path = base_board(**options).write(tmp_path)
    assert failed(path) == {"PCB-POUR"}
    result = gate(path, "PCB-POUR")
    assert {f.where for f in result.findings} == {"Bottom", "Top"}      # a Direct pour joins the SMD pads solid too
    assert said in messages(result)


def test_pads_join_the_pour_by_spokes_unless_protection_or_the_rules_ask_for_solid(tmp_path: Path) -> None:
    def pour_gate(pour_attrs: str = "", rules: dict | None = None, **part) -> GateResult:
        pcb = base_board()
        pcb.comp(part.pop("ref", "C1"), "Chip", (8, 15), {1: "+5V", 2: "GND"}, **part)
        pcb.pours.clear()
        pcb.pour(0, attrs=pour_attrs)
        pcb.pour(1, attrs=pour_attrs)
        path = pcb.write(tmp_path)
        if rules is None:
            return gate(path, "PCB-POUR")
        (tmp_path / "rules.json").write_text(json.dumps(rules))
        return gate(path, "PCB-POUR", rules=tmp_path / "rules.json")

    direct = 'SMD_Separate="Y" SMD_Spoke="Direct"'
    assert pour_gate().status == "PASS"                            # a capacitor by spokes: the default
    result = pour_gate(direct)
    assert result.status == "FAIL" and "(C1.2, R2.2) join the pour solid: thermal spokes are the default" in messages(result)
    # a TVS diode (owner, 2026-12-18) and a pad the rules file names join solid: by the pad's own setting or the pour's
    for part in ({"ref": "D11", "value": "SMBJ5.0A"}, {"rules": {"solid_pour_joints": {"C1.2": "3 A return"}}}):
        result = pour_gate(**part)
        assert result.status == "FAIL" and "join it solid" in messages(result), part
        assert pour_gate(**part, solid=(2,)).status == "PASS"
        assert "join it solid" not in messages(pour_gate(direct, **part))    # (R2.2 is then solid by default)


def test_parts_keep_room_for_a_soldering_iron_unless_machine_assembled(tmp_path: Path) -> None:
    """Owner 2026-12-18: hand soldering by default, 1 mm between two parts' pads (1.5 mm beside a connector or a
    module); "assembly": "machine" in the rules file leaves the old courtyard remark. No part under another's body."""
    assert gate(base_board().write(tmp_path), "PCB-SPACING").status == "PASS"
    pcb = base_board()
    pcb.comp("R3", "Chip", (8, 11.3), {1: "+5V", 2: "SIG"})      # 0.3 mm under R1's pads
    path = pcb.write(tmp_path)
    result = gate(path, "PCB-SPACING")
    assert result.status == "FAIL" and [f.objects for f in result.findings] == [("R1", "R3")]
    assert "pads 0.30 mm apart: a soldering iron needs 1 mm" in messages(result)
    machine = tmp_path / "machine.json"
    machine.write_text('{"assembly": "machine"}')
    result = gate(path, "PCB-SPACING", rules=machine)
    assert result.status == "REMARK" and "courtyards overlap (a remark): pads 0.30 mm apart" in messages(result)
    pcb = base_board()
    pcb.comp("J5", "Header", (30, 30), {1: "+5V", 2: "SIG"}, silk=None)
    pcb.comp("R3", "Chip", (30, 28.4), {1: "+5V", 2: "SIG"}, silk=None)   # 1.2 mm under the header's pins
    pcb.comp("J6", "Socket", (40, 30), {1: "+5V", 2: "SIG"}, silk=None)
    pcb.comp("R4", "Chip", (40, 33.5), {1: "+5V", 2: "SIG"}, silk=None)   # under the socket's body, 2.5 mm off its pins
    result = gate(pcb.write(tmp_path), "PCB-SPACING", rules=machine)
    assert [f.objects for f in result.findings if "body" in f.message] == [("R4", "J6")] and result.status == "FAIL"
    result = gate(pcb.write(tmp_path), "PCB-SPACING")
    assert ("J5", "R3") in [f.objects for f in result.findings] and "needs 1.5 mm" in messages(result)


@pytest.mark.parametrize("x, gap", [(44.6, 0.05), (44.9, None)])
def test_a_pad_keeps_off_another_parts_body(tmp_path: Path, x: float, gap: float | None) -> None:
    """Owner 2026-12-20: C50's pad 0.06 mm short of the USB-A socket's body, its centre outside the body's box. A pad
    keeps 0.25 mm (the courtyard excess) off another part's body outline, for machine assembly too."""
    pcb = base_board()
    pcb.comp("J6", "Socket", (40, 30), {1: "+5V", 2: "SIG"}, silk=None)       # body x 37..43
    pcb.comp("R5", "Chip", (x, 32), {1: "+5V", 2: "SIG"}, silk=None)          # pad 1 from x - 1.5
    machine = tmp_path / "machine.json"
    machine.write_text('{"assembly": "machine"}')
    result = gate(pcb.write(tmp_path), "PCB-SPACING", rules=machine)
    found = [f for f in result.findings if "body" in f.message]
    if gap is None:
        assert not found and result.status != "FAIL"
    else:
        assert [f.objects for f in found] == [("R5", "J6")] and result.status == "FAIL"
        assert found[0].measured == pytest.approx(gap, abs=1e-6) and "keeps 0.25 mm off" in found[0].message


def buck(signal_y: float, held: str = "", *, layer: int = 0) -> Pcb:
    """U1 switches SW into L1 (pads at x 12 and 14, y 10) and a signal passes at `signal_y`; `held`: a capacitor SW - GND."""
    pcb = Pcb((30.0, 24.0))
    pcb.comp("U1", "Row3", (10, 10), {1: "+5V", 2: "SW", 3: "GND"})
    pcb.comp("L1", "Chip", (13, 10), {1: "SW", 2: "OUT"}, value="4.7uH")
    pcb.comp("C1", "Chip", (18, 6), {1: "OUT", 2: "GND"}, value="22uF / 25V")
    pcb.comp("R1", "Chip", (3, 16), {1: "A", 2: "EN"})
    pcb.comp("R2", "Chip", (24, 16), {1: "EN", 2: "B"})
    if held:
        pcb.comp("C2", "Chip", (18, 9), {1: "SW", 2: "GND"}, value=held)
    pcb.trace("SW", [(10, 10), (12, 10, 0, 0.5)])
    pcb.trace("EN", [(4, 16), (4, signal_y, 0, 0.2), (23, signal_y, layer, 0.2), (23, 16, 0, 0.2)])
    return pcb


def test_a_signal_keeps_off_a_converters_switching_node(tmp_path: Path) -> None:
    """The fixture's run-m42k: an enable line laid between the pads of a buck converter's inductor."""
    result = gate(buck(11).write(tmp_path), "PCB-NOISE")
    assert result.status == "FAIL" and [f.objects for f in result.findings] == [("EN", "SW")]
    assert gate(buck(14).write(tmp_path), "PCB-NOISE").status == "PASS"
    assert gate(buck(11, layer=1).write(tmp_path), "PCB-NOISE").status == "PASS"              # on the other side of the board
    filtered = gate(buck(11, "100nF").write(tmp_path), "PCB-NOISE")                             # a filter's inductor switches nothing
    assert filtered.status == "PASS" and filtered.numbers["switching_nets"] == 0


@pytest.mark.parametrize("net, through, status", [("+5V", False, "FAIL"), ("+5V", True, "PASS"), ("DATA", False, "REMARK")])
def test_a_protection_part_stands_on_the_way_from_the_connector(tmp_path: Path, net: str, through: bool, status: str) -> None:
    """The fixture's D11: a TVS at the end of a branch of its own (on a supply a fault, on a data line a remark)."""
    pcb = Pcb((30.0, 24.0))
    pcb.comp("J1", "Chip", (3, 10), {1: "GND", 2: net})             # contact at (4, 10)
    pcb.comp("D1", "Chip", (11, 15), {1: net, 2: "GND"}, value="SMBJ5.0A")   # pad at (10, 15)
    pcb.comp("U1", "Row3", (20, 10), {1: "A", 2: net, 3: "GND"})
    pcb.trace(net, [(4, 10), (10, 15, 0, 0.5), (20, 10, 0, 0.5)] if through else [(4, 10), (10, 10, 0, 0.5), (20, 10, 0, 0.5)])
    if not through:
        pcb.trace(net, [(10, 10), (10, 15, 0, 0.5)])
    result = gate(pcb.write(tmp_path), "PCB-PROTECTION")
    assert result.status == status and result.numbers["pads_judged"] == 1
    if not through:
        assert [f.objects[0] for f in result.findings] == ["D1"] and result.findings[0].measured == pytest.approx(5.0, abs=0.01)


# A radial capacitor: two pins inside a round body 4 mm across, drawn as an obround on its assembly layer
RADIAL = ('<Pattern PatternStyle="Radial"><Name>RADIAL</Name><Pads>'
          '<Pad Id="1" Style="Pin" X="0" Y="-1" Angle="0" Side="Top"><Number>1</Number></Pad>'
          '<Pad Id="2" Style="Pin" X="0" Y="1" Angle="0" Side="Top"><Number>2</Number></Pad></Pads>'
          '<Shapes><Shape Id="1" Type="Obround" Layer="Top Assy" LineWidth="0.1"><Points>'
          '<Point X="-2" Y="-2"/><Point X="2" Y="2"/></Points></Shape></Shapes></Pattern>')


@pytest.mark.parametrize("pattern, at, gap", [
    ("Socket", (46.0, 30), 0.0),            # the two outlines on one line: overlap
    ("Socket", (46.2, 30), 0.1),
    ("Socket", (46.5, 30), None),
    ("Radial", (45.2, 32), 0.1),            # beside the socket: 0.1 mm from its outline to the circle
    ("Radial", (45.15, 38.15), None),       # off its corner: the boxes 0.07 mm apart, the circle 0.92 mm
])
def test_a_body_keeps_off_another_parts_body(tmp_path: Path, pattern: str, at: tuple[float, float],
                                             gap: float | None) -> None:
    """Owner 2026-12-20: "keep the distance from the outlines, not from the lands". Two bodies keep 0.25 mm apart
    with every pad clear of them; a round body is its circle. The socket's outline runs x 36.95..43.05."""
    pcb = base_board()
    pcb.comp("J6", "Socket", (40, 30), {1: "+5V", 2: "SIG"}, silk=None)
    pcb.comp("C9", pattern, at, {1: "+5V", 2: "SIG"}, silk=None)
    path = pcb.write(tmp_path)
    path.write_text(path.read_text().replace("</Patterns>", RADIAL + "</Patterns>", 1))
    result = gate(path, "PCB-SPACING")
    found = [f for f in result.findings if "body" in f.message]
    if gap is None:
        assert not found
    else:
        assert [f.objects for f in found] == [("C9", "J6")] and result.status == "FAIL" and result.blocks
        assert found[0].measured == pytest.approx(gap, abs=1e-6)
        assert ("C9's body overlaps J6's body" if gap == 0.0 else f"C9's body stands {gap:.2f} mm off J6's body") \
            in found[0].message


# An 0805 chip (body 2.0 x 1.25, its pads under it) and an SOIC-8 (body 3.9 x 4.9, its leads out past the long sides)
CHIP0805 = ('<Pattern PatternStyle="C0805"><Name>C0805</Name><Pads>'
            '<Pad Id="1" Style="Lead" X="-0.6" Y="0" Angle="1.5707963" Side="Top"><Number>1</Number></Pad>'
            '<Pad Id="2" Style="Lead" X="0.6" Y="0" Angle="1.5707963" Side="Top"><Number>2</Number></Pad></Pads>'
            '<Shapes><Shape Id="1" Type="Rectangle" Layer="Top Assy" LineWidth="0.1"><Points>'
            '<Point X="-1" Y="-0.625"/><Point X="1" Y="0.625"/></Points></Shape></Shapes></Pattern>')
SOIC8 = ('<Pattern PatternStyle="Soic"><Name>SOIC8</Name><Pads>'
         + "".join(f'<Pad Id="{i + 1}" Style="Lead" X="{x}" Y="{y}" Angle="0" Side="Top"><Number>{i + 1}</Number></Pad>'
                   for i, (x, y) in enumerate([(-2.7, y) for y in (-1.905, -0.635, 0.635, 1.905)]
                                              + [(2.7, y) for y in (1.905, 0.635, -0.635, -1.905)]))
         + '</Pads><Shapes><Shape Id="1" Type="Rectangle" Layer="Top Assy" LineWidth="0.1"><Points>'
         '<Point X="-1.95" Y="-2.45"/><Point X="1.95" Y="2.45"/></Points></Shape></Shapes></Pattern>')


@pytest.mark.parametrize("other, at, gap, limit", [
    ("C0805", (42.3, 30), 0.2, None),            # chip-chip: JLCPCB 0.18
    ("C0805", (42.2, 30), 0.1, 0.18),
    ("Soic", (40, 33.475), 0.3, 0.4),            # SOIC above the chip, clear of its leads: JLCPCB 0.4
    ("Socket", (44.3, 30), 0.2, 0.25),      # a through-hole socket has no row: the courtyard excess
])
def test_bodies_keep_the_fabs_minimum_for_their_packages(tmp_path: Path, other: str, at: tuple[float, float],
                                                         gap: float, limit: float | None) -> None:
    """Owner 2026-12-20: the spacing between part outlines goes by JLCPCB's published minimum per package pair; a pair
    the table does not name keeps 0.25 mm."""
    pcb = base_board()
    pcb.comp("C9", "C0805", (40, 30), {1: "+5V", 2: "SIG"}, silk=None)
    pcb.comp("U9", other, at, {1: "+5V", 2: "SIG"}, silk=None)
    path = pcb.write(tmp_path)
    path.write_text(path.read_text().replace("</Patterns>", CHIP0805 + SOIC8 + "</Patterns>", 1))
    machine = tmp_path / "machine.json"
    machine.write_text('{"assembly": "machine"}')
    found = [f for f in gate(path, "PCB-SPACING", rules=machine).findings if "body" in f.message]
    if limit is None:
        assert not found
    else:
        assert len(found) == 1 and found[0].measured == pytest.approx(gap, abs=1e-6) and found[0].limit == limit
        assert ("JLCPCB minimum for chip 0603/0805–" if limit != 0.25 else "courtyard excess") in found[0].message


def test_package_classes_come_from_the_pads_and_the_outline() -> None:
    from easyeda_conv.board_reader import Pad
    from easyeda_conv.geom import Shape

    def pads(*spots: tuple[float, float, float, float]) -> list[Pad]:
        return [Pad("U1", str(i), None, frozenset({0}), Shape(((x - w / 2, y - h / 2), (x + w / 2, y + h / 2)), 0.0,
                                                              filled=True), (x, y))
                for i, (x, y, w, h) in enumerate(spots)]

    quad = [(x, y, 0.25, 0.6) for x in (-0.25, 0.25) for y in (-1.65, 1.65)] + \
           [(x, y, 0.6, 0.25) for x in (-1.65, 1.65) for y in (-0.25, 0.25)]
    assert board_gates.package_class(pads((-0.5, 0, 0.5, 0.5), (0.5, 0, 0.5, 0.5)), (-0.55, -0.3, 0.55, 0.3)) \
        == "chip 0201/0402"
    assert board_gates.package_class(pads(*quad, (0, 0, 2, 2)), (-1.8, -1.8, 1.8, 1.8)) == "QFN"
    assert board_gates.package_class(pads(*quad), (-1.0, -1.0, 1.0, 1.0)) == "QFP"
    assert board_gates.package_class(pads(*[(x, y, 0.5, 0.5) for x in (-1, 0, 1) for y in (-1, 0, 1)]),
                                     (-1.5, -1.5, 1.5, 1.5)) == "BGA"
    assert board_gates.package_class(pads(*[(x, y, 1.4, 1.2) for x in (-1.1, 1.1) for y in (-0.8, 0.8)]),
                                     (-1.6, -1.25, 1.6, 1.25)) is None       # four pads in a square: a crystal
    assert board_gates.package_class(pads((-0.5, 0, 0.5, 0.5), (0.5, 0, 0.5, 0.5)), None) is None
    table = board_gates.JLCPCB_LIMITS["part_spacing_mm"]
    assert board_gates.part_gap(table, "QFN", "chip 1206") == 1.0 and board_gates.part_gap(table, "SOT", "QFP") == 1.0
    assert board_gates.part_gap(table, "chip 1206", "chip 0201/0402") == 0.25
    assert board_gates.part_gap(table, "BGA", None) is None


def test_a_missing_plane_fails_the_pour_gate(tmp_path: Path) -> None:
    pcb = base_board()
    del pcb.pours[1]
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-POUR"}
    finding = gate(path, "PCB-POUR").findings[0]
    assert (finding.where, finding.message) == ("Bottom", "no GND pour on this outer layer")


# ------------------------------------------------------------------------- PCB-STITCH


def test_one_via_on_a_large_board_fails_the_stitch_gate(tmp_path: Path) -> None:
    path = base_board(size=(60, 60)).write(tmp_path)
    assert failed(path) == {"PCB-STITCH"}
    result = gate(path, "PCB-STITCH")
    assert (result.numbers["gnd_vias"], result.numbers["required_vias"]) == (1, 9)
    assert result.numbers["farthest_mm"] == pytest.approx(65.4, abs=0.5)
    count, reach = sorted(result.findings, key=lambda f: f.limit or 0)
    assert (count.measured, count.limit) == (1.0, 9.0)
    assert reach.limit == 25.0 and "farther from a GND via" in reach.message


# ------------------------------------------------------------------------- PCB-SILK


@pytest.mark.parametrize(("options", "said"), [
    ({"font": 2.0}, "text is too small to read"),
    ({"r1_silk": (0.0, 0.0)}, "silk lies on a pad, via or hole"),
    ({"r1_silk": (-30.0, 0.0)}, "silk is not inside the board outline"),
    ({"r1_silk": (6.0, 2.0)}, "two silk texts overlap"),
    ({"r1_mark": f'Align="Position" Angle="{math.pi}"'}, "text reads upside down"),
    ({"r1_mark": 'Align="Position" Angle="0" Mirror="Y"'}, "text is mirrored on the top side"),
    ({"r1_mark": 'Align="Auto" Angle="0"'}, "placed by DipTrace"),
])
def test_bad_silk_fails_the_silk_gate(tmp_path: Path, options, said) -> None:
    path = base_board(**options).write(tmp_path)
    # the bad text is R1's RefDes: unreadable or on a pad, PCB-REFDES fails it as well
    assert "PCB-SILK" in failed(path) <= {"PCB-SILK", "PCB-REFDES"}
    assert said in messages(gate(path, "PCB-SILK"))


def test_silk_height_follows_the_font_model_and_vertical_text_is_readable(tmp_path) -> None:
    result = gate(base_board(font=2.0).write(tmp_path), "PCB-SILK")
    assert [f.measured for f in result.findings] == [pytest.approx(0.56)] * 3  # 0.28 mm/pt
    sideways = base_board(r1_mark=f'Align="Position" Angle="{math.pi / 2}"')
    assert failed(sideways.write(tmp_path, "sideways.dipxml")) == set()


def test_a_marking_is_as_long_as_diptrace_draws_its_characters() -> None:
    """Measured in DipTrace's PDF at 3 pt: SBU2_B_MCU's ink is 7.80 mm long, USB_POWER's 7.03, III's 0.59."""
    from easyeda_conv.text import marking_size
    assert marking_size("SBU2_B_MCU", 3.0)[0] == pytest.approx(7.80 + 0.12, abs=0.02)
    assert marking_size("USB_POWER", 3.0)[0] == pytest.approx(7.03 + 0.12, abs=0.02)
    assert marking_size("III", 3.0)[0] < 0.75 and marking_size("R1", 3.0)[1] == pytest.approx(0.84)
    assert marking_size("SBU2_A", 3.0)[1] == pytest.approx(1.14)   # "_" hangs 0.15 mm under the capitals


def test_a_silk_line_drawn_over_a_pad_fails_the_silk_gate(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.shapes.append('<Shape Id="0" Type="Line" Layer="Top Silk" LineWidth="0.15"><Points>'
                      '<Point X="7" Y="10"/><Point X="9" Y="10"/></Points></Shape>')
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-SILK"}
    assert {f.objects[1] for f in gate(path, "PCB-SILK").findings} == {"R1 pad 1", "R1 pad 2"}


# ------------------------------------------------------------------------- PCB-DIFFPAIR


def _pair(minus: list[tuple[object, ...]], names: tuple[str, str] = ("USB_DP", "USB_DM")) -> Pcb:
    """The base plus two nets between pads at x = 9 and x = 13; the plus net runs straight."""
    pcb = base_board()
    for refdes, at, pad, net in (("R3", (8, 15), 2, names[0]), ("R4", (14, 15), 1, names[0]),
                                 ("R5", (8, 17.5), 2, names[1]), ("R6", (14, 17.5), 1, names[1])):
        pcb.comp(refdes, "Chip", at, {pad: net}, silk=(-2.5 if pad == 2 else 2.5, 0.0))
    pcb.trace(names[0], [(9, 15), (13, 15, 0, 0.25)])
    pcb.trace(names[1], minus)
    pcb.diff_pairs.append(names)              # declared in the file, as PCB-DIFFPAIR asks of a pair by its names
    return pcb


STRAIGHT = [(9, 17.5), (13, 17.5, 0, 0.25)]


@pytest.mark.parametrize("names", [("USB_DP", "USB_DM"), ("USBD+", "USBD-")])
def test_a_matched_pair_passes(tmp_path: Path, names: tuple[str, str]) -> None:
    path = _pair(STRAIGHT, names).write(tmp_path)
    assert failed(path) == set()
    assert gate(path, "PCB-DIFFPAIR").numbers["lengths_mm"] == {" / ".join(names): [4.0, 4.0]}


def test_a_pair_by_its_names_is_declared_in_the_file(tmp_path: Path) -> None:
    """Owner 2026-12-20, net classes left unused: a pair named as one (USB_DP / USB_DM) that the file does not declare
    a differential pair is routed and checked by DipTrace as two signals."""
    pcb = _pair(STRAIGHT)
    pcb.diff_pairs.clear()
    result = gate(pcb.write(tmp_path), "PCB-DIFFPAIR")
    assert result.status == "FAIL" and [f.objects for f in result.findings] == [("USB_DP", "USB_DM")]
    assert "not a differential pair in the file" in result.findings[0].message


def test_a_pair_that_differs_in_length_fails_the_pair_gate(tmp_path: Path) -> None:
    detour = [(9, 17.5), (9, 18.2, 0, 0.25), (9.5, 18.7, 0, 0.25), (12.5, 18.7, 0, 0.25),
              (13, 18.2, 0, 0.25), (13, 17.5, 0, 0.25)]
    path = _pair(detour).write(tmp_path)
    assert failed(path) == {"PCB-DIFFPAIR"}
    finding = gate(path, "PCB-DIFFPAIR").findings[0]
    assert finding.objects == ("USB_DP", "USB_DM")
    assert (finding.measured, finding.limit) == (pytest.approx(1.4 + 2 ** 0.5 - 1.0, abs=1e-3), 1.5)


def test_a_declared_pair_is_measured_along_each_path_not_by_its_copper(tmp_path: Path) -> None:
    """Connector to mux: one line runs straight (10 mm) and carries a 2 mm branch, the other makes a detour (11.66 mm).
    The copper of the two nets differs by 0.34 mm, the signal path by 1.66 mm."""
    pcb = Pcb()
    pcb.comp("J1", "Pair", (10, 10), {1: "LANE_P", 2: "LANE_N"}, silk=None)
    pcb.comp("U1", "Pair", (10, 20), {1: "LANE_P", 2: "LANE_N"}, silk=None)
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.trace("LANE_P", [(9.75, 10), (9.75, 15, 0, 0.2), (9.75, 20, 0, 0.2)])
    pcb.trace("LANE_P", [(9.75, 15), (7.75, 15, 0, 0.2)])
    pcb.trace("LANE_N", [(10.25, 10), (10.25, 13, 0, 0.2), (12.25, 15, 0, 0.2), (10.25, 17, 0, 0.2), (10.25, 20, 0, 0.2)])
    result = gate(pcb.write(tmp_path), "PCB-DIFFPAIR")
    path, bump = sorted(result.findings, key=lambda f: "bump" in f.message)
    assert result.status == "FAIL" and "path J1 pad 1 - U1 pad 1" in path.message
    assert path.measured == pytest.approx(2 * 8 ** 0.5 - 4, abs=1e-3)
    assert bump.objects[0] == "LANE_N" and "match without it" in bump.message   # the detour is all of the difference


def _lane(n_bump_from: float) -> Pcb:
    """Connector J1, ESD E1, mux U1 down one lane. P is 0.83 mm longer between E1 and U1 (it steps aside by 45
    degree runs at both pads); N carries a 0.83 mm bump that starts at y = n_bump_from."""
    pcb = Pcb()
    for ref, y in (("J1", 10), ("E1", 20), ("U1", 30)):
        pcb.comp(ref, "Pair", (10, y), {1: "LANE_P", 2: "LANE_N"}, silk=None)
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.trace("LANE_P", [(9.75, 10), (9.75, 20, 0, 0.2)])
    pcb.trace("LANE_P", [(9.75, 20), (8.75, 21, 0, 0.2), (8.75, 29, 0, 0.2), (9.75, 30, 0, 0.2)])
    y = n_bump_from
    bump = [(10.25, y + 3, 0, 0.2), (11.25, y + 4, 0, 0.2), (11.25, y + 6, 0, 0.2), (10.25, y + 7, 0, 0.2)]
    for top, bottom in ((10, 20), (20, 30)):
        pcb.trace("LANE_N", [(10.25, top), *(bump if top == y else []), (10.25, bottom, 0, 0.2)])
    return pcb


def test_a_length_bump_where_the_lines_already_match_fails_the_pair_gate(tmp_path: Path) -> None:
    """Owner 2026-12-08 on MON_RX1_N: the path J1 - U1 matches, but its N bump sits between J1 and E1, where the two
    lines were equal, instead of between E1 and U1, where P is longer."""
    result = gate(_lane(10).write(tmp_path), "PCB-DIFFPAIR")
    assert result.status == "FAIL" and len(result.findings) == 1
    finding = result.findings[0]
    assert finding.objects[0] == "LANE_N" and "between E1 and J1" in finding.message
    assert finding.measured == pytest.approx(2 * 2 ** 0.5 - 2, abs=1e-3)


def test_a_length_bump_on_the_stretch_it_matches_passes(tmp_path: Path) -> None:
    result = gate(_lane(20).write(tmp_path), "PCB-DIFFPAIR")
    assert result.status == "PASS", messages(result)


ROUND = [(9, 17.5), (10.5, 17.5, 0, 0.25), (11, 18.0, 0, 0.25, "arc"), (11.5, 17.5, 0, 0.25), (13, 17.5, 0, 0.25)]


def test_an_arc_in_a_trace_is_measured_along_the_arc(tmp_path: Path) -> None:
    """A rounded length bump: a half circle of 0.5 mm radius in place of 1 mm of straight run."""
    path = _pair(ROUND).write(tmp_path)
    assert gate(path, "PCB-DIFFPAIR").numbers["lengths_mm"] == {"USB_DP / USB_DM": [4.0, round(3 + math.pi / 2, 3)]}
    assert gate(path, "PCB-ANGLES").status == "PASS"
    board = read_board(path)
    assert board.path == path                    # (run m28: the arc's chords took the board's path's name)
    segs = [s for s in board.segments if s.net == "USB_DM"]
    assert max(s.shape.box[3] for s in segs) == pytest.approx(18.0 + 0.125, abs=2e-3)     # the copper bulges with the arc
    (leave, back, added, _seg), = board_gates._bumps(segs)
    assert (leave, back) == ((10.5, 17.5), (11.5, 17.5)) and added == pytest.approx(math.pi / 2 - 1)


def test_a_pair_on_different_layers_fails_the_pair_gate(tmp_path: Path) -> None:
    under = [(9, 17.5), (10, 17.5, 0, 0.25, "via"), (12, 17.5, 1, 0.25, "via"),
             (13, 17.5, 0, 0.25)]
    path = _pair(under).write(tmp_path)
    assert failed(path) == {"PCB-DIFFPAIR", "PCB-RETURNPATH"}   # a remark: its vias have no GND stitch beside them
    assert messages(gate(path, "PCB-DIFFPAIR")) == "layers differ: Top against Top+Bottom"


# ------------------------------------------------------------------------- PCB-CLEARANCE


@pytest.mark.parametrize(("net", "points", "said", "measured"), [
    ("+5V", [(7, 10), (7, 10.5, 0, 0.5), (7.3, 10.8, 0, 0.5), (11, 10.8, 0, 0.5)],
     "copper of two nets is closer than the DRC clearance", 0.05),
    ("+5V", [(7, 10), (7, 11.5, 0, 0.5), (7.5, 12, 0, 0.5), (10.5, 12, 0, 0.5), (11, 11.5, 0, 0.5),
             (11, 9, 0, 0.5)],
     "copper of two nets touches", 0.0),
    ("SIG", [(13, 10), (13, 19.8, 0, 0.25)],
     "copper is closer to the board edge than the trace clearance", 0.075),
    ("SIG", [(13, 10), (13, 21, 0, 0.25)], "copper is off the board", 0.0),
])
def test_copper_too_close_fails_the_clearance_gate(tmp_path, net, points, said, measured) -> None:
    pcb = base_board()
    pcb.trace(net, points)
    path = pcb.write(tmp_path)
    # the probe trace ends in the air on purpose; closer than the fab's own limits too, mostly
    assert {"PCB-CLEARANCE", "PCB-STUB"} <= failed(path) <= {
        "PCB-CLEARANCE", "PCB-STUB", "PCB-FABLIMITS", "PCB-APPENDIX", "PCB-PADENTRY", "PCB-JOGS"}
    result = gate(path, "PCB-CLEARANCE")
    assert said in messages(result)
    assert min(f.measured for f in result.findings if f.measured is not None) == \
        pytest.approx(measured, abs=1e-6)
    assert all(f.limit == 0.2 for f in result.findings)


@pytest.mark.parametrize(("y", "clear"), [(10.94997, True), (10.94, False)])
def test_a_gap_within_file_rounding_of_the_clearance_is_no_finding(tmp_path, y, clear) -> None:
    # DipTrace's own router leaves 0.19997 mm against a 0.2 mm rule: four decimals in the file.
    pcb = base_board()
    pcb.trace("+5V", [(7, 10), (7, y, 0, 0.5), (11, y, 0, 0.5)])
    assert ("PCB-CLEARANCE" not in failed(pcb.write(tmp_path))) is clear


def test_clearance_is_not_run_without_a_value_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "board.dipxml"
    path.write_bytes(re.sub(rb"<DRC>.*</DRC>", b"", base_board().xml()))
    result = gate(path, "PCB-CLEARANCE")
    assert result.status == "NOT_RUN" and "no DRC" in result.note


# ------------------------------------------------------------------------- PCB-NATIVE


def test_native_is_not_run_without_a_folder(tmp_path: Path) -> None:
    result = gate(base_board().write(tmp_path), "PCB-NATIVE")
    assert result.status == "NOT_RUN" and "--native" in result.note


@pytest.mark.parametrize(("options", "said"), [
    ({"drc": "fail"}, "DipTrace DRC is 'fail', required 'pass'"),
    ({"drc": "review_required"}, "required 'pass'"),
    ({"steps": ("drc",)}, "the run has no copper pour refill step"),
])
def test_native_fails_on_drc_findings_or_a_run_without_refill(tmp_path, options, said) -> None:
    path = base_board().write(tmp_path)
    result = gate(path, "PCB-NATIVE", native=native_board_run(tmp_path / "run", path, **options))
    assert result.status == "FAIL" and said in messages(result)


@pytest.mark.parametrize(("name", "saved"), [
    ("result.json", False), ("evidence.json", True), ("board.native-evidence.json", True),
])
def test_native_reads_the_tool_s_evidence_for_the_opened_or_the_saved_file(
        tmp_path: Path, name: str, saved: bool) -> None:
    path = base_board().write(tmp_path)
    run = native_board_run(tmp_path / "run", path, name=name, saved=saved)
    result = gate(path, "PCB-NATIVE", native=run)
    assert result.status == "PASS"
    assert (result.numbers["steps"], result.numbers["evidence"]) == (4, name)


@pytest.mark.parametrize(("errors", "saved", "status"), [
    (0, True, "PASS"),  # DipTrace's message could not be read; the saved board lists no error
    (3, True, "FAIL"),
    (0, False, "FAIL"),  # the board judged is the one the run opened: it carries no result
    (None, True, "FAIL"),  # saved without a DRC
])
def test_native_takes_the_drc_result_from_the_board_diptrace_saved(
        tmp_path: Path, errors: int | None, saved: bool, status: str) -> None:
    pcb = base_board()
    pcb.design_errors = errors
    path = pcb.write(tmp_path)
    run = native_board_run(tmp_path / "run", path, drc="review_required", saved=saved)
    result = gate(path, "PCB-NATIVE", native=run)
    assert result.status == status
    if errors:
        assert "left 3 error(s) in the board it saved" in messages(result)


def test_native_fails_on_a_run_of_another_file(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)
    other = base_board(signal=False).write(tmp_path, "other.dipxml")
    result = gate(path, "PCB-NATIVE", native=native_board_run(tmp_path / "run", other))
    assert "made on another file" in messages(result)
    assert "cannot be read" in messages(gate(path, "PCB-NATIVE", native=tmp_path / "missing"))


def test_zero_clearance_still_reports_a_short(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.clearance = 0.0
    pcb.trace("A", [(2, 5), (8, 5, 0, 0.25)])
    pcb.trace("B", [(5, 2), (5, 8, 0, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-CLEARANCE")
    assert result.status == "FAIL" and result.numbers["shorts"] == 1


@pytest.mark.parametrize("records", [None, [{"name": "refill_copper", "status": "failed"}]])
def test_invalid_refill_evidence_fails(tmp_path: Path, records) -> None:
    path = base_board().write(tmp_path)
    folder = native_board_run(tmp_path / "run", path)
    evidence = folder / "evidence.json"
    data = json.loads(evidence.read_text())
    data["native_steps"] = records
    evidence.write_text(json.dumps(data))
    assert gate(path, "PCB-NATIVE", native=folder).status == "FAIL"


def test_evidence_is_checked_against_the_parsed_board(tmp_path: Path) -> None:
    from makepcb.board_gates import native

    path = base_board().write(tmp_path)
    parsed = read_board(path)
    base_board(signal=False).write(tmp_path)
    folder = native_board_run(tmp_path / "run", path)
    assert native(parsed, folder).status == "FAIL"


@pytest.mark.parametrize("filled, status", [(True, "PASS"), (False, "FAIL")])
def test_a_posted_refill_counts_when_the_saved_board_holds_the_poured_copper(
        tmp_path: Path, filled: bool, status: str) -> None:
    pcb = base_board(poured=False)
    pcb.pours.clear()
    fill = ([(0.5, 0.5, 9.5, 9.5, 0)], []) if filled else None
    pcb.pour(0, fill=fill)
    pcb.pour(1, fill=fill)
    path = pcb.write(tmp_path)
    folder = native_board_run(tmp_path / "run", path, saved=True)
    evidence = folder / "evidence.json"
    data = json.loads(evidence.read_text())
    data["native_steps"] = [{"name": "open", "status": "completed"},
                            {"name": "refill_copper", "status": "posted"},
                            {"name": "run_drc", "status": "completed"}]
    evidence.write_text(json.dumps(data))
    assert gate(path, "PCB-NATIVE", native=folder).status == status


def _model_gate(tmp_path: Path, positive: bool) -> list[GateResult]:
    from makepcb.controls import cases

    case = next(c for c in cases() if c.control == "physical-model" and c.positive is positive)
    return [g for g in board_gates.run_board_gates(read_board(case.write(tmp_path))) if g.id == "PCB-3DMODEL"]


def test_a_board_naming_no_model_file_has_no_model_gate(tmp_path: Path) -> None:
    assert not [g for g in board_gates.run_board_gates(base_board().write(tmp_path)) if g.id == "PCB-3DMODEL"]


def test_every_named_model_file_beside_the_board_passes(tmp_path: Path) -> None:
    [result] = _model_gate(tmp_path, True)
    assert result.status == "PASS" and (result.numbers["evaluated"], result.numbers["required"]) == (1, 1)


def test_a_missing_model_file_is_named_with_its_parts(tmp_path: Path) -> None:
    [result] = _model_gate(tmp_path, False)
    assert result.status == "REMARK" and not result.blocks   # the owner decides whether it blocks
    [finding] = result.findings
    assert finding.objects[-1] == "chip.step" and len(finding.objects) == 3 and "not found" in finding.message
    assert result.numbers["missing"] == 1


IR = {"from": "J1.1", "to": "R1.1", "current_a": 1.0, "copper_um": {"Top": 35.0, "Bottom": 35.0},
      "resistivity_ohm_m": 1.72e-8, "alpha_per_c": 0.00393, "reference_c": 20.0, "temperature_c": 20.0,
      "cell_mm": 0.05, "max_drop_v": 1.0}


def _ir(tmp_path: Path, pcb: Any, *cases: dict[str, Any]) -> list[GateResult]:
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"ir": list(cases)} if cases else {}))
    return [g for g in board_gates.run_board_gates(pcb.write(tmp_path), rules=rules) if g.id == "PCB-IR-DROP"]


def test_without_ir_cases_there_is_no_ir_gate(tmp_path: Path) -> None:
    assert _ir(tmp_path, base_board()) == []


def test_a_drop_within_its_limit_passes_with_its_numbers(tmp_path: Path) -> None:
    [result] = _ir(tmp_path, base_board(), IR)
    [row] = result.numbers["ir"]
    assert result.status == "PASS" and row["status"] == "SOLVED"
    assert 0 < row["voltage_drop_v"] < 1.0 and row["resistance_ohm"] > 0 and row["evaluated"]["terminals"] == 2


def test_a_drop_over_its_limit_fails(tmp_path: Path) -> None:
    [result] = _ir(tmp_path, base_board(), {**IR, "max_drop_v": 1e-6})
    assert result.status == "FAIL" and result.findings[0].measured > result.findings[0].limit == 1e-6


def test_a_broken_path_fails_as_an_open_path(tmp_path: Path) -> None:
    [result] = _ir(tmp_path, base_board(signal=False), {**IR, "from": "R1.2", "to": "R2.1"})
    assert result.status == "FAIL" and messages(result).startswith("open path")


def test_a_missing_input_leaves_the_case_not_judged(tmp_path: Path) -> None:
    [result] = _ir(tmp_path, base_board(), {k: v for k, v in IR.items() if k != "resistivity_ohm_m"})
    assert result.status == "NOT_RUN" and "resistivity_ohm_m" in result.note and not result.findings


def test_an_ir_case_with_an_unknown_key_is_a_rules_finding(tmp_path: Path) -> None:
    [result] = _ir(tmp_path, base_board(), {**IR, "copper_oz": 1})
    assert result.status == "FAIL" and "unknown key copper_oz" in messages(result)
