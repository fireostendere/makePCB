"""PCB-LANDPATTERN: a part sits on the land pattern its data sheet recommends."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

from easyeda_conv.geom import transform
from makepcb.synthetic import QFN_LAND, Pcb

from makepcb import GateResult, run_gates

AT, ANGLE = (10.0, 10.0), math.pi / 2


def board(tmp_path: Path, vias: list[tuple[float, float]] | None = None, side: str = "Bottom") -> Path:
    """U1 on the Qfn pattern, turned 90 degrees on the bottom side, with vias at these
    places of its own frame (default: the data sheet's two)."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", AT, {9: "GND"}, angle=ANGLE, side=side)
    for p in [(-0.5, -0.5), (0.5, 0.5)] if vias is None else vias:
        pcb.via("GND", transform(p, at=AT, angle=ANGLE, flip_x=side == "Bottom"))
    return pcb.write(tmp_path)


def rules(tmp_path: Path, record: dict[str, Any] | None = None, **extra: Any) -> Path:
    path = tmp_path / "rules.json"
    lands = {} if record is None else {"QFN8 example": {**record, "parts": ["U1"]}}
    path.write_text(json.dumps({"land_patterns": lands, **extra}))
    return path


def land(path: Path, rules_path: Path) -> GateResult:
    return next(g for g in run_gates(path, rules=rules_path) if g.id == "PCB-LANDPATTERN")


def text(gate: GateResult) -> str:
    return " | ".join(f.message for f in gate.findings)


def test_a_part_on_its_data_sheet_land_pattern_passes(tmp_path: Path) -> None:
    gate = land(board(tmp_path), rules(tmp_path, QFN_LAND))
    assert gate.status == "PASS", text(gate)
    assert gate.numbers["parts_checked"] == 1 and gate.numbers["fit_mm"]["U1"] < 1e-6


def test_the_top_side_placement_fits_as_well(tmp_path: Path) -> None:
    assert land(board(tmp_path, side="Top"), rules(tmp_path, QFN_LAND)).status == "PASS"


def test_a_pad_of_another_size_fails(tmp_path: Path) -> None:
    record = copy.deepcopy(QFN_LAND)
    record["pads"][0]["size"] = [0.665, 0.28]  # a library footprint, not the data sheet's
    gate = land(board(tmp_path), rules(tmp_path, record))
    assert gate.status == "FAIL" and "pad 1 is 0.600 x 0.250" in text(gate)


def test_a_via_in_the_thermal_pad_off_the_data_sheet_places_fails(tmp_path: Path) -> None:
    gate = land(board(tmp_path, vias=[(-0.5, -0.5), (0.5, 0.5), (0.2, -0.3)]),
                rules(tmp_path, QFN_LAND))
    assert gate.status == "FAIL" and "the data sheet puts no via there" in text(gate)


def test_missing_thermal_vias_fail_unless_the_data_sheet_calls_them_optional(tmp_path: Path) -> None:
    gate = land(board(tmp_path, vias=[(-0.5, -0.5)]), rules(tmp_path, QFN_LAND))
    assert "1 of the data sheet's 2 vias are missing" in text(gate)
    record = copy.deepcopy(QFN_LAND)
    record["pads"][4]["thermal_vias"]["optional"] = True
    assert land(board(tmp_path, vias=[(-0.5, -0.5)]), rules(tmp_path, record)).status == "PASS"


def test_paste_over_the_whole_thermal_pad_fails_against_the_data_sheet_stencil(tmp_path: Path) -> None:
    record = copy.deepcopy(QFN_LAND)
    record["pads"][4]["paste"] = "pad"
    gate = land(board(tmp_path), rules(tmp_path, record))
    assert "no stencil opening 2 x 2" in text(gate) and "is not in the data sheet's stencil" in text(gate)


def test_a_part_without_a_land_pattern_record_fails_unless_exempt_for_a_reason(tmp_path: Path) -> None:
    gate = land(board(tmp_path), rules(tmp_path))
    assert gate.status == "FAIL" and "no land pattern taken from its data sheet" in text(gate)
    assert land(board(tmp_path), rules(tmp_path, land_pattern_exempt={"U1": " "})).status == "FAIL"
    exempt = rules(tmp_path, land_pattern_exempt={"U1": "house solder jumper, no data sheet"})
    assert land(board(tmp_path), exempt).status == "PASS"


def test_a_record_without_its_data_sheet_source_fails(tmp_path: Path) -> None:
    record = {key: value for key, value in QFN_LAND.items() if key != "source"}
    assert "names no data sheet page" in text(land(board(tmp_path), rules(tmp_path, record)))


# ------------------------------------------------------------------------- PCB-VIAINPAD


def viainpad(path: Path, rules_path: Path | None = None) -> GateResult:
    options = {} if rules_path is None else {"rules": rules_path}
    return next(g for g in run_gates(path, **options) if g.id == "PCB-VIAINPAD")


def test_a_via_in_or_against_a_soldered_pad_fails(tmp_path: Path) -> None:
    for at, message in (((9.0, 10.0), "via in the pad"), ((9.85, 10.0), "no solder-mask web")):
        pcb = Pcb()
        pcb.comp("R1", "Chip", (8, 10), {1: "A", 2: "B"})
        pcb.via("B", at)
        gate = viainpad(pcb.write(tmp_path))
        assert gate.status == "FAIL" and message in text(gate)
    pcb = Pcb()
    pcb.comp("R1", "Chip", (8, 10), {1: "A", 2: "B"})
    pcb.via("B", (10.0, 10.0))  # 0.2 mm of mask between the via and the pad
    assert viainpad(pcb.write(tmp_path)).status == "PASS"


def test_the_data_sheet_thermal_vias_are_left_to_the_land_pattern_gate(tmp_path: Path) -> None:
    assert viainpad(board(tmp_path), rules(tmp_path, QFN_LAND)).status == "PASS"
    assert viainpad(board(tmp_path), rules(tmp_path)).status == "FAIL"  # no record: vias in a pad


# ------------------------------------------------------------------------- PCB-THERMAL


def thermal_board(tmp_path: Path, *, foreign: bool = False, bottom_gnd: bool = True, bare: bool = True) -> Path:
    """U1 on the top side with the data sheet's two vias, GND poured on the layers asked for."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", AT, {9: "GND"}, angle=ANGLE, side="Top")
    for p in [(-0.5, -0.5), (0.5, 0.5)]:
        pcb.via("GND", transform(p, at=AT, angle=ANGLE))
    pcb.pour(0)
    if bottom_gnd:
        pcb.pour(1)
    if foreign:  # a signal crossing under the thermal pad on the bottom layer
        pcb.trace("SIG", [(8, 9.2), (12, 9.2, 1, 0.2)])
    if bare:     # the far side's copper under the pad is open in the solder mask
        x, y = AT
        pcb.shapes.append(f'<Shape Id="90" Type="Rectangle" Layer="Bottom Mask" LineWidth="0"><Points>'
                          f'<Point X="{x - 2}" Y="{y - 2}"/><Point X="{x + 2}" Y="{y + 2}"/></Points></Shape>')
    return pcb.write(tmp_path)


def thermal(path: Path, rules_path: Path) -> GateResult:
    return next(g for g in run_gates(path, rules=rules_path) if g.id == "PCB-THERMAL")


def test_a_thermal_pad_with_its_net_on_every_layer_passes(tmp_path: Path) -> None:
    gate = thermal(thermal_board(tmp_path), rules(tmp_path, QFN_LAND))
    assert gate.status == "PASS", text(gate)
    assert gate.numbers["thermal_pads"] == 1


def test_solder_mask_over_the_far_side_of_a_thermal_pad_fails(tmp_path: Path) -> None:
    gate = thermal(thermal_board(tmp_path, bare=False), rules(tmp_path, QFN_LAND))
    assert gate.status == "FAIL" and "no mask opening over 2 of its 2 via(s)" in text(gate)


def test_a_signal_under_the_thermal_pad_fails(tmp_path: Path) -> None:
    gate = thermal(thermal_board(tmp_path, foreign=True), rules(tmp_path, QFN_LAND))
    assert gate.status == "FAIL" and "copper of SIG under the thermal pad" in text(gate)


def test_a_thermal_via_with_no_copper_of_its_net_on_a_layer_fails(tmp_path: Path) -> None:
    gate = thermal(thermal_board(tmp_path, bottom_gnd=False), rules(tmp_path, QFN_LAND))
    assert gate.status == "FAIL" and "the via stitches no GND copper on this layer" in text(gate)


# ------------------------------------------------------------------------- PCB-STUB


def stub(path: Path) -> GateResult:
    return next(g for g in run_gates(path) if g.id == "PCB-STUB")


def test_a_trace_ending_in_the_air_is_a_stub_one_tapping_its_pour_is_not(tmp_path: Path) -> None:
    from makepcb.synthetic import base_board

    assert stub(base_board().write(tmp_path)).status == "PASS"
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (11, 12, 0, 0.25)])           # off R1.2 into nothing
    gate = stub(pcb.write(tmp_path))
    assert gate.status == "FAIL" and "a stub" in text(gate)
    pcb = base_board()
    pcb.trace("GND", [(15, 10), (16, 13, 0, 0.25)])          # off R2.2 into the GND pour: a tap
    assert stub(pcb.write(tmp_path)).status == "PASS"
    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (11, 10, 0, 0.25, "via"), (11, 13, 1, 0.25)])   # down a via into nothing
    gate = stub(pcb.write(tmp_path))
    assert gate.status == "FAIL" and len(gate.findings) == 1
    pcb = base_board()
    pcb.trace("GND", [(15, 10), (16, 11, 0, 0.25, "via"), (16, 13, 1, 0.25)])  # via into the bottom GND pour
    assert stub(pcb.write(tmp_path)).status == "PASS"


def test_a_stub_whose_last_segment_is_shorter_than_the_trace_is_wide_is_still_a_stub(tmp_path: Path) -> None:
    from makepcb.synthetic import base_board

    pcb = base_board()
    pcb.trace("SIG", [(9, 10), (11, 12, 0, 0.25), (11.05, 12.05, 0, 0.25)])   # the end sits on the segment before
    gate = stub(pcb.write(tmp_path))
    assert gate.status == "FAIL" and len(gate.findings) == 1


def test_a_via_in_a_test_point_fails_the_via_in_pad_gate(tmp_path: Path) -> None:
    """A probe lands on a test point's pad; a via in it puts a hole there (the KVM board's CC_BP)."""
    from makepcb.synthetic import Pcb
    pcb = Pcb()
    pcb.comp("TP1", "TestPoint", (10, 10), {1: "A"})
    pcb.comp("TP2", "TestPoint", (14, 10), {1: "B"})
    pcb.via("A", (10.0, 10.0))     # in TP1
    pcb.via("B", (15.6, 10.0))     # beside TP2
    found = run_gates(pcb.write(tmp_path))
    gate = next(g for g in found if g.id == "PCB-VIAINPAD")
    assert [(f.objects[0], f.message) for f in gate.findings] == [
        ("TP1 pad TP", "via in a test point: the probe lands on its hole")]
    assert gate.numbers["test_points"] == 2


# ------------------------------------------------------------------------- PCB-DECOUPLING


def decoupling_board(tmp_path: Path, cap_x: float, via: bool) -> Path:
    """U1 with +5V on pad 1 (left edge at x 8.05); C1 between GND (pad 1) and +5V (pad 2) to its left."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"})
    pcb.comp("C1", "Chip", (cap_x, 10.25), {1: "GND", 2: "+5V"})
    if via:
        pcb.via("GND", (cap_x - 1.0, 11.6))
    return pcb.write(tmp_path)


