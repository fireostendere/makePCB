"""ECAD/MCAD read-only bridge: the datum and its transforms, pin-to-pad fit, clash under tolerance, enclosure,
connector openings, screw access, the STEP bounding-box reader."""

from __future__ import annotations

import copy
import math
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from easyeda_conv.geom import transform
from makepcb.mcad_bridge import (Dim, Envelope, Model, Opening, Part, Screw, analyze, apply, board_matrix,
                                 read_parts, step_box)
from makepcb.synthetic import Pcb

FIXTURE = Path(__file__).parent / "fixtures" / "attiny85-arduino-clone-pcb.dipxml"
T = 1.6   # board thickness
CHIP = (-1.0, -0.6, 0.0, 1.0, 0.6, 1.0)   # the body of the synthetic Chip pattern (pads 1 x 1 at x = -1, +1)


def close(a, b) -> bool:
    return all(math.isclose(x, y, abs_tol=1e-9) for x, y in zip(a, b, strict=True))


def chip(ref, at, *, angle=0.0, bottom=False, box=CHIP, tol=0.1, pin1=(-1.0, 0.0, 0.0), exact=True, **model):
    return Part(ref, at, angle, bottom, Model(box, exact, pin1=pin1, **model), tol, tol)


def board_of(tmp_path, *comps):
    pcb = Pcb()
    for ref, pattern, at, *more in comps:
        pcb.comp(ref, pattern, at, {1: f"{ref}A", 2: f"{ref}B"}, silk=None, **(more[0] if more else {}))
    return read_board(pcb.write(tmp_path))


# ------------------------------------------------------------------------------ the datum


def test_transforms_compose_against_hand_computed_points() -> None:
    m = Model(CHIP, True)
    # 90 degrees with a model offset: model (1, 0, 0) -> part (2, 0, 0.5) -> turned (0, 2) -> board (10, 7, 0.5)
    part = Part("U1", (10.0, 5.0), math.pi / 2, False, Model(CHIP, True, offset=(1.0, 0.0, 0.5)))
    assert close(apply(board_matrix(part, T), (1.0, 0.0, 0.0)), (10.0, 7.0, 0.5))
    # 180 degrees: (1, 2, 3) -> (-1, -2) -> (9, 3, 3)
    assert close(apply(board_matrix(Part("U1", (10.0, 5.0), math.pi, False, m), T), (1, 2, 3)), (9.0, 3.0, 3.0))
    # bottom side: X and Z mirrored, hung under the bottom surface: (1, 2, 3) -> (-1, 2, -3) -> (9, 7, -4.6)
    assert close(apply(board_matrix(Part("U1", (10.0, 5.0), 0.0, True, m), T), (1, 2, 3)), (9.0, 7.0, -4.6))
    # bottom side turned 90: (-1, 2) -> (-2, -1) -> (8, 4), as board_reader places a bottom pad
    got = apply(board_matrix(Part("U1", (10.0, 5.0), math.pi / 2, True, m), T), (1, 2, 3))
    assert close(got, (8.0, 4.0, -4.6))
    assert close(got[:2], transform((1, 2), at=(10.0, 5.0), angle=math.pi / 2, flip_x=True))
    # model rotation about X then Z, and scale: (0, 1, 0) -> X 90 -> (0, 0, 1); (1, 0, 0) -> Z 90 -> (0, 1, 0)
    turned = Part("U1", (0.0, 0.0), 0.0, False, Model(CHIP, True, rotate=(90.0, 0.0, 90.0), scale=(2.0, 2.0, 2.0)))
    assert close(apply(board_matrix(turned, T), (0, 1, 0)), (0.0, 0.0, 2.0))
    assert close(apply(board_matrix(turned, T), (1, 0, 0)), (0.0, 2.0, 0.0))


# ------------------------------------------------------------------------------ pin-to-pad


def test_pin_to_pad_needs_the_box_over_the_pads_and_pin_one_on_pad_one(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (15, 15), {"angle": math.pi / 2,
                                                                                  "side": "Bottom"}))
    good = {"C1": chip("C1", (5, 5)), "C2": chip("C2", (15, 15), angle=math.pi / 2, bottom=True)}
    result = analyze(board, good, T)
    assert result.status == "PASS" and result.checks["pin_to_pad"] == {"evaluated": 2, "required": 2,
                                                                       "status": "PASS"}
    for wrong in (chip("C1", (5, 5), pin1=(1.0, 0.0, 0.0)),               # pin 1 on pad 2
                  chip("C1", (5, 5), rotate=(0.0, 0.0, 90.0)),             # the body across the pads
                  chip("C1", (5, 5), offset=(0.5, 0.0, 0.0))):             # 0.5 mm off the pads
        result = analyze(board, good | {"C1": wrong}, T)
        assert result.status == "FAIL" and result.checks["pin_to_pad"]["status"] == "FAIL"
    result = analyze(board, good | {"C1": chip("C1", (5, 5), pin1=None)}, T)
    assert result.status == "INCOMPLETE" and any("pin 1" in line for line in result.incomplete)


