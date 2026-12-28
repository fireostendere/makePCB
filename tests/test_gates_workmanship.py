"""Workmanship: copper without a job, pad entries, pour slivers, footprint silk, declared currents."""

from __future__ import annotations

import json
import math
from pathlib import Path

from makepcb.synthetic import Pcb, base_board

from makepcb import GateResult, run_gates


def gate(path: Path, gate_id: str, **options: Path) -> GateResult:
    return next(g for g in run_gates(path, **options) if g.id == gate_id)


def text(result: GateResult) -> str:
    return " | ".join(f.message for f in result.findings)


# ------------------------------------------------------------------------- PCB-APPENDIX


def test_the_base_board_has_no_copper_without_a_job(tmp_path: Path) -> None:
    result = gate(base_board().write(tmp_path), "PCB-APPENDIX")
    assert result.status == "PASS"
    assert result.numbers["traces_that_tap_a_pour"] == 1   # GND, R2.2 to J1.2 through the via


def test_a_trace_from_a_pad_back_to_it_joins_nothing(tmp_path: Path) -> None:
    """Both ends on R1.2: PCB-STUB passes it, it joins nothing new."""
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (9, 11, 0, 0.25), (9.3, 11, 0, 0.25), (9.3, 10.2, 0, 0.25)])
    path = pcb.write(tmp_path)
    assert gate(path, "PCB-STUB").status == "PASS"
    result = gate(path, "PCB-APPENDIX")
    assert result.status == "FAIL" and len(result.findings) == 1
    finding = result.findings[0]
    assert finding.objects[0] == "SIG" and "the whole trace" in finding.message
    assert "it touches R1 pad 2" in finding.message
    assert abs(finding.measured - 2.1) < 1e-9


def test_of_two_paths_between_the_same_pads_one_is_spare(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (9, 11.5, 0, 0.25), (13, 11.5, 0, 0.25), (13, 10, 0, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-APPENDIX")
    assert result.status == "FAIL" and len(result.findings) == 1   # not both: one has to stay
    assert "R1 pad 2, R2 pad 1" in result.findings[0].message


def test_a_trace_tip_past_the_pad_it_ends_on_is_an_overhang(tmp_path: Path) -> None:
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (13.45, 10, 0, 0.25)])   # R2.1 ends at 13.5: the tip reaches 13.575
    path = pcb.write(tmp_path)
    assert gate(path, "PCB-STUB").status == "PASS"
    result = gate(path, "PCB-APPENDIX")
    assert [f.objects for f in result.findings] == [("SIG", "trace SIG #2", "R2 pad 1")]
    assert "past the edge of R2 pad 1" in result.findings[0].message
    assert abs(result.findings[0].measured - 0.075) < 1e-6
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (13.37, 10, 0, 0.25)])   # the tip stops at 13.495, inside the pad
    assert gate(pcb.write(tmp_path), "PCB-APPENDIX").status == "PASS"


def test_a_via_on_a_trace_that_joins_nothing_is_an_orphan(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (9, 11.5, 0, 0.25)])
    pcb.via("SIG", (9.0, 11.5))
    result = gate(pcb.write(tmp_path), "PCB-APPENDIX")
    assert result.numbers["orphan_vias"] == 1
    orphan = next(f for f in result.findings if f.objects[1].startswith("via"))
    assert orphan.objects == ("SIG", "via SIG (9.00, 11.50)") and "via joins nothing" in orphan.message
    assert any("the whole trace" in f.message for f in result.findings)   # and its trace


def test_a_via_that_joins_two_layers_or_a_pour_is_no_orphan(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (9, 11.5, 0, 0.25)])
    pcb.via("SIG", (9.0, 11.5))
    pcb.comp("R3", "Chip", (11, 15), {1: "SIG", 2: "GND"}, side="Bottom", silk=None)  # 1 at x=12
    pcb.trace("SIG", [(9, 11.5), (9, 13, 1, 0.25), (12, 13, 1, 0.25), (12, 15, 1, 0.25)])
    pcb.via("GND", (14.0, 17.0))                                         # in the GND pours
    result = gate(pcb.write(tmp_path), "PCB-APPENDIX")
    assert result.numbers["orphan_vias"] == 0, text(result)


# ------------------------------------------------------------------------- PCB-PADENTRY


def test_traces_that_enter_square_to_an_edge_pass(tmp_path: Path) -> None:
    result = gate(base_board().write(tmp_path), "PCB-PADENTRY")
    assert result.status == "PASS" and result.numbers["entries"] == 6


def test_a_trace_across_the_corner_of_a_soldered_pad_fails(tmp_path: Path) -> None:
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (10.5, 10, 0, 0.25), (11.5, 11, 0, 0.25), (12, 11, 0, 0.25),
                      (13, 10, 0, 0.25)])   # into R2.1 at its corner (12.5, 10.5), at 45 degrees
    result = gate(pcb.write(tmp_path), "PCB-PADENTRY")
    assert result.status == "FAIL" and len(result.findings) == 1
    finding = result.findings[0]
    assert finding.objects[:2] == ("R2 pad 1", "trace SIG #2")
    assert "across the pad's corner" in finding.message and "45 degrees off square" in finding.message


def test_a_trace_wider_than_the_pad_edge_fails(tmp_path: Path) -> None:
    result = gate(base_board(supply_width=1.2).write(tmp_path), "PCB-PADENTRY")
    assert result.status == "FAIL"
    assert "1.20 mm wide, wider than the 1.00 mm pad edge it enters" in text(result)