def decoupling(path: Path) -> GateResult:
    return next(g for g in run_gates(path) if g.id == "PCB-DECOUPLING")


def test_a_supply_capacitor_at_its_pin_with_a_ground_via_passes(tmp_path: Path) -> None:
    gate = decoupling(decoupling_board(tmp_path, 6.0, via=True))     # +5V pad 0.55 mm from U1 pad 1
    assert gate.status == "PASS", text(gate)
    assert gate.numbers["capacitors"] == 1


def test_a_supply_capacitor_far_from_its_pin_or_without_a_ground_via_fails(tmp_path: Path) -> None:
    gate = decoupling(decoupling_board(tmp_path, 3.0, via=False))    # 3.55 mm, and no via at all
    assert gate.status == "FAIL"
    assert "+5V pad 3.55 mm from the nearest pin it can serve (U1 pad 1)" in text(gate)
    assert "no ground via within 1 mm of the ground pad" in text(gate)



def test_the_supply_runs_into_the_capacitor_and_on_to_the_pin(tmp_path: Path) -> None:
    """Reviewer, 2026-12-18: "а чо он не кладет конденсаторы прям на дорожки?". The supply from R5 into U1 pad 1
    passes C1's +5V pad: a trace straight to the pin with C1 on a branch off it fails."""
    def board(inline: bool, source: str = "R5", value: str = "") -> Path:
        pcb = Pcb()
        pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"})
        pcb.comp("C1", "Chip", (6.0, 10.25), {1: "GND", 2: "+5V"})
        pcb.comp(source, "Chip", (8, 4), {1: "X", 2: "+5V"}, value=value)          # the supply comes from R5 pad 2 at (9, 4)
        pcb.via("GND", (5.0, 11.6))
        pcb.trace("+5V", [(9, 4), ((7, 10.25) if inline else (8.35, 10.25)) + (0, 0.5)])
        pcb.trace("+5V", [(7, 10.25), (8.35, 10.25, 0, 0.5)])
        return pcb.write(tmp_path)
    assert "without passing" not in text(decoupling(board(inline=True)))
    gate = decoupling(board(inline=False))
    assert gate.status == "FAIL" and "+5V reaches U1 pad 1 without passing C1's pad" in text(gate)
    # a TVS stands before the capacitor, seen from a connector (PCB-PROTECTION): it is no load
    assert "without passing" not in text(decoupling(board(inline=False, source="D5", value="SMBJ5.0A")))


