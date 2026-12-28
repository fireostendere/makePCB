"""PCB-REFPLANE measures contiguous unsupported lane, not individual XML segments."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from makepcb import main
from makepcb.board_gates import Layout, refplane
from easyeda_conv.board_reader import read_board
from makepcb.synthetic import Pcb


def lanes(xs: list[float], *, separate: bool = False, split: float = 0.5,
          plane: str = "GND", side: int = 0) -> Pcb:
    pcb = Pcb()
    pcb.layer_names = ["Top", "L2", "L3", "Bottom"]
    pcb.diff_pairs = [("USB_P", "USB_N")]
    for net, y in (("USB_P", 10), ("USB_N", 10.5)):
        if separate:
            for i, (a, b) in enumerate(zip(xs, xs[1:])):
                if i % 2:
                    a, b = b, a
                pcb.trace(net, [(a, y), (b, y, side, .2)])
        else:
            pcb.trace(net, [(xs[0], y), *((x, y, side, .2) for x in xs[1:])])
    # The line width adds .05 to each end of a hatch.
    offset = (split + .1) / 2
    pcb.pour(1 if side == 0 else 2, net=plane,
             fill=([(1, 8, 10 - offset, 12, 0), (10 + offset, 8, 19, 12, 1)], []))
    return pcb


def check(pcb: Pcb, folder: Path):
    return refplane(Layout(read_board(pcb.write(folder))))


def test_the_same_gap_is_detected_after_slicing_reversal_and_xml_trace_breaks(tmp_path):
    xs = [3, 9.75, 9.875, 10, 10.125, 10.25, 17]
    original = check(lanes([3, 17]), tmp_path)
    assert original.status == "FAIL"
    assert original.numbers["over_gaps_mm"] == 1.0
    for xs_ in (xs, xs[::-1], [3, 9.829, 9.971, 10.003, 10.009, 10.141, 17]):
        for separate in (False, True):
            divided = check(lanes(xs_, separate=separate), tmp_path)
            assert divided.status == "FAIL"
            assert divided.numbers == original.numbers
            assert [f.objects[0] for f in divided.findings] == ["USB_N", "USB_P"]
            assert [f.measured for f in divided.findings] == pytest.approx([.5, .5])


@pytest.mark.parametrize("width, expected", [(.15, "PASS"), (.20, "PASS"), (.203, "FAIL")])
def test_sub_step_change_at_the_lane_width(tmp_path, width, expected):
    for xs in ([3, 17], [17, 10.06, 10, 9.98, 3]):
        result = check(lanes(xs, split=width), tmp_path)
        assert result.status == expected
        assert result.numbers["over_gaps_mm" if expected == "FAIL" else
                              "centre_over_holes_mm"] == round(width * 2, 2)


def test_bent_lane_uses_path_length_not_the_straight_chord(tmp_path):
    pcb = Pcb()
    pcb.diff_pairs = [("P", "N")]
    pcb.trace("P", [(9.86, 10), (10, 10, 0, .2), (10, 10.14, 0, .2)])
    pcb.pour(1, fill=([(1, 8, 9, 12, 0)], []))
    result = check(pcb, tmp_path)
    assert result.status == "FAIL"
    assert [f.measured for f in result.findings] == pytest.approx([.28])


def test_real_drilled_hole_but_not_a_mark_breaks_a_gap(tmp_path):
    pcb = lanes([3, 17])
    pcb.nets["USB_P"] = []
    pcb.trace("USB_P", [(3, 10), (10, 10, 0, .2, "via"), (17, 10, 0, .2)])
    assert {f.objects[0] for f in check(pcb, tmp_path).findings} == {"USB_P", "USB_N"}
    pcb.via("USB_P", (10, 10))
    assert [f.objects[0] for f in check(pcb, tmp_path).findings] == ["USB_N"]


def test_distinct_lanes_layers_and_disconnected_runs_do_not_add_up(tmp_path):
    pcb = Pcb()
    pcb.layer_names = ["Top", "L2", "L3", "Bottom"]
    pcb.diff_pairs = [("P", "N")]
    pcb.trace("P", [(9.85, 10), (10, 10, 0, .2)])
    pcb.trace("P", [(10, 10), (10.15, 10, 3, .2)])
    pcb.trace("N", [(10, 10), (10.15, 10, 0, .2)])
    pcb.trace("N", [(11, 10), (11.15, 10, 0, .2)])
    for layer in (1, 2):
        pcb.pour(layer, fill=([(1, 8, 9, 12, 0)], []))
    result = check(pcb, tmp_path)
    assert result.status == "PASS"
    assert result.numbers["centre_over_holes_mm"] == .6


def test_only_named_planes_can_supply_reference_copper_from_cli(tmp_path, capsys):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"reference_planes": {"L2": ["GND"], "L3": ["VBUS"]}}))
    for side, expected in ((0, "FAIL"), (3, "PASS")):
        pcb = lanes([3, 17], split=0, plane="VBUS", side=side)
        assert check(pcb, tmp_path).status == "PASS"   # default is unchanged
        main([str(pcb.write(tmp_path)), "--rules", str(rules), "--offline", "--json"])
        report = json.loads(capsys.readouterr().out)
        gate = next(g for g in report["gates"] if g["id"] == "PCB-REFPLANE")
        assert gate["status"] == expected
        assert gate["limits"]["reference_planes"] == {"L2": ["GND"], "L3": ["VBUS"]}


@pytest.mark.parametrize("policy", [None, {}, {"L3": ["GND"]}, {"L2": "GND"}, {"L2": []},
                                     {"L2": ["GND", None]}, {"L2": ["GND"], "L5": ["VBUS"]}])
def test_incomplete_plane_rules_cannot_fall_back_to_all_nets(tmp_path, policy):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"reference_planes": policy}))
    board = read_board(lanes([3, 17], split=0).write(tmp_path))
    result = refplane(Layout(board), rules)
    assert result.status == "FAIL" and "reference_planes" in result.findings[0].message


@pytest.mark.parametrize("content", [None, "not json", "[]"])
def test_unreadable_policy_is_not_silently_downgraded(tmp_path, content):
    rules = tmp_path / "rules.json"
    if content is not None:
        rules.write_text(content)
    board = read_board(lanes([3, 17], split=0).write(tmp_path))
    result = refplane(Layout(board), rules)
    assert result.status == "FAIL" and "rules file cannot be used" in result.findings[0].message


def test_a_real_clear_span_separates_short_holes_on_the_same_lane(tmp_path):
    pcb = lanes([3, 17], split=.4)
    pcb.pour(1, fill=([(9.99, 8, 10.01, 12, 0)], []))
    result = check(pcb, tmp_path)
    assert result.status == "PASS" and result.numbers["centre_over_holes_mm"] == .56


def test_no_width_change_can_reset_the_gap(tmp_path):
    pcb = Pcb()
    pcb.diff_pairs = [("P", "N")]
    pcb.trace("P", [(9.85, 10), (10, 10, 0, .2), (10.15, 10, 0, .35)])
    pcb.pour(1, fill=([(1, 8, 9, 12, 0)], []))
    result = check(pcb, tmp_path)
    assert result.status == "FAIL"
    assert [(f.measured, f.limit) for f in result.findings] == [(.3, .2)]


def test_separate_traces_across_a_corner_join_independent_of_input_order(tmp_path):
    pcb = Pcb()
    pcb.diff_pairs = [("P", "N")]
    pcb.trace("P", [(10, 10.14), (10, 10, 0, .2)])
    pcb.trace("N", [(2, 10), (3, 10, 0, .2)])
    pcb.trace("P", [(9.86, 10), (10, 10, 0, .2)])
    pcb.pour(1, fill=([(1, 8, 9, 12, 0)], []))
    result = check(pcb, tmp_path)
    assert result.status == "FAIL"
    assert [(f.objects[0], f.measured) for f in result.findings] == [("P", .28)]