def test_an_oblique_entry_into_a_through_hole_pad_is_a_remark(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.nets["+5V"] = []   # out of J1.1 across its corner, then square into R1.1
    pcb.trace("+5V", [(1.73, 5), (3.73, 7, 0, 0.5), (3.73, 10, 0, 0.5), (7, 10, 0, 0.5)])
    result = gate(pcb.write(tmp_path), "PCB-PADENTRY")
    assert result.status == "REMARK" and result.numbers["through_hole_entries"] == 1
    assert "(through-hole pad: a remark)" in text(result)


def test_a_round_pad_is_entered_along_its_radius(tmp_path: Path) -> None:
    for start, status in ((10.0, "PASS"), (10.4, "REMARK")):
        pcb = Pcb()
        pcb.comp("J2", "Dot", (10, 10), {1: "A"}, silk=None)
        pcb.comp("R1", "Chip", (14, 12), {1: "A", 2: "B"}, silk=None)
        pcb.trace("A", [(start, 10), (start, 12, 0, 0.25), (13, 12, 0, 0.25)])
        result = gate(pcb.write(tmp_path), "PCB-PADENTRY")
        assert result.status == status, text(result)
    assert "30 degrees off the round pad's radius" in text(result)


def test_a_trace_between_vias_inside_a_pad_is_not_judged(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {9: "GND"})
    pcb.trace("GND", [(9.5, 9.5), (10.5, 10.5, 0, 0.25)])   # between the thermal vias
    result = gate(pcb.write(tmp_path), "PCB-PADENTRY")
    assert result.status == "PASS" and result.numbers["entries"] == 0


# ------------------------------------------------------------------------- PCB-SLIVER

SQUARE = [(1.0, 1.0), (10.0, 1.0), (10.0, 10.0), (1.0, 10.0)]
FILL = ([(1.0, 1.0, 10.0, 10.0, 0)], [])


def sliver(tmp_path: Path, outlines: list, line_width: float = 0.2) -> GateResult:
    pcb = Pcb()
    pcb.pour(0, fill=FILL, outlines=outlines, line_width=line_width)
    return gate(pcb.write(tmp_path), "PCB-SLIVER")


def test_a_sound_pour_passes_and_a_sharp_corner_is_only_counted(tmp_path: Path) -> None:
    assert sliver(tmp_path, [(SQUARE, 0)]).status == "PASS"
    wedge = [(1.0, 1.0), (10.0, 1.0), (1.0, 1.5)]       # a 3 degree point at (10, 1)
    corner = [(1.0, 1.0), (10.0, 1.0), (10.0, 10.0)]    # 45 degrees at (1, 1) and (10, 10)
    result = sliver(tmp_path, [(corner, 0)])
    assert result.status == "PASS" and result.numbers["sharp_corners"] >= 1
    assert sliver(tmp_path, [(wedge, 0)]).status == "FAIL"          # that one is a needle


def test_a_needle_of_poured_copper_fails(tmp_path: Path) -> None:
    """A spike 0.03 mm wide inside the outline: 0.23 mm of copper, the pour's 0.2 mm line alone."""
    spike = [(1.0, 1.0), (10.0, 1.0), (10.0, 10.0), (5.015, 10.0), (5.015, 12.0), (4.985, 12.0),
             (4.985, 10.0), (1.0, 10.0)]
    result = sliver(tmp_path, [(spike, 0)])
    assert result.status == "FAIL" and len(result.findings) == 1
    finding = result.findings[0]
    assert finding.objects == ("GND", "island 0") and "needle or neck" in finding.message
    assert abs(finding.measured - 0.23) < 0.001 and abs(finding.limit - 0.3) < 1e-9  # 0.2 + 0.1


def test_a_large_island_wound_either_way_with_a_touching_hole_keeps_its_area(tmp_path: Path) -> None:
    """Run 86's island 166: DipTrace wound its outline clockwise and the outline's first corner lay
    in a small hole it touched where the copper pinched; the island came out at -2208 mm2."""
    from makepcb.board_gates import _depths

    outline = [(3.0, 9.05), (3.2, 10.0), (10.0, 10.0), (10.0, 1.0), (1.0, 1.0), (1.0, 10.0),
               (2.8, 10.0)]                                    # clockwise, dented into the hole
    touching = [(2.0, 8.5), (4.0, 8.5), (4.0, 9.5), (2.0, 9.5)]   # counter-clockwise
    other = [(6.0, 3.0), (6.0, 5.0), (8.0, 5.0), (8.0, 3.0)]      # clockwise
    assert _depths([tuple(outline), tuple(touching), tuple(other)]) == [0, 1, 1]
    result = sliver(tmp_path, [(outline, 0), (touching, 0), (other, 0)])
    assert "pour island of" not in text(result)
    spike = [(1.0, 1.0), (1.0, 10.0), (4.985, 10.0), (4.985, 12.0), (5.015, 12.0), (5.015, 10.0),
             (10.0, 10.0), (10.0, 1.0)]                       # the needle test's island, clockwise
    result = sliver(tmp_path, [(spike, 0)])
    assert len(result.findings) == 1 and abs(result.findings[0].measured - 0.23) < 0.001


def test_a_neck_between_a_hole_and_the_edge_fails(tmp_path: Path) -> None:
    hole = [(1.05, 3.0), (1.05, 8.0), (6.0, 8.0), (6.0, 3.0)]      # drawn the other way round
    result = sliver(tmp_path, [(SQUARE, 0), (hole, 0)])
    assert result.status == "FAIL" and "round a room of 0.050 mm" in text(result)
    roomy = [(1.5, 3.0), (1.5, 8.0), (6.0, 8.0), (6.0, 3.0)]
    assert sliver(tmp_path, [(SQUARE, 0), (roomy, 0)]).status == "PASS"


def _waist(radius: float) -> list[tuple[float, float]]:
    """One hole round two 1.6 mm pins 2.5 mm apart on an inner plane, as DipTrace outlines it when
    a pin's anti-pad and its neighbour's thermal gap overlap: two circles joined at a waist."""
    cx, cy, d = 8.0, 8.0, 1.25
    h = math.sqrt(radius ** 2 - d ** 2)

    def arc(oy: float, start: float, stop: float) -> list[tuple[float, float]]:
        n = max(2, math.ceil((stop - start) * radius / 0.05))
        return [(cx + radius * math.cos(start + (stop - start) * k / n),
                 oy + radius * math.sin(start + (stop - start) * k / n)) for k in range(n)]

    return (arc(cy + d, math.atan2(-d, h), math.atan2(-d, -h) + 2 * math.pi)
            + arc(cy - d, math.atan2(d, -h), math.atan2(d, h) + 2 * math.pi))


def test_a_neck_the_pour_lines_make_across_a_hole_waist_fails(tmp_path: Path) -> None:
    """Run 89's L2 and L3 between J12 (and J13) contacts 3 and 4: the waist of the hole is 0.198 mm,
    under the 0.2 mm line, so the lines of its two sides overlap and join in a copper sliver."""
    square = [(1.0, 1.0), (15.0, 1.0), (15.0, 15.0), (1.0, 15.0)]
    hatch = [(1.0, 1.0, 15.0, 4.5, 0), (1.0, 11.5, 15.0, 15.0, 0), (1.0, 4.6, 6.5, 11.4, 0),
             (9.5, 4.6, 15.0, 11.4, 0)]   # none inside the hole's box

    def run(radius: float) -> GateResult:
        pcb = Pcb()
        pcb.pour(0, fill=(hatch, []), outlines=[(square, 0), (_waist(radius), 0)], line_width=0.2)
        return gate(pcb.write(tmp_path), "PCB-SLIVER")

    result = run(1.2539)                  # the waist: 2 * 0.0988 mm
    assert len(result.findings) == 1, text(result)
    finding = result.findings[0]
    assert "close a gap of 0.198 mm" in finding.message and finding.measured < 0.05
    assert abs(finding.at[0] - 8.0) < 0.01 and abs(finding.at[1] - 8.0) < 0.01
    assert run(1.26).status == "PASS"     # a 0.32 mm waist stays open


def test_an_outline_broken_into_open_pieces_is_not_closed_across_the_pour(tmp_path: Path) -> None:
    """DipTrace breaks some outlines into pieces whose ends do not meet (run 89's top ground island
    in six); closing each piece on itself drew a chord through the copper."""
    pcb = Pcb()
    pcb.pour(0, fill=FILL, line_width=0.2, pieces=[([(1.0, 1.0), (10.0, 1.0), (10.0, 10.0)], 0),
                                                    ([(10.0, 10.0), (1.0, 10.0), (1.0, 1.0)], 0)])
    result = gate(pcb.write(tmp_path), "PCB-SLIVER")
    assert result.status == "PASS" and result.numbers["open_outline_pieces"] == 2, text(result)


def test_a_fleck_of_pour_and_a_line_the_fab_cannot_etch_fail(tmp_path: Path) -> None:
    fleck = [(12.0, 12.0), (12.5, 12.0), (12.5, 12.5), (12.0, 12.5)]
    result = sliver(tmp_path, [(SQUARE, 0), (fleck, 1)])
    assert "pour island of 0.450 mm2 is smaller than a sound pour" in text(result)
    result = sliver(tmp_path, [(SQUARE, 0)], line_width=0.08)
    assert "the pour's line is narrower than the fab etches" in text(result)


def test_without_its_fill_a_pour_is_counted_not_judged(tmp_path: Path) -> None:
    result = gate(base_board().write(tmp_path), "PCB-SLIVER")
    assert result.status == "PASS" and result.numbers["pours_without_their_fill_in_the_file"] == 2


# ------------------------------------------------------------------------- PCB-SILK


def polar(tmp_path: Path, **extra: object) -> GateResult:
    pcb = Pcb()
    pcb.comp("C1", "Polar", (10, 10), {1: "A", 2: "B"}, silk=extra.get("silk", (0.0, -2.5)))
    if extra.get("via"):
        pcb.via("X", (9.0, 11.2))
    return gate(pcb.write(tmp_path), "PCB-SILK")


def test_a_footprint_polarity_mark_clear_of_pads_and_text_passes(tmp_path: Path) -> None:
    result = polar(tmp_path)
    assert result.status == "PASS" and result.numbers["silk_strokes"] == 2


def test_a_footprint_mark_on_a_via_or_on_a_text_is_a_silk_finding(tmp_path: Path) -> None:
    result = polar(tmp_path, via=True)
    assert result.status == "REMARK"
    assert {f.objects for f in result.findings} >= {("C1 Top Silk line #1", "via X (9.00, 11.20)")}
    result = polar(tmp_path, silk=(-1.0, 1.2))   # the RefDes right on the "+"
    assert "a silk line or mark lies on a silk text" in text(result)


def test_a_silk_rectangle_is_its_outline_and_a_via_inside_it_is_clear(tmp_path: Path) -> None:
    """DipTrace fills only a FillRect: a Rectangle is four lines, so a via 1 mm inside one touches no silk."""
    def found(kind: str) -> GateResult:
        pcb = Pcb()
        pcb.via("X", (10, 10))
        pcb.shapes.append(f'<Shape Id="0" Layer="Top Silk" LineWidth="0.15" {line((7, 7), (13, 13), kind=kind)}</Shape>')
        return gate(pcb.write(tmp_path), "PCB-SILK")
    assert not [f for f in found("Rectangle").findings if "via X" in str(f.objects)]
    assert [f for f in found("FillRect").findings if "via X" in str(f.objects)]


def test_a_silk_line_without_a_width_is_drawn_0_127_wide(tmp_path: Path) -> None:
    from easyeda_conv.board_reader import read_board
    pcb = Pcb()
    pcb.shapes.append(f'<Shape Id="0" Layer="Top Silk" {line((7, 7), (13, 7), kind="Line")}</Shape>')
    pcb.shapes.append(f'<Shape Id="1" Layer="Top Silk" LineWidth="0.2" {line((7, 9), (13, 9), kind="Line")}</Shape>')
    pcb.shapes.append(f'<Shape Id="2" Layer="Top Silk" {line((7, 11), (7.5, 11.5), kind="FillObround")}</Shape>')
    widths = sorted(round(2 * s.radius, 3) for _layer, s, _label in read_board(pcb.write(tmp_path)).strokes)
    assert widths == [0.127, 0.2, 0.5]   # a filled dot is its own size


def test_a_footprint_mark_turns_with_its_part(tmp_path: Path) -> None:
    from easyeda_conv.board_reader import read_board

    pcb = Pcb()
    pcb.comp("C1", "Polar", (10, 10), {1: "A", 2: "B"}, angle=math.pi / 2, silk=None)
    marks = [s for _l, s, label in read_board(pcb.write(tmp_path)).strokes if label.startswith("C1")]
    assert any(abs(p[0] - 8.8) < 1e-6 and abs(p[1] - 8.7) < 1e-6 for m in marks for p in m.points)


# ------------------------------------------------------------------------- PCB-PIN1


def pin1(tmp_path: Path, *shapes: str, refdes: str = "U1", pattern: str = "Qfn",
         nets: dict[int, str] | None = None) -> GateResult:
    """A part at (10, 10) with silk drawn on the board; the Qfn's pad 1 lies at (8.35, 10.25)."""
    pcb = Pcb()
    pcb.comp(refdes, pattern, (10, 10), nets or {9: "GND"}, silk=None)
    pcb.shapes += [f'<Shape Id="{i}" Layer="Top Silk" LineWidth="0.15" {body}</Shape>'
                   for i, body in enumerate(shapes)]
    return gate(pcb.write(tmp_path), "PCB-PIN1")


def line(*points: tuple[float, float], kind: str = "Polyline") -> str:
    return f'Type="{kind}"><Points>' + "".join(f'<Point X="{x}" Y="{y}"/>' for x, y in points) + "</Points>"


DOT = 'Type="FillObround"><Points><Point X="7.6" Y="10.6"/><Point X="7.9" Y="10.9"/></Points>'
BOX = [(7.8, 7.8), (12.2, 7.8), (12.2, 12.2), (7.8, 12.2), (7.8, 7.8)]


def test_an_ic_without_a_pin_1_mark_fails_and_a_dot_beside_pin_1_passes(tmp_path: Path) -> None:
    result = pin1(tmp_path)
    assert result.status == "FAIL" and result.findings[0].objects[:2] == ("U1", "U1 pad 1")
    assert pin1(tmp_path, DOT).status == "PASS"


def test_a_symmetric_outline_marks_nothing_a_chamfer_at_pin_1_does(tmp_path: Path) -> None:
    assert pin1(tmp_path, line(*BOX)).status == "FAIL"
    chamfered = [(7.8, 7.8), (12.2, 7.8), (12.2, 12.2), (8.8, 12.2), (7.8, 11.2), (7.8, 7.8)]
    assert pin1(tmp_path, line(*chamfered)).status == "PASS"
    twins = 'Type="FillObround"><Points><Point X="12.1" Y="9.1"/><Point X="12.4" Y="9.4"/></Points>'
    assert pin1(tmp_path, DOT, twins).status == "FAIL"   # the same dot at the opposite corner too


def test_a_two_pad_diode_is_marked_at_either_end_but_not_at_both(tmp_path: Path) -> None:
    bar_1, bar_2 = line((8.3, 9.4), (8.3, 10.6), kind="Line"), line((11.7, 9.4), (11.7, 10.6), kind="Line")
    nets = {1: "K", 2: "A"}
    assert pin1(tmp_path, refdes="D1", pattern="Chip", nets=nets).status == "FAIL"
    assert pin1(tmp_path, bar_1, refdes="D1", pattern="Chip", nets=nets).status == "PASS"
    assert pin1(tmp_path, bar_2, refdes="LED1", pattern="Chip", nets=nets).status == "PASS"
    assert pin1(tmp_path, bar_1, bar_2, refdes="D1", pattern="Chip", nets=nets).status == "FAIL"


def test_a_connector_without_a_mark_is_a_remark_and_parts_that_turn_freely_are_not_judged(
        tmp_path: Path) -> None:
    result = pin1(tmp_path, refdes="J5", pattern="Chip", nets={1: "A", 2: "B"})
    assert result.status == "REMARK" and result.numbers["unmarked_connectors"] == 1
    plain = pin1(tmp_path, refdes="C5", pattern="Chip", nets={1: "A", 2: "B"})
    assert plain.status == "PASS" and plain.numbers["parts_judged"] == 0
    polar = gate(_polar_cap(tmp_path), "PCB-PIN1")   # CAP-POLAR, its "+" beside pad 1
    assert polar.status == "PASS" and polar.numbers["parts_judged"] == 1


def _polar_cap(tmp_path: Path) -> Path:
    pcb = Pcb()
    pcb.comp("C1", "Polar", (10, 10), {1: "A", 2: "B"}, silk=None)
    return pcb.write(tmp_path)


# ------------------------------------------------------------------------- PCB-POUREDGE


def pour_edge(tmp_path: Path, *, via: tuple[float, float] | None = None,
              trace: list[tuple] | None = None, keepout_layer: int | None = None,
              land: tuple[float, float] | None = None) -> GateResult:
    """A GND pour on Top whose copper covers the square (0.9, 0.9)-(10.1, 10.1)."""
    pcb = Pcb()
    pcb.pour(0, fill=FILL, outlines=[(SQUARE, 0)], line_width=0.2)
    if land:
        pcb.comp("R1", "Chip", (land[0] - 1.0, land[1]), {1: "SIG", 2: "GND"}, silk=None)   # pad 2 at `land`
    if via:
        pcb.via("GND", via)
    if trace:
        pcb.trace(trace[0], trace[1:])
    if keepout_layer is not None:
        pcb.shapes.append(f'<Shape Id="0" Type="Rectangle" AllLayers="N" Layer="Route Keepout" '
                          f'LayId="{keepout_layer}"><Points><Point X="12" Y="12"/><Point X="14" Y="14"/>'
                          '</Points></Shape>')
    return gate(pcb.write(tmp_path), "PCB-POUREDGE")


def test_a_via_across_the_edge_of_its_pour_fails_one_inside_or_outside_passes(tmp_path: Path) -> None:
    result = pour_edge(tmp_path, via=(10.0, 5.0))   # its 0.6 mm ring reaches x 10.3, the copper 10.1
    assert result.status == "FAIL" and "via stands on the edge of its pour" in text(result)
    assert abs(result.findings[0].measured - 0.2) < 0.01
    assert pour_edge(tmp_path, via=(9.6, 5.0)).status == "PASS"      # 0.2 mm inside
    assert pour_edge(tmp_path, via=(12.0, 5.0)).status == "PASS"     # wholly outside
    assert pour_edge(tmp_path, via=(10.0, 5.0), land=(10.0, 5.0)).status == "PASS"   # in a land of the pour's net


def test_a_trace_along_the_edge_fails_one_leaving_the_pour_passes(tmp_path: Path) -> None:
    result = pour_edge(tmp_path, trace=["GND", (2.0, 10.05), (8.0, 10.05, 0, 0.25)])
    assert result.status == "FAIL" and "runs 6.00 mm along the edge of its pour" in text(result)
    assert pour_edge(tmp_path, trace=["GND", (5.0, 5.0), (5.0, 14.0, 0, 0.25)]).status == "PASS"
    short = ["GND", (8.1, 10.05), (8.9, 10.05, 0, 0.25)]
    assert pour_edge(tmp_path, trace=short).status == "FAIL"
    assert pour_edge(tmp_path, trace=short, land=(8.5, 10.05)).status == "PASS"     # on a land of the pour's net


def test_copper_in_a_keep_out_of_its_layer_fails(tmp_path: Path) -> None:
    result = pour_edge(tmp_path, trace=["SIG", (11.0, 13.0), (15.0, 13.0, 0, 0.25)], keepout_layer=0)
    assert result.status == "FAIL" and "trace lies" in text(result) and "in a keep-out" in text(result)
    other = pour_edge(tmp_path, trace=["SIG", (11.0, 13.0), (15.0, 13.0, 0, 0.25)], keepout_layer=1)
    assert other.status == "PASS"   # the keep-out is the Bottom layer's (LayId 1)


# ------------------------------------------------------------------------- PCB-VIAJOINT


def via_joint(tmp_path: Path, via: tuple[float, float], *traces: list[tuple]) -> GateResult:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 5), {1: "B", 2: "A"}, silk=None)
    pcb.via("A", via)
    for points in traces:
        pcb.trace("A", points)
    return gate(pcb.write(tmp_path), "PCB-VIAJOINT")


