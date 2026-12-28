"""Return path judged on poured copper, never on a pour's outline (return_path.py)."""
from __future__ import annotations

from pathlib import Path

import pytest

from makepcb.board_gates import run_board_gates
from easyeda_conv.board_reader import read_board
from easyeda_conv.geom import point_in_polygon
from makepcb.pour_fill import refill
from makepcb.return_path import analyze
from makepcb.synthetic import Pcb

CLEARANCE = 'Clearance="0.3"'
REACH = 0.05  # one sampling step


def pair(*, change: bool = False) -> Pcb:
    """USB_P on Top from x 3 to 17 at y 10 (or Top to x 10, a via, Bottom on), 4 layers."""
    pcb = Pcb()
    pcb.layer_names = ["Top", "L2", "L3", "Bottom"]
    pcb.diff_pairs = [("USB_P", "USB_N")]
    pcb.trace("USB_P", [(3, 10), (10, 10, 0, .2, "via"), (17, 10, 3, .2)] if change
              else [(3, 10), (17, 10, 0, .2)])
    return pcb


def run(pcb: Pcb, folder: Path, *, fill: bool = True):
    board = read_board(pcb.write(folder))
    traces, islands = analyze(refill(board) if fill else board)
    return board, {t.net: t for t in traces}["USB_P"], islands


def test_a_trace_over_solid_filled_plane_is_fully_covered(tmp_path):
    pcb = pair()
    pcb.pour(1, attrs=CLEARANCE)
    _, trace, _ = run(pcb, tmp_path)
    assert trace.status == "PASS" and trace.covered == pytest.approx(1.0) and not trace.findings


def test_a_slot_in_the_saved_fill_is_found_where_it_is(tmp_path):
    pcb = pair()
    pcb.pour(1, fill=([(1, 8, 9.5, 12, 0), (10.5, 8, 19, 12, 1)], []))  # hatch ends grow by .05
    _, trace, _ = run(pcb, tmp_path, fill=False)
    gap, = trace.findings
    assert trace.status == "FAIL" and gap.where == "Top"
    assert gap.at == pytest.approx((9.55, 10), abs=REACH) and gap.measured == pytest.approx(.9, abs=REACH)
    assert "to (10.4" in gap.message
    assert trace.covered == pytest.approx(13.1 / 14, abs=.01)


def test_an_outline_over_the_trace_is_no_evidence_when_the_fill_is_cut_under_it(tmp_path):
    pcb = pair()
    pcb.trace("SIG", [(10, .2), (10, 19.8, 1, .5)])  # another net on L2 under the pair
    pcb.pour(1, attrs=CLEARANCE)
    board, trace, _ = run(pcb, tmp_path)
    outline = board.pours[0].outline
    assert all(point_in_polygon((x / 10, 10), outline) for x in range(30, 171))  # the outline says covered
    gap, = trace.findings
    assert trace.status == "FAIL" and trace.covered < 1.0
    # the SIG copper is 9.75..10.25, the pour keeps 0.3 + DipTrace's margin off it
    assert gap.at[0] == pytest.approx(9.45, abs=REACH) and gap.measured == pytest.approx(1.1, abs=2 * REACH)


def test_a_zone_without_its_fill_is_not_run(tmp_path):
    pcb = pair()
    pcb.pour(1)  # poured, but the file holds no fill and nothing refills it
    _, trace, _ = run(pcb, tmp_path, fill=False)
    assert trace.status == "NOT_RUN" and trace.covered is None and "zone not filled" in trace.note
    assert not trace.findings  # and no gap is made up from the missing fill


def test_clearance_holes_of_a_via_row_merge_into_a_slot_under_the_trace(tmp_path):
    pcb = pair()
    for x in (8.0, 8.8, 9.6, 10.4):  # beside the trace: their L2 clearance holes reach under its edge
        pcb.via("CLK", (x, 10.65))
    pcb.pour(1, attrs=CLEARANCE)
    _, trace, _ = run(pcb, tmp_path)
    slot, = trace.findings
    assert len(trace.shadow) == 4 and {layer for _, layer in trace.shadow} == {1}
    assert slot.where == "L2" and "4 clearance holes merge" in slot.message
    assert slot.measured == pytest.approx(.8) and slot.at == (8.0, 10.65)
    assert trace.covered == pytest.approx(1.0)  # the centre line alone passes: only the slot shows it