# ------------------------------------------------------------------------------ clash


def test_bodies_overlapping_in_plan_but_not_in_height_do_not_clash(tmp_path: Path) -> None:
    """Top against bottom, and a raised box over a low one. A part truly under an overhang is NOT modelled: a box
    standing on the board fills the overhang, so only a box that itself starts above the other is clear of it."""
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (5, 5), {"side": "Bottom"}))
    parts = {"C1": chip("C1", (5, 5)), "C2": chip("C2", (5, 5), bottom=True)}
    result = analyze(board, parts, T)
    assert result.checks["clash"]["status"] == "PASS" and result.status == "PASS"
    raised = chip("C2", (5, 5), box=(-1.0, -0.6, 2.0, 1.0, 0.6, 3.0))
    assert analyze(board, parts | {"C2": raised}, T).checks["clash"]["status"] == "PASS"


@pytest.mark.parametrize("gap, status, kind", [(1.5, "FAIL", "findings"), (2.0, "INCOMPLETE", "within"),
                                               (3.0, "PASS", None)])
def test_a_clash_is_certain_within_tolerance_or_clear(tmp_path: Path, gap, status, kind) -> None:
    """Bodies 2 mm long +/- 0.2: they meet at minimum material under 1.8 mm apart, at maximum under 2.2 mm."""
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (5 + gap, 5)))
    parts = {"C1": chip("C1", (5, 5), tol=0.2), "C2": chip("C2", (5 + gap, 5), tol=0.2)}
    result = analyze(board, parts, T)
    assert result.status == status
    assert len(result.findings) == (kind == "findings") and len(result.within_tolerance) == (kind == "within")


def test_a_step_outer_bound_never_proves_a_clash(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (6, 5)))
    parts = {"C1": chip("C1", (5, 5), exact=False), "C2": chip("C2", (6, 5), exact=False)}
    result = analyze(board, parts, T)
    assert result.status == "INCOMPLETE" and not result.findings and result.incomplete


def test_a_missing_model_is_incomplete_not_passed(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (15, 15)))
    result = analyze(board, {"C1": chip("C1", (5, 5)), "C2": Part("C2", (15, 15), 0.0, False, None)}, T)
    assert result.status == "INCOMPLETE"
    assert result.missing == ["C2: no 3D model in the board file"]
    assert result.checks["bodies"] == {"evaluated": 1, "required": 2, "status": "INCOMPLETE"}


def test_an_unknown_tolerance_is_incomplete_not_passed(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (7, 5)))
    result = analyze(board, {"C1": chip("C1", (5, 5)), "C2": chip("C2", (7, 5), tol=None)}, T)
    assert result.status == "INCOMPLETE" and not result.findings
    assert any(line.startswith("clash: C1, C2") for line in result.incomplete)


def test_zero_parts_evaluated_is_never_pass(tmp_path: Path) -> None:
    assert analyze(read_board(Pcb().write(tmp_path)), {}, T).status == "INCOMPLETE"
    board = board_of(tmp_path, ("H1", "Chip", (5, 5)))
    assert analyze(board, {}, T, bodiless=frozenset({"H1"})).status == "INCOMPLETE"


# ------------------------------------------------------------------------------ enclosure


def test_a_body_past_the_keep_in_height_fails(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)))
    tall = {"C1": chip("C1", (5, 5), box=(-1.0, -0.6, 0.0, 1.0, 0.6, 6.0))}
    assert analyze(board, tall, T, envelope=Envelope(top=Dim(5.0, 0.2))).status == "FAIL"
    assert analyze(board, tall, T, envelope=Envelope(top=Dim(8.0, 0.2))).status == "PASS"
    assert analyze(board, tall, T, envelope=Envelope(top=Dim(8.0, None))).status == "INCOMPLETE"


def test_a_connector_short_of_its_opening_fails_and_one_reaching_through_passes(tmp_path: Path) -> None:
    """J1's body is 8 x 6 x 3 mm; the opening is in the +x wall of the enclosure at x = 20, and the body must stand
    0.5 mm past the wall's inner face."""
    envelope = Envelope(inner=(0.0, 0.0, 20.0, 20.0), inner_tol=0.1)
    opening = Opening("J1", "+x", (6.0, 14.0), (-0.5, 4.0), 0.5, 0.1)
    for x, status in ((17.0, "PASS"), (15.0, "FAIL")):
        board = board_of(tmp_path, ("J1", "Header", (x, 10)))
        parts = {"J1": chip("J1", (x, 10), box=(-4.0, -3.0, 0.0, 4.0, 3.0, 3.0), pin1=(-1.27, 0.0, 0.0))}
        result = analyze(board, parts, T, envelope=envelope, openings=(opening,))
        assert result.checks["connector"]["status"] == status and result.status == status