def test_a_trace_ends_on_a_via_s_centre(tmp_path: Path) -> None:
    assert via_joint(tmp_path, (8.0, 5.0), [(6, 5), (8, 5, 0, 0.25)]).status == "PASS"
    result = via_joint(tmp_path, (8.1, 5.0), [(6, 5), (8, 5, 0, 0.25)])   # R62 of run 94
    assert result.status == "FAIL" and "0.100 mm off its centre" in text(result)
    tee = via_joint(tmp_path, (8.0, 5.0), [(6, 5), (10, 5, 0, 0.25)], [(8, 5), (8, 8, 0, 0.25)])
    assert tee.status == "PASS" and tee.numbers["joints"] == 2
    tap = via_joint(tmp_path, (8.0, 5.0), [(6, 5), (8, 5, 0, 0.25)], [(8, 5), (8.05, 5, 0, 0.2)])   # inside the pad
    assert tap.status == "PASS"
    stub = via_joint(tmp_path, (8.0, 5.0), [(6, 5), (8, 5, 0, 0.25)], [(8, 5), (8.25, 5, 0, 0.2)])   # pokes out of it
    assert stub.status == "FAIL"


# ------------------------------------------------------------------------- PCB-ANGLES, PCB-JOGS


def test_a_trace_off_the_grid_fails_and_a_rounding_stub_does_not(tmp_path: Path) -> None:
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (12.0, 10.3, 0, 0.25), (13, 10, 0, 0.25)])   # a few degrees off
    assert gate(pcb.write(tmp_path), "PCB-ANGLES").status == "FAIL"
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (12.96, 10, 0, 0.25), (13, 10.02, 0, 0.25)])   # a 0.045 mm stub
    assert gate(pcb.write(tmp_path), "PCB-ANGLES").status == "PASS"


