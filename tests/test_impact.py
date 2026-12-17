"""Read-only scope, including interactions beyond the immediate copper rectangle."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from makepcb.impact import impact, main
from makepcb.synthetic import Pcb


def board(via_x: float, cap_x: float = 5.0) -> Pcb:
    pcb = Pcb()
    pcb.layer_names = ["Top", "L2", "L3", "Bottom"]
    pcb.comp("C1", "Chip", (cap_x, 6), {1: "PWR", 2: "GND"})
    pcb.trace("USB_DP", [(4, 12), (16, 12, 0, 0.2)])
    pcb.trace("USB_DM", [(4, 13), (16, 13, 0, 0.2)])
    pcb.trace("NEAR_BOTTOM", [(9, 8), (11, 8, 3, 0.2)])
    pcb.trace("FAR_BOTTOM", [(2, 17), (17, 17, 3, 0.2)])
    pcb.via("SIG", (via_x, 8.4))
    pcb.pour(1, net="GND")
    return pcb


def test_moving_a_via_checks_residual_clearance_and_remote_reference_plane(tmp_path: Path) -> None:
    a, b = board(8).write(tmp_path, "a.dipxml"), board(10).write(tmp_path, "b.dipxml")
    found = impact(a, b).report
    assert found["mode"] == "targeted-review" and found["acceptance"] is False
    assert found["native_drc"] == "NOT_RUN"
    assert found["changed_nets"] == ["SIG"]
    assert set(found["dirty_box_by_layer_mm"]) == {"Top", "L2", "L3", "Bottom"}
    assert set(found["check_nets"]) == {"SIG", "NEAR_BOTTOM", "GND", "USB_DP", "USB_DM"}
    assert found["pours"][0]["whole_pour"] and found["pours"][0]["net"] == "GND"
    assert found["added"] == {"via": 1, "hole": 1}


def test_moving_a_part_keeps_old_and_new_locations(tmp_path: Path) -> None:
    a = board(8, 5).write(tmp_path, "a.dipxml")
    b = board(8, 7).write(tmp_path, "b.dipxml")
    found = impact(a, b).report
    assert found["mode"] == "targeted-review"
    assert not found["fallback_reasons"] and found["changed_parts"] == ["C1"]
    assert found["dirty_box_by_layer_mm"]["Top"][0] < 5
    assert found["dirty_box_by_layer_mm"]["Top"][2] > 7


def test_changed_rules_or_pour_definition_require_full_review(tmp_path: Path) -> None:
    a = board(8).write(tmp_path, "a.dipxml")
    b = board(8)
    b.pour(2, net="GND", box=(1, 1, 14, 14))
    b_path = b.write(tmp_path, "b.dipxml")
    r0, r1 = tmp_path / "r0", tmp_path / "r1"
    r0.write_text("{}")
    r1.write_text('{"fab":{"trace_mm":0.21}}')
    found = impact(a, b_path, before_rules=r0, after_rules=r1).report
    assert found["mode"] == "full"
    assert {"external rules changed", "pour definitions changed"} <= set(found["fallback_reasons"])


def test_lost_plane_fill_can_affect_far_pad_without_geometry_delta(tmp_path: Path) -> None:
    def with_fill(fills: list[tuple]) -> Pcb:
        p = Pcb()
        p.comp("J1", "Header", (3, 10), {1: "GND"})
        p.comp("J2", "Header", (16, 10), {1: "GND"})
        p.pour(1, fill=(fills, []))
        return p

    a = with_fill([(1, 1, 19, 19, 0)]).write(tmp_path, "a.dipxml")
    b = with_fill([(1, 1, 8, 19, 0), (9, 1, 19, 19, 1)]).write(tmp_path, "b.dipxml")
    found = impact(a, b).report
    assert found["mode"] == "targeted-review"
    assert found["changed_nets"] == [] and found["pours"][0]["saved_fill_changed"]
    assert "GND" in found["check_nets"]


def test_net_class_reassignment_forces_full_review(tmp_path: Path) -> None:
    a = board(8).write(tmp_path, "a.dipxml")
    b = board(9).write(tmp_path, "b.dipxml")
    tree = ET.parse(b)
    next(n for n in tree.findall("Board/Nets/Net") if n.findtext("Name") == "SIG").set("NetClass", "42")
    tree.write(b, encoding="utf-8")
    found = impact(a, b).report
    assert found["mode"] == "full"
    assert "net assignment or routing policy changed" in found["fallback_reasons"]


def test_cli_writes_report_and_clipped_overlay_but_cannot_overwrite_inputs(tmp_path: Path) -> None:
    a = board(8).write(tmp_path, "a.dipxml")
    b = board(10).write(tmp_path, "b.dipxml")
    orig = b.read_bytes()
    report, svg = tmp_path / "impact.json", tmp_path / "review.svg"
    params = [str(a), str(b), "--out", str(report), "--svg", str(svg),
              "--svg-layer", "3", "--svg-box", "7,7,12,9"]
    assert main(params) == 0
    assert json.loads(report.read_text())["changed_nets"] == ["SIG"]
    assert svg.read_text().count("<circle") >= 2
    assert "NEAR_BOTTOM" in svg.read_text() and "FAR_BOTTOM" not in svg.read_text()
    with pytest.raises(SystemExit) as err:
        main([str(a), str(b), "--out", str(b)])
    assert err.value.code == 2 and b.read_bytes() == orig


def test_byte_identical_inputs_are_unchanged(tmp_path: Path) -> None:
    a = board(8).write(tmp_path)
    found = impact(a, a).report
    assert found["mode"] == "unchanged" and found["check_nets"] == {}


def test_full_parity_for_plane_split_from_foreign_copper(tmp_path: Path) -> None:
    def split(at: float) -> Pcb:
        p = Pcb()
        p.comp("J1", "Header", (3, 10), {1: "GND"})
        p.comp("J2", "Header", (16, 10), {1: "GND"})
        p.pour(1, box=(1, 1, 19, 19))
        p.trace("FOREIGN", [(10, 0.5), (10, at, 1, 0.3)])
        return p

    a = split(9).write(tmp_path, "a.dipxml")
    b = split(19.5).write(tmp_path, "b.dipxml")
    out = tmp_path / "impact.json"
    assert main([str(a), str(b), "--parity", "--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["connectivity"]["scope"] == "affected nets"
    assert report["connectivity"]["full_parity"] == "PASS"
    assert report["connectivity"]["changed_partitions"]["GND"] == {
        "before": [["J1 pad 1", "J2 pad 1"]], "after": [["J1 pad 1"], ["J2 pad 1"]]}