def test_a_tall_capacitor_in_a_screws_access_cylinder_fails(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (10, 10)))
    parts = {"C1": chip("C1", (10, 10), box=(-1.0, -0.6, 0.0, 1.0, 0.6, 10.0))}
    screw = Screw((11.5, 10.0), False, head_d=5.0, head_h=3.0, driver_d=3.0, reach=20.0)
    result = analyze(board, parts, T, screws=(screw,))
    assert result.status == "FAIL" and result.checks["screw"]["status"] == "FAIL"
    far = Screw((16.0, 16.0), False, head_d=5.0, head_h=3.0, driver_d=3.0, reach=20.0)
    assert analyze(board, parts, T, screws=(far,)).checks["screw"]["status"] == "PASS"


def test_the_board_is_unchanged_after_analysis(tmp_path: Path) -> None:
    board = board_of(tmp_path, ("C1", "Chip", (5, 5)), ("C2", "Chip", (6, 5)))
    before = copy.deepcopy(board)
    analyze(board, {"C1": chip("C1", (5, 5)), "C2": chip("C2", (6, 5))}, T,
            envelope=Envelope(top=Dim(5.0, 0.1), inner=(0, 0, 20, 20), inner_tol=0.1),
            screws=(Screw((5.0, 5.0), False, 5.0, 3.0, 3.0, 20.0),))
    assert board == before


# ------------------------------------------------------------------------------ readers


STEP = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION((''),'2;1');
ENDSEC;
DATA;
#1=PRODUCT('C0805','Chip capacitor 0805','',(#2));
#2=PRODUCT_CONTEXT('',#3,'mechanical');
#4=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));
#10=CARTESIAN_POINT('',(-1.,-0.625,0.));
#11=CARTESIAN_POINT('',(1.,0.625,1.4));
#12=CARTESIAN_POINT('',(7.,7.));
{extra}ENDSEC;
END-ISO-10303-21;
"""
CIRCLE = """#20=CARTESIAN_POINT('',(0.,0.,0.7));
#21=DIRECTION('',(0.,0.,1.));
#22=DIRECTION('',(1.,0.,0.));
#23=AXIS2_PLACEMENT_3D('',#20,#21,#22);
#24=CIRCLE('',#23,1.5);
"""


def test_step_bounding_box_from_a_tiny_hand_written_file() -> None:
    """3D points only (the 2D pcurve point is left out); a circle grows the box by its radius about its centre."""
    assert step_box(STEP.format(extra="")) == ((-1.0, -0.625, 0.0, 1.0, 0.625, 1.4), "Chip capacitor 0805")
    assert step_box(STEP.format(extra=CIRCLE))[0] == (-1.5, -1.5, -0.8, 1.5, 1.5, 2.2)
    inch = STEP.format(extra="").replace("SI_UNIT(.MILLI.,.METRE.)", "CONVERSION_BASED_UNIT('INCH',#5)")
    assert step_box(inch)[0] == pytest.approx((-25.4, -15.875, 0.0, 25.4, 15.875, 35.56))
    box, why = step_box(STEP.format(extra="#30=NEXT_ASSEMBLY_USAGE_OCCURRENCE('','','',#1,#1,$);\n"))
    assert box is None and "CAD kernel" in why


def test_read_parts_takes_the_step_box_beside_the_board_and_lists_a_missing_file(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("C1", "Chip", (5, 5), {1: "A", 2: "B"}, silk=None)
    xml = pcb.xml()
    end = xml.index(b"</Pattern>", xml.index(b"<Name>CHIP</Name>"))
    model = (b'<Model3D Mirror="N" Units="mm" Type="File"><Filename><Path>chip.step</Path></Filename>'
             b'<Rotate X="0" Y="0" Z="90"/><Offset X="0" Y="0" Z="0"/><Zoom X="1" Y="1" Z="1"/></Model3D>')
    path = tmp_path / "board.dipxml"
    path.write_bytes(xml[:end] + model + xml[end:])
    missing = read_parts(path)["C1"].model
    assert missing is not None and missing.box is None and "not found" in missing.source
    (tmp_path / "chip.step").write_text(STEP.format(extra=""))
    found = read_parts(path)["C1"]
    assert found.model.box == (-1.0, -0.625, 0.0, 1.0, 0.625, 1.4) and not found.model.exact
    assert found.model.rotate == (0.0, 0.0, 90.0) and found.tol_xy is None
    # the model turned 90 degrees lies across the pads: the identity check says so
    result = analyze(read_board(path), {"C1": found}, T)
    assert result.status == "FAIL" and "long axis" in result.findings[0].message


def test_read_parts_takes_a_generated_body_from_its_outline_and_height() -> None:
    """CAPC200X125X140 in the fixture: Top Outline 2.0 x 1.25 mm, AutoHeight 0.055118 in = 1.4 mm, as its name says;
    the USB socket's STEP file is not shipped with the fixture."""
    parts = read_parts(FIXTURE)
    boxes = [p.model.box for p in parts.values() if p.model is not None and p.model.box is not None]
    assert any(close(b, (-1.0, -0.625, 0.0, 1.0, 0.625, 1.4)) for b in [tuple(round(v, 4) for v in b)
                                                                          for b in boxes])
    assert any(p.model is not None and "10118194-0001lf.stp" in p.model.source and p.model.box is None
               for p in parts.values())