@pytest.mark.parametrize("stitch, ok", [(None, False), ((10, 10.8), True)])
def test_a_layer_change_needs_a_stitching_via_nearby(tmp_path, stitch, ok):
    pcb = pair(change=True)
    if stitch:
        pcb.via("GND", stitch)
    pcb.pour(1, attrs=CLEARANCE)
    pcb.pour(2, attrs=CLEARANCE)
    _, trace, _ = run(pcb, tmp_path)
    # the via's own 0.6 mm clearance hole on L2/L3 shows past PCB-REFPLANE's 0.5 mm: short, no gap finding
    assert trace.covered > .98
    if ok:
        assert trace.status == "PASS" and not trace.findings
    else:
        finding, = trace.findings
        assert "no legal stitching via between L2 and L3" in finding.message and finding.at == (10, 10)


def test_a_stitching_via_on_an_island_apart_from_the_plane_is_not_legal(tmp_path):
    pcb = pair(change=True)
    pcb.via("GND", (10, 10.8))
    pcb.pour(1, attrs=CLEARANCE)
    pcb.pour(2, box=(.5, .5, 19.5, 10.3), attrs=CLEARANCE)  # the plane under the Bottom trace
    pcb.pour(2, box=(9.5, 10.6, 10.5, 11.4), attrs=CLEARANCE)  # a GND patch the via lands on instead
    _, trace, _ = run(pcb, tmp_path)
    assert trace.status == "FAIL"
    illegal, missing = sorted(trace.findings, key=lambda f: "not a legal" not in f.message)
    assert "via GND (10.00, 10.80)" in illegal.objects and "on L3: not a legal stitch" in illegal.message
    assert "no legal stitching via" in missing.message


def test_an_island_no_copper_of_its_net_touches_is_open(tmp_path):
    pcb = Pcb()
    pcb.trace("SIG", [(10.0, .2), (10.0, 19.8, 1, .5)])  # cuts the Bottom GND pour in two
    pcb.via("GND", (5.0, 10.0))  # in the left half only
    pcb.pour(1, attrs=CLEARANCE)
    traces, islands = analyze(refill(read_board(pcb.write(tmp_path))))
    island, = islands
    assert traces == [] and island.where == "Bottom" and "open island" in island.message
    assert island.at[0] > 10.5  # the right half


def _gate(pcb: Pcb, folder: Path):
    return next(g for g in run_board_gates(read_board(pcb.write(folder))) if g.id == "PCB-RETURNPATH")


def test_the_gate_remarks_slots_and_missing_stitches_but_leaves_plain_gaps_to_refplane(tmp_path):
    slots = pair()
    for x in (8.0, 8.8, 9.6, 10.4):
        slots.via("CLK", (x, 10.65))
    slots.pour(1, attrs=CLEARANCE)
    gate = _gate(slots, tmp_path)
    assert (gate.status, gate.blocks) == ("REMARK", False)
    assert sum("4 clearance holes merge" in f.message for f in gate.findings) == 1   # and the open GND plane
    unstitched = pair(change=True)
    unstitched.pour(1, attrs=CLEARANCE)
    unstitched.pour(2, attrs=CLEARANCE)
    (tmp_path / "b").mkdir()
    assert any("no legal stitching via" in f.message for f in _gate(unstitched, tmp_path / "b").findings)
    gap = pair()
    gap.trace("SIG", [(10, .2), (10, 19.8, 1, .5)])
    gap.pour(1, attrs=CLEARANCE)
    (tmp_path / "c").mkdir()
    gate = _gate(gap, tmp_path / "c")
    assert not any("over a gap" in f.message for f in gate.findings)


def test_the_gate_is_not_run_without_pairs_or_filled_pours(tmp_path):
    pcb = Pcb()
    pcb.trace("SIG", [(10.0, .2), (10.0, 19.8, 1, .5)])
    gate = _gate(pcb, tmp_path)
    assert gate.status == "NOT_RUN" and "no declared differential pair" in gate.note and not gate.blocks