def test_a_right_angle_bend_fails_and_a_45_degree_one_does_not(tmp_path: Path) -> None:
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (11, 10, 0, 0.25), (11, 12, 0, 0.25), (13, 12, 0, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-ANGLES")
    assert result.status == "FAIL" and result.numbers["corners"] == 2
    assert "corner of 90 degrees" in text(result)
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (10, 10, 0, 0.25), (12, 12, 0, 0.25), (13, 12, 0, 0.25)])
    assert gate(pcb.write(tmp_path), "PCB-ANGLES").numbers["corners"] == 0


def test_a_zigzag_fails_and_a_detour_is_a_remark(tmp_path: Path) -> None:
    assert gate(base_board().write(tmp_path), "PCB-JOGS").status == "PASS"
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (10, 10, 0, 0.25), (10.3, 10.3, 0, 0.25), (11.7, 10.3, 0, 0.25),
                      (12, 10, 0, 0.25), (13, 10, 0, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-JOGS")
    assert result.status == "FAIL" and result.numbers["zigzags"] == 2
    assert "two bends that cancel over a 0.30 mm offset" in text(result)
    pcb = base_board(signal=False)
    pcb.trace("SIG", [(9, 10), (9, 15, 0, 0.25), (13, 15, 0, 0.25), (13, 10, 0, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-JOGS")
    assert result.status == "REMARK" and "detour (a remark): 14.0 mm routed" in text(result)


def test_a_trace_led_round_a_via_of_another_net_fails(tmp_path: Path) -> None:
    def board(name: str, points: list[tuple]) -> GateResult:
        pcb = Pcb()
        pcb.comp("R1", "Chip", (5, 5), {1: "B", 2: "A"}, silk=None)
        pcb.via("B", (8.0, 7.0))
        pcb.trace("A", points)
        (tmp_path / name).mkdir()
        return gate(pcb.write(tmp_path / name), "PCB-JOGS")

    past = board("past", [(7.4, 6.0), (7.4, 8.0, 0, 0.2)])
    assert past.numbers["hooks"] == 0 and past.status == "PASS"
    hook = board("hook", [(7.4, 6.2), (7.4, 7.2, 0, 0.2), (7.8, 7.6, 0, 0.2), (8.2, 7.6, 0, 0.2),
                          (8.6, 7.2, 0, 0.2), (8.6, 6.2, 0, 0.2)])
    assert hook.status == "FAIL" and hook.numbers["hooks"] == 1
    assert "runs round" in text(hook) and "a via of B" in text(hook)


# ------------------------------------------------------------------------- PCB-REFDES


def test_every_refdes_is_on_its_silk_readable_and_clear_of_pads(tmp_path: Path) -> None:
    assert gate(base_board().write(tmp_path), "PCB-REFDES").status == "PASS"
    assert "0.56 mm high" in text(gate(base_board(font=2.0).write(tmp_path), "PCB-REFDES"))
    on_pad = gate(base_board(r1_silk=(0.0, 0.0)).write(tmp_path), "PCB-REFDES")
    assert on_pad.status == "FAIL" and "on R1 pad 1" in text(on_pad)
    pcb = base_board()
    pcb.comp("R3", "Chip", (10, 16), {1: "A", 2: "B"}, silk=None)
    result = gate(pcb.write(tmp_path), "PCB-REFDES")
    assert [f.objects for f in result.findings] == [("R3",)]
    assert "RefDes is not on the silk of its side" in text(result)


def test_a_positioned_refdes_keeps_the_board_frame_of_a_turned_part(tmp_path: Path) -> None:
    """DipTrace draws a marking at its offset in the board's frame and its letters at the marking's own angle, whatever
    the part's angle, on the bottom side too; Vert="Bottom" is the descent line, 0.243 mm/pt under the middle of the
    letters (its own PDF of Rev I run-m27: 149 texts, 90 on turned parts)."""
    from easyeda_conv.board_reader import read_board
    pcb = base_board()
    pcb.comp("Q1", "Chip", (10, 30), {1: "A", 2: "B"}, angle=math.pi / 2, silk=(2.0, 0.0))
    pcb.comp("Q2", "Chip", (20, 30), {1: "A", 2: "B"}, angle=math.pi, side="Bottom", silk=(0.0, 2.0),
             mark='Align="Position" Angle="1.5707963"')
    pcb.comp("Q3", "Chip", (30, 30), {1: "A", 2: "B"}, silk=(0.0, -2.0))
    path = pcb.write(tmp_path)
    path.write_text(path.read_text().replace('Vert="Center" X="0.0" Y="-2.0"', 'Vert="Bottom" X="0.0" Y="-2.0"'))
    marks = {t.owner: t for t in read_board(path).texts if t.owner == t.text}
    centre = {r: [round(c, 3) for c in marks[r].shape.centre()] for r in ("Q1", "Q2", "Q3")}
    assert centre == {"Q1": [12.0, 30.0], "Q2": [20.0, 32.0], "Q3": [30.0, round(28.0 + 0.243 * 3, 3)]}
    assert marks["Q1"].angle == 0.0 and math.isclose(marks["Q2"].angle, math.pi / 2, rel_tol=1e-6)


# ------------------------------------------------------------------------- PCB-PAIRFANOUT


def fanout(tmp_path: Path, pattern: str, dp: list[tuple], dm: list[tuple]) -> GateResult:
    pcb = Pcb()
    pcb.comp("D1", pattern, (10, 10), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    for net, lines in (("USB_DP", dp), ("USB_DM", dm)):
        for points in lines:
            pcb.trace(net, points)
    return gate(pcb.write(tmp_path), "PCB-PAIRFANOUT")


def test_a_pair_straight_through_a_part_at_its_pitch_passes(tmp_path: Path) -> None:
    result = fanout(tmp_path, "Pair", [[(9.75, 3), (9.75, 10, 0, 0.2)], [(9.75, 10), (9.75, 17, 0, 0.2)]],
                    [[(10.25, 3), (10.25, 10, 0, 0.2)], [(10.25, 10), (10.25, 17, 0, 0.2)]])
    assert result.status == "PASS" and result.numbers["in_pair_parts"] == 1


def test_a_bend_of_the_pair_right_after_the_part_is_not_its_fan_out(tmp_path: Path) -> None:
    """The pair turns 45 degrees 2 mm past the part: the outer line's corner lies 0.5 * tan(22.5) = 0.207 mm further on,
    so its segment from the pad is that much longer than the inner line's. Both run beside each other from the pad."""
    result = fanout(tmp_path, "Pair", [[(9.75, 3), (9.75, 10, 0, 0.2)], [(9.75, 10), (9.75, 12, 0, 0.2), (8.75, 13, 0, 0.2)]],
                    [[(10.25, 3), (10.25, 10, 0, 0.2)], [(10.25, 10), (10.25, 12.2071, 0, 0.2), (9.25, 13.2071, 0, 0.2)]])
    assert result.status == "PASS" and result.numbers["in_pair_parts"] == 1


def test_a_declared_pair_that_necks_for_most_of_its_length_is_still_coupled(tmp_path: Path) -> None:
    """A pair runs 0.5 mm apart through the part and 1 mm on, then 0.42 mm apart for 13 mm, as between the holes of a
    connector: its pitch is the 0.5 mm, and the neck, no closer than the pair's gap rule, is coupled run too."""
    pcb = Pcb()
    pcb.comp("D1", "Pair", (10, 10), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.diff_pairs = [("USB_DP", "USB_DM")]
    for net, x, to in (("USB_DP", 9.75, 9.79), ("USB_DM", 10.25, 10.21)):
        pcb.trace(net, [(x, 3), (x, 10, 0, 0.2)])
        pcb.trace(net, [(x, 10), (x, 11, 0, 0.2), (to, 11.04, 0, 0.2), (to, 24, 0, 0.2)])
    result = gate(pcb.write(tmp_path), "PCB-PAIRFANOUT")
    assert result.status == "PASS" and result.numbers["in_pair_parts"] == 1


def test_a_pair_that_runs_at_45_degrees_is_judged_along_its_own_direction(tmp_path: Path) -> None:
    """The pair comes diagonally, 0.5 mm apart, to pads 2 mm apart: each line steps 0.65 mm along an axis and runs on
    diagonally to its pad, here in two segments. Its one oblique run per side is the step, not the diagonals."""
    dp = [[(2, 2.354), (8, 8.354, 0, 0.2), (8, 9, 0, 0.2), (8.5, 9.5, 0, 0.2), (9, 10, 0, 0.2)],
          [(9, 10), (9.5, 10.5, 0, 0.2), (10, 11, 0, 0.2), (10.646, 11, 0, 0.2), (16, 16.354, 0, 0.2)]]
    dm = [[(2.354, 2), (9.354, 9, 0, 0.2), (10, 9, 0, 0.2), (10.5, 9.5, 0, 0.2), (11, 10, 0, 0.2)],
          [(11, 10), (11.5, 10.5, 0, 0.2), (12, 11, 0, 0.2), (12, 11.646, 0, 0.2), (16.354, 16, 0, 0.2)]]
    result = fanout(tmp_path, "Chip", dp, dm)
    assert result.status == "PASS" and result.numbers["in_pair_parts"] == 1


def _spread(x: float, pad: float, leave: float, stub: float, square: bool = False) -> list[list[tuple]]:
    """A line of the pair at x out to its pad at (pad, 10) and back: it leaves the pair `leave` mm
    before the jog, jogs at 45 degrees (or square), and runs `stub` mm straight into the pad."""
    jog = abs(x - pad)
    near, far = 10 - stub - (0 if square else jog), 10 + stub + (0 if square else jog)
    return [[(x, 3), (x, near, 0, 0.2), (pad, 10 - stub, 0, 0.2), (pad, 10, 0, 0.2)],
            [(pad, 10), (pad, 10 + stub, 0, 0.2), (x, far, 0, 0.2), (x, 17, 0, 0.2)]]


def test_a_symmetric_fan_out_with_45_degree_jogs_passes(tmp_path: Path) -> None:
    """About 2.5 mm per line, as a three-pin ESD part on a 0.5 mm pair takes: under TI's 6.35 mm."""
    result = fanout(tmp_path, "Chip", _spread(9.75, 9.0, 0, 0.2), _spread(10.25, 11.0, 0, 0.2))
    assert result.status == "PASS" and result.numbers["in_pair_parts"] == 1


def test_an_asymmetric_or_square_fan_out_fails(tmp_path: Path) -> None:
    long_dp = [[(9.75, 3), (9.75, 4, 0, 0.2), (9, 4.75, 0, 0.2), (9, 10, 0, 0.2)],
               [(9, 10), (9, 15.25, 0, 0.2), (9.75, 16, 0, 0.2), (9.75, 17, 0, 0.2)]]
    result = fanout(tmp_path, "Chip", long_dp, _spread(10.25, 11.0, 0, 2.75))
    assert result.status == "FAIL" and "is not symmetric" in text(result)
    square = fanout(tmp_path, "Chip", _spread(9.75, 9.0, 0, 2.0, True), _spread(10.25, 11.0, 0, 2.0, True))
    assert square.status == "FAIL" and "a 90 degree turn" in text(square)
    assert all(f.measured < 6.35 for f in square.findings)   # short enough; the turns fail it


# ------------------------------------------------------------------------- copper drawn on a layer


def drawn(tmp_path: Path, *shapes: tuple[str, str | None, tuple[float, float, float, float]],
          keepout: tuple[float, float, float, float] | None = None) -> Path:
    """R1 (A, B) at (5, 10) and R2 (A, C) at (5, 14), nothing routed; copper shapes drawn on Top
    as DipTrace saves them (Layer="Signal/Plane"): (type, net or None, box)."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 10), {1: "A", 2: "B"}, silk=(0.0, -2.0))
    pcb.comp("R2", "Chip", (5, 14), {1: "A", 2: "C"}, silk=(0.0, 2.0))
    for i, (kind, net, (x0, y0, x1, y1)) in enumerate(shapes):
        net_id = f' NetId="{pcb._net(net)}"' if net else ""
        corners = [(x0, y0), (x1, y1)] if kind == "FillRect" else [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        pcb.shapes.append(f'<Shape Id="{90 + i}" Type="{kind}" AllLayers="N" Layer="Signal/Plane" LayId="0"'
                          f'{net_id}><Points>' + "".join(f'<Point X="{x}" Y="{y}"/>' for x, y in corners)
                          + "</Points></Shape>")
    if keepout:
        x0, y0, x1, y1 = keepout
        pcb.shapes.append(f'<Shape Id="80" Type="Rectangle" AllLayers="N" Layer="Route Keepout" LayId="0">'
                          f'<Points><Point X="{x0}" Y="{y0}"/><Point X="{x1}" Y="{y1}"/></Points></Shape>')
    return pcb.write(tmp_path)


def test_copper_drawn_on_a_layer_is_read_with_its_net_or_the_net_it_touches(tmp_path: Path) -> None:
    from easyeda_conv.board_reader import read_board

    board = read_board(drawn(tmp_path, ("Polygon", "A", (3.6, 9.6, 4.4, 14.4)),
                             ("FillRect", None, (3.0, 9.8, 3.7, 10.2))))
    shapes = {p.number: p for p in board.pads if p.copper}
    assert shapes["90"].net == "A" and shapes["90"].layers == frozenset({0}) and shapes["90"].shape.filled
    assert shapes["91"].net == "A"            # no NetId: the net of the copper it touches
    assert board.stats["copper_shapes"] == 2 and not shapes["90"].part


def test_drawn_copper_joins_pads_and_keeps_its_clearance_and_keep_outs(tmp_path: Path) -> None:
    joined = drawn(tmp_path, ("Polygon", "A", (3.6, 9.6, 4.4, 14.4)))
    assert gate(joined, "PCB-UNROUTED").status == "PASS"   # the shape joins R1.1 to R2.1
    assert gate(joined, "PCB-SILK").status == "PASS"       # silk over drawn copper is no finding
    loose = drawn(tmp_path, ("Polygon", "A", (3.6, 9.6, 4.4, 14.4)), ("Polygon", "A", (15, 15, 16, 16)))
    assert "copper that joins none of the net's pads" in text(gate(loose, "PCB-UNROUTED"))
    near = drawn(tmp_path, ("Polygon", "A", (3.6, 9.6, 5.4, 14.4)))   # 0.1 mm from R1.2 and R2.2
    result = gate(near, "PCB-CLEARANCE")
    assert result.status == "FAIL" and {f.objects[:2] for f in result.findings} == {
        ("R1 pad 2", "copper shape #90 A"), ("R2 pad 2", "copper shape #90 A")}
    kept = drawn(tmp_path, ("Polygon", "A", (3.6, 9.6, 4.4, 14.4)), keepout=(4.2, 12.0, 4.8, 12.4))
    result = gate(kept, "PCB-POUREDGE")
    assert result.status == "FAIL" and "lies 0.200 mm in a keep-out" in text(result)


# ------------------------------------------------------------------------- PCB-WIDTH


def test_a_rules_file_that_gives_a_supply_net_no_current_fails(tmp_path: Path) -> None:
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"land_patterns": {}}))
    path = base_board().write(tmp_path)
    result = gate(path, "PCB-WIDTH", rules=rules)
    assert result.status == "FAIL" and result.numbers["supply_nets_without_current"] == ["+5V"]
    assert 'declare its current ("nets")' in text(result)
    rules.write_text(json.dumps({"nets": {"+5V": 1.0}}))
    assert gate(path, "PCB-WIDTH", rules=rules).status == "PASS"
    assert gate(path, "PCB-WIDTH").status == "PASS"   # no rules file: the 0.5 mm default, as before


# ------------------------------------------------------------------------- PCB-NARROWED


def test_a_trace_narrower_than_the_reference_drew_it_at_a_pad_fails(tmp_path: Path) -> None:
    from makepcb.board_gates import narrowed
    from easyeda_conv.board_reader import read_board

    wide = base_board(signal=False)
    wide.trace("SIG", [(9, 10), (13, 10, 0, 0.5)])
    (tmp_path / "reference").mkdir()
    (tmp_path / "rework").mkdir()
    reference = read_board(wide.write(tmp_path / "reference"))
    assert narrowed(reference, reference).status == "PASS"
    thin = base_board(signal=False)
    thin.trace("SIG", [(9, 10), (13, 10, 0, 0.2)])
    result = narrowed(read_board(thin.write(tmp_path / "rework")), reference)
    assert result.status == "FAIL" and "0.20 mm wide where the reference board drew 0.50 mm" in text(result)


def test_a_trace_as_wide_as_the_via_it_runs_to_is_not_narrowed(tmp_path: Path) -> None:
    from makepcb.board_gates import narrowed
    from easyeda_conv.board_reader import read_board

    def board(name: str, width: float):
        pcb = Pcb()
        pcb.comp("R1", "Chip", (5, 5), {1: "B", 2: "A"}, silk=None)
        pcb.via("A", (8.0, 5.0))                      # a 0.6 mm via
        pcb.trace("A", [(6, 5), (8, 5, 0, width)])
        (tmp_path / name).mkdir()
        return read_board(pcb.write(tmp_path / name))

    reference = board("reference", 0.8)
    assert narrowed(board("via-wide", 0.6), reference).status == "PASS"
    result = narrowed(board("thin", 0.4), reference)
    assert result.status == "FAIL" and "0.40 mm wide where the reference board drew 0.80 mm" in text(result)
