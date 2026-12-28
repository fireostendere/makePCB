"""Electrical width and neck analysis must not use PCB-ANGLES' display cutoff."""

from __future__ import annotations

import json

import pytest

from makepcb.board_gates import Layout, width
from easyeda_conv.board_reader import read_board
from makepcb.synthetic import Pcb


FEED = {"from": "U1.2", "to": {"U2.1": 2.0}}


def supply(count, *, cooled=True, load=9, neck_width=.2, split_cooler=False):
    pcb = Pcb()
    pcb.comp("U1", "Chip", (2 if cooled else 4, 10), {2: "VBUS"})
    pcb.comp("U2", "Chip", (load + 1, 10), {1: "VBUS"})
    if cooled:
        if split_cooler:
            pcb.trace("VBUS", [(3, 10), (4.9, 10, 0, 1), (5, 10, 0, 1)])
        else:
            pcb.trace("VBUS", [(3, 10), (5, 10, 0, 1)])
    pcb.trace("VBUS", [(5, 10), *((5 + 4 * i / count, 10, 0, neck_width)
                                  for i in range(1, count + 1))])
    return pcb


def check(pcb, tmp_path, amps):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"nets": {"VBUS": amps}}))
    layout = Layout(read_board(pcb.write(tmp_path)))
    return width(layout, path if amps is not None else None)


@pytest.mark.parametrize("amps", [None, 2.0, FEED])
@pytest.mark.parametrize("cooled", [False, True])
def test_slicing_vbus_into_sub_50um_segments_cannot_change_verdict(tmp_path, amps, cooled):
    original = check(supply(1, cooled=cooled), tmp_path, amps)
    sliced = check(supply(100, cooled=cooled), tmp_path, amps)
    assert original.status == sliced.status == "FAIL"
    assert original.numbers == sliced.numbers
    assert "4.0 mm" in sliced.findings[0].message
    if cooled and amps is not None:
        assert "at 1 end(s)" in sliced.findings[0].message


@pytest.mark.parametrize("amps", [2.0, FEED])
def test_slicing_the_single_wide_end_cannot_count_as_two_cooled_ends(tmp_path, amps):
    result = check(supply(1, split_cooler=True), tmp_path, amps)
    assert result.status == "FAIL" and "at 1 end(s)" in result.findings[0].message


def test_do_not_absorb_an_unpowered_tail_beyond_a_load_pad(tmp_path):
    for count in (2, 100):
        result = check(supply(count, load=7), tmp_path, FEED)
        assert result.status == "PASS"
        assert result.numbers["narrowest_on_the_path_mm"] == {"VBUS": {"U2.1": .2}}


def test_zero_width_does_not_crash_a_neck_calculation(tmp_path):
    result = check(supply(1, neck_width=0), tmp_path, 2)
    assert result.status == "FAIL"
