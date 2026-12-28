"""DC copper solver against hand calculations on synthetic boards (copper_solver.py)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from makepcb.copper_solver import solve
from makepcb.pour_fill import refill
from makepcb.synthetic import Pcb

RHO = 1.72e-8  # annealed copper at 20 C, ohm m (IACS)
ALPHA = 0.00393  # its temperature coefficient, 1/C
Y, W, T = 5.0123, 0.4567, 35.0  # off the grid on purpose: the copper share of edge cells is exercised
GAP = 20.0  # mm of track between the two 1 mm test pads
KCL_BOUND = 1e-9  # A unbalanced at any node, at 1 A


def coupon(tmp_path: Path, xs=(4.0, 25.0), branches=((0.0, None),)):
    """TP1 and TP2 (1 x 1 mm pads) joined by a track on Top through `xs`; each branch is offset in
    y and may be broken by a gap at a given x."""
    pcb = Pcb((30.0, 12.0))
    pcb.comp("TP1", "TestPoint", (xs[0], Y), {1: "PWR"}, silk=None)
    pcb.comp("TP2", "TestPoint", (xs[-1], Y), {1: "PWR"}, silk=None)
    for dy, gap_at in branches:
        if dy:
            pcb.trace("PWR", [(xs[0], Y), (xs[0], Y + dy, 0, W)])
            pcb.trace("PWR", [(xs[-1], Y), (xs[-1], Y + dy, 0, W)])
        if gap_at is None:
            pcb.trace("PWR", [(xs[0], Y + dy), *((x, Y + dy, 0, W) for x in xs[1:])])
        else:  # the round ends of the two pieces stay 1 um apart
            pcb.trace("PWR", [(xs[0], Y + dy), (gap_at, Y + dy, 0, W)])
            pcb.trace("PWR", [(gap_at + W + 0.001, Y + dy), (xs[-1], Y + dy, 0, W)])
    return read_board(pcb.write(tmp_path))


ARGS = dict(current_a=1.0, copper_um={0: T, 1: T}, resistivity_ohm_m=RHO, alpha_per_c=ALPHA,
            reference_c=20.0, temperature_c=20.0, cell_mm=0.05, plating_um=None, layer_depth_mm=None)


def run(board, cell=0.05, temperature=20.0, **change):
    return solve(board, "TP1.TP", "TP2.TP", **{**ARGS, "cell_mm": cell, "temperature_c": temperature, **change})


ANALYTIC = RHO * GAP * 1e-3 / (W * 1e-3 * T * 1e-6)


def test_straight_coupon_matches_rho_l_over_wt(tmp_path):
    s = run(coupon(tmp_path))
    assert s.status == "SOLVED" and s.evaluated == {**s.required, "cells": s.evaluated["cells"]}
    assert s.evaluated["cells"] > 0 and s.required == {"objects": 3, "vias": 0, "terminals": 2}
    assert s.resistance_ohm == pytest.approx(ANALYTIC, rel=0.005)  # 21.52 mOhm, solved +0.23 %
    assert s.voltage_drop_v == pytest.approx(s.resistance_ohm * 1.0)
    # 62.6 A/mm2 in the strip; the peak sits where the track meets a pad, a corner the cell resolves
    # only so far (65.5 at 0.05 mm, 70.2 at 0.025 mm), so it is read as at least the strip's value
    assert s.peak_current_density_a_mm2 >= 1.0 / (W * T * 1e-3)
    assert s.peak_at[0] == 0 and min(abs(s.peak_at[1][0] - x) for x in (4.5, 24.5)) < 0.1
    assert s.kcl_residual_a < KCL_BOUND


def test_halving_the_cell_moves_toward_the_analytic_value(tmp_path):
    board = coupon(tmp_path)
    errors = [run(board, cell).resistance_ohm / ANALYTIC - 1.0 for cell in (0.2, 0.1, 0.05, 0.025)]
    # first order: the pads' equipotential edges sit up to a cell apart (about +cell/20 mm here)
    assert all(0 < finer < coarser for coarser, finer in zip(errors, errors[1:]))
    assert all(0.4 < finer / coarser < 0.65 for coarser, finer in zip(errors, errors[1:]))
    assert errors[-1] < 0.002


def test_kcl_balances_at_every_node_and_temperature_raises_resistance(tmp_path):
    board = coupon(tmp_path)
    cold, hot = run(board), run(board, temperature=70.0)
    assert cold.kcl_residual_a < KCL_BOUND and hot.kcl_residual_a < KCL_BOUND
    assert hot.resistance_ohm / cold.resistance_ohm == pytest.approx(1.0 + ALPHA * 50.0, rel=1e-9)


def test_cutting_the_track_into_seven_collinear_segments_changes_nothing(tmp_path):
    whole = run(coupon(tmp_path)).resistance_ohm
    cut = run(coupon(tmp_path, xs=(4.0, 6.3, 8.71, 11.05, 14.2, 17.77, 21.3, 25.0)))
    assert cut.required["objects"] == 9
    assert cut.resistance_ohm == pytest.approx(whole, rel=1e-9)


def test_a_one_micron_break_is_an_open_path_and_never_conducts_in_parallel(tmp_path):
    broken = run(coupon(tmp_path, branches=((0.0, 14.0),)))
    assert broken.status == "FAIL" and broken.note.startswith("open path")
    assert broken.resistance_ohm is None and broken.voltage_drop_v is None
    single = run(coupon(tmp_path)).resistance_ohm
    # a second track 1 mm away broken by the same 1 um gap: the cells straddling it must not join
    both = run(coupon(tmp_path, branches=((0.0, None), (1.0, 14.0))))
    assert both.status == "SOLVED"
    assert both.resistance_ohm == pytest.approx(single, rel=1e-9)  # a joined branch would halve it


def test_two_layers_through_a_via_against_a_hand_calculation(tmp_path):
    """TP1 (Top pad) -> 5 mm 0.25 mm wide on 35 um Top -> via 0.6/0.3 mm, 10 um plating, 1.6 mm
    deep -> 5 mm on 70 um Bottom -> TP2, a through-hole pad 1.6 mm round."""
    pcb = Pcb((20.0, 10.0))
    pcb.comp("TP1", "TestPoint", (4.0, Y), {1: "PWR"}, silk=None)
    pcb.comp("TP2", "Dot", (14.0, Y), {1: "PWR"}, silk=None)
    pcb.trace("PWR", [(4.0, Y), (9.0, Y, 0, 0.25, "via"), (14.0, Y, 1, 0.25)])
    board = read_board(pcb.write(tmp_path))
    via = dict(copper_um={0: 35.0, 1: 70.0}, plating_um=10.0, layer_depth_mm={0: 0.0, 1: 1.6})
    s = solve(board, "TP1.TP", "TP2.1", **{**ARGS, "cell_mm": 0.025, **via})
    top = RHO * (5.0 - 0.5 - 0.15) * 1e-3 / (0.25e-3 * 35e-6)  # pad edge to hole edge
    bottom = RHO * (5.0 - 0.15 - 0.8) * 1e-3 / (0.25e-3 * 70e-6)
    barrel = RHO * 1.6e-3 / (math.pi * (0.15 ** 2 - 0.14 ** 2) * 1e-6)
    assert s.status == "SOLVED" and s.required == {"objects": 7, "vias": 1, "terminals": 2}
    assert s.evaluated["vias"] == 1
    assert s.resistance_ohm == pytest.approx(top + bottom + barrel, rel=0.01)  # 15.55 mOhm, solved +0.12 %
    assert s.resistance_ohm > (top + bottom) * 1.03  # without the barrel it would miss
    # 1 A in 0.25 mm x 35 um is 114 A/mm2, more than the barrel's 110; crowding at the hole adds to it
    assert s.peak_at[0] == 0 and s.peak_current_density_a_mm2 >= 1.0 / (0.25 * 0.035) * 0.999
    assert s.kcl_residual_a < KCL_BOUND
    for gap in ({"plating_um": None}, {"plating_um": 150.0}, {"layer_depth_mm": {0: 0.0}}):
        refused = solve(board, "TP1.TP", "TP2.1", **{**ARGS, "cell_mm": 0.025, **via, **gap})
        assert refused.status == "INCOMPLETE" and refused.resistance_ohm is None


def test_a_poured_strip_conducts_as_wide_as_its_computed_hatch(tmp_path):
    """A 1 mm high pour of the net from pad to pad, no track: its copper is the hatch lines pour_fill
    lays, 0.1 mm wide every 0.0966 mm, which only share each cell between them."""
    pcb = Pcb((30.0, 12.0))
    pcb.comp("TP1", "TestPoint", (4.0, Y), {1: "PWR"}, silk=None)
    pcb.comp("TP2", "TestPoint", (25.0, Y), {1: "PWR"}, silk=None)
    pcb.pour(0, net="PWR", spoke="Direct", box=(3.5, Y - 0.5, 25.5, Y + 0.5))
    board = read_board(pcb.write(tmp_path))
    assert run(board).status == "INCOMPLETE"  # the file holds no fill: never assumed
    board = refill(board)
    fill = board.pours[0].fill
    ys = [fill.top - k * fill.pitch for k in fill.rows]
    width = max(ys) - min(ys) + 2 * fill.half_line  # 0.8728 mm
    s = run(board)
    assert s.status == "SOLVED" and s.required["objects"] == 11 and s.evaluated["objects"] == 11
    assert s.resistance_ohm == pytest.approx(RHO * GAP * 1e-3 / (width * 1e-3 * T * 1e-6), rel=0.01)
    assert s.kcl_residual_a < KCL_BOUND


@pytest.mark.parametrize("change", [{"current_a": None}, {"current_a": 0.0}, {"copper_um": {}},
                                    {"copper_um": {1: T}}, {"resistivity_ohm_m": None},
                                    {"alpha_per_c": None}, {"temperature_c": None}])
def test_missing_current_thickness_or_material_is_refused(tmp_path, change):
    s = run(coupon(tmp_path), **change)
    assert s.status == "INCOMPLETE" and s.resistance_ohm is None and "missing" in s.note


def test_unknown_terminal_is_refused(tmp_path):
    board = coupon(tmp_path)
    s = solve(board, "TP1.TP", "TP9.TP", **ARGS)
    assert s.status == "INCOMPLETE" and s.resistance_ohm is None