def test_a_bigger_capacitor_behind_the_nearest_one_may_stand_further(tmp_path: Path) -> None:
    """Owner, 2026-12-18: with 1 mm for the iron the 10 uF behind the 100 nF stands past 2 mm. Fed through the
    nearer capacitor it may stand up to 4 mm off; alone at that distance it fails."""
    def board(chained: bool) -> Path:
        pcb = Pcb()
        pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"})
        pcb.comp("C2", "Chip", (6.0, 13.5), {1: "GND", 2: "+5V"})      # +5V pad at (7, 13.5), past 2 mm off pin 1
        pcb.comp("R5", "Chip", (8, 16), {1: "X", 2: "+5V"})
        pcb.via("GND", (4.3, 13.5))
        pcb.trace("+5V", [(9, 16), (7, 16, 0, 0.5), (7, 13.5, 0, 0.5)])
        if chained:
            pcb.comp("C1", "Chip", (6.0, 10.25), {1: "GND", 2: "+5V"})
            pcb.via("GND", (4.3, 10.25))
            pcb.trace("+5V", [(7, 13.5), (7, 10.25, 0, 0.5)])
            pcb.trace("+5V", [(7, 10.25), (8.35, 10.25, 0, 0.5)])
        else:
            pcb.trace("+5V", [(7, 13.5), (8.35, 13.5, 0, 0.5), (8.35, 10.25, 0, 0.5)])
        return pcb.write(tmp_path)
    assert "from the nearest pin" not in text(decoupling(board(chained=True)))
    assert "+5V pad 2.68 mm from the nearest pin" in text(decoupling(board(chained=False)))


def test_a_capacitor_on_a_wide_high_current_trace_is_on_it(tmp_path: Path) -> None:
    """Owner, 2026-12-18: 3 A cannot pass a 0603 pad in series; its pad lying on the wide trace counts as on it. At
    0.5 A the same pad off a 1.4 mm trace that runs past it is a branch."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "+5V", 9: "GND"})
    pcb.comp("C1", "Chip", (6.0, 10.75), {1: "GND", 2: "+5V"})
    pcb.comp("R5", "Chip", (2, 10.25), {1: "X", 2: "+5V"})
    pcb.via("GND", (4.3, 11.9))
    pcb.trace("+5V", [(3, 10.25), (8.35, 10.25, 0, 1.4)])
    path = pcb.write(tmp_path)
    for amps, passes in ((3.0, True), (0.5, False)):
        rules = tmp_path / f"rules{amps}.json"
        rules.write_text(f'{{"nets": {{"+5V": {amps}}}}}')
        gate = next(g for g in run_gates(path, rules=rules) if g.id == "PCB-DECOUPLING")
        assert ("without passing" not in text(gate)) == passes, amps
