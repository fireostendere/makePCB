"""The geometric pair metric on synthetic pairs: a declared pair, 0.2 mm lines on a 0.5 mm pitch (0.3 mm gap),
from J1 to J2. Crossing, separated or layer-split lines must not pass as coupled."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from makepcb.synthetic import Pcb

from easyeda_conv.board_reader import read_board
from makepcb.pair_metric import PairMetric, pair_metric

W = 0.2
P_ = [(2, 10), (18, 10, 0, W)]                  # straight P, J1 pad 1 to J2 pad 1
ENDS = (("J1", (2, 10.25), math.pi / 2), ("J2", (18, 10.25), math.pi / 2))


def _metric(tmp_path: Path, p: list, n: list, *more: tuple[str, list], parts=ENDS) -> PairMetric:
    pcb = Pcb(size=(40, 40))
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    pcb.pair_gap = 0.3
    for ref, at, angle in parts:
        pcb.comp(ref, "Pair", at, {1: "LANE_P", 2: "LANE_N"}, angle=angle, silk=None)
    for net, points in (("LANE_P", p), ("LANE_N", n), *more):
        pcb.trace(net, points)
    return pair_metric(read_board(pcb.write(tmp_path)), "LANE_P", "LANE_N")


def _line(*points: tuple[float, float], layer: int = 0) -> list:
    return [points[0], *((x, y, layer, W) for x, y in points[1:])]


def test_an_ideal_parallel_pair_is_fully_coupled_both_ways(tmp_path: Path) -> None:
    m = _metric(tmp_path, P_, _line((2, 10.5), (18, 10.5)))
    assert m.coverage == pytest.approx((1.0, 1.0)) and m.uncoupled_mm == pytest.approx((0.0, 0.0))
    assert m.gap_found_mm == pytest.approx((0.3, 0.3, 0.3))
    assert m.terminals == (("J1", "J2"), ("J1", "J2")) and m.terminals_match
    assert (m.crossings, m.unsupported, m.skew_mm, m.coupled) == ([], [], 0.0, True)
    assert (m.metric, m.impedance, m.impedance_ohms) == ("geometric", "NOT_RUN", None)


def test_a_pair_that_crosses_on_its_layer_is_not_coupled(tmp_path: Path) -> None:
    """The audit's case: a donor tool scored 100 % coupling on lines that crossed. The lines swap sides twice,
    crossing on Top, mirror images of equal length; coverage, uncoupled length and skew alone would pass them."""
    p = _line((2, 10), (3, 10), (4, 10.5), (16, 10.5), (17, 10), (18, 10))
    m = _metric(tmp_path, p, _line((2, 10.5), (3, 10.5), (4, 10), (16, 10), (17, 10.5), (18, 10.5)))
    assert [pytest.approx(c) for c in m.crossings] == [(3.5, 10.25), (16.5, 10.25)] and m.skew_mm == 0.0
    assert m.coupled is False
    assert min(m.coverage) > 0.8 and max(m.uncoupled_mm) < m.fanout_mm


def test_a_pair_apart_for_half_its_length_is_half_coupled_and_fails(tmp_path: Path) -> None:
    m = _metric(tmp_path, P_, _line((2, 10.5), (10, 10.5), (10, 12.5), (18, 12.5), (18, 10.5)))
    assert m.coverage[0] == pytest.approx(0.5, abs=0.01)
    assert m.uncoupled_mm[0] == pytest.approx(8.0, abs=0.05) and m.uncoupled_mm[0] > m.fanout_mm
    assert m.coupled is False
    assert m.gap_found_mm[:2] == pytest.approx((0.3, 2.3))     # sampled along the lines, not at their ends


def test_a_detour_on_one_line_shows_as_asymmetric_coverage(tmp_path: Path) -> None:
    """N leaves P for 1 mm of P's run but travels 21 mm: P is mostly beside N, N mostly not beside P."""
    m = _metric(tmp_path, P_, _line((2, 10.5), (9, 10.5), (9, 20.5), (10, 20.5), (10, 10.5), (18, 10.5)))
    assert m.coverage == pytest.approx((15 / 16, 15 / 36), abs=0.01)
    assert m.skew_mm == pytest.approx(-20.0) and m.coupled is False


def test_lines_on_two_layers_are_not_coupled(tmp_path: Path) -> None:
    """N runs right where its coupled line would be, but on Bottom (vias at both ends): in plan view a perfect pair."""
    n = [(2, 10.5), (3, 10.5, 0, W, "via"), (17, 10.5, 1, W, "via"), (18, 10.5, 0, W)]
    m = _metric(tmp_path, P_, n)
    assert m.coverage == pytest.approx((2 / 16, 2 / 16), abs=0.01) and m.coupled is False
    assert m.vias == (0, 2) and any("vias" in u for u in m.unsupported)


R_P, R_N = 2.0, 1.5     # a 90 degree bend about (10, 12): P outside, N inside


def _bend(r: float, x_end: float) -> list:
    """From J1 along y = 12 - r to an arc about (10, 12), then up x = 10 + r to J2."""
    s = math.sqrt(0.5) * r
    return [(2, 12 - r), (10, 12 - r, 0, W), (10 + s, 12 - s, 0, W, "arc"), (10 + r, 12, 0, W), (x_end, 18, 0, W)]


BEND_ENDS = (ENDS[0], ("J2", (11.75, 18), math.pi))


def test_a_pair_through_an_arc_bend_stays_coupled(tmp_path: Path) -> None:
    p, n = _bend(R_P, 12), _bend(R_N, 11.5)
    m = _metric(tmp_path, p, n, parts=BEND_ENDS)
    assert min(m.coverage) > 0.97 and m.coupled is True, m
    assert m.gap_found_mm[0] == pytest.approx(0.3, abs=0.01)


def test_skew_is_the_length_difference_with_arcs_and_vias(tmp_path: Path) -> None:
    """Each line drops to Bottom and back on its vertical leg; the arcs differ by (R_P - R_N) * pi / 2."""
    p = [*_bend(R_P, 12)[:4], (12, 13, 0, W, "via"), (12, 16, 1, W, "via"), (12, 18, 0, W)]
    n = [*_bend(R_N, 11.5)[:4], (11.5, 14, 0, W, "via"), (11.5, 17, 1, W, "via"), (11.5, 18, 0, W)]
    m = _metric(tmp_path, p, n, parts=BEND_ENDS)
    assert m.length_mm == pytest.approx((14 + R_P * math.pi / 2, 14 + R_N * math.pi / 2), abs=1e-3)
    assert m.skew_mm == pytest.approx((R_P - R_N) * math.pi / 2, abs=1e-3)
    assert m.vias == (2, 2) and m.unsupported == [] and m.terminals_match


def test_a_branch_is_reported_not_ignored(tmp_path: Path) -> None:
    """A stub off the middle of P's run (a T, no track point there)."""
    m = _metric(tmp_path, P_, _line((2, 10.5), (18, 10.5)), ("LANE_P", _line((10, 10), (10, 7))))
    assert m.unsupported == ["LANE_P branches at (10.00, 10.00): a branched line is not one pair path"]
    assert m.terminals[0] == ("(10.00, 7.00)", "J1", "J2") and m.coupled is False
