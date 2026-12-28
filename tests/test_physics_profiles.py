"""Solver profiles (physics_profiles.py) against analytic fixtures and their own formulas.

No measured, calibrated held-out fixture exists for any profile: those stay NOT_RUN (``MEASURED``).
The ngspice case runs real ngspice (PATH or the makepcb-ngspice docker image) and is skipped with
the reason when there is none.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from makepcb import physics_profiles as pp
from makepcb import spice_scenario
from easyeda_conv.board_reader import read_board
from makepcb.physics_evidence import state
from makepcb.synthetic import Pcb

RHO, ALPHA = 1.72e-8, 0.00393  # annealed copper at 20 C (IACS) and its temperature coefficient
C_MM_PER_PS = 0.299792458


def coupon(folder: Path, broken: bool = False):
    """TP1 and TP2 joined on Top by a 0.5 mm track, or by two pieces 1 um apart."""
    pcb = Pcb((30.0, 12.0))
    pcb.comp("TP1", "TestPoint", (4.0, 5.0), {1: "PWR"}, silk=None)
    pcb.comp("TP2", "TestPoint", (25.0, 5.0), {1: "PWR"}, silk=None)
    if broken:
        pcb.trace("PWR", [(4.0, 5.0), (14.0, 5.0, 0, 0.5)])
        pcb.trace("PWR", [(14.501, 5.0), (25.0, 5.0, 0, 0.5)])
    else:
        pcb.trace("PWR", [(4.0, 5.0), (25.0, 5.0, 0, 0.5)])
    return read_board(pcb.write(folder))


def dc_params(board) -> dict:
    return dict(board=board, source="TP1.TP", sink="TP2.TP", current_a=1.0, copper_um={0: 35.0, 1: 35.0},
                resistivity_ohm_m=RHO, alpha_per_c=ALPHA, reference_c=20.0, temperature_c=20.0, cell_mm=0.1,
                plating_um=25.0, layer_depth_mm={0: 0.0, 1: 1.6})


@pytest.fixture(scope="module")
def dc(tmp_path_factory):
    claim = pp.run("dc", "PWR", dc_params(coupon(tmp_path_factory.mktemp("dc"))),
                   tolerance={"voltage_drop_v": (0.0, 0.05)})
    assert state(claim) == ("PASS", []), state(claim)
    return claim


@pytest.fixture(scope="module")
def engine():
    found = spice_scenario.find_engine()
    if isinstance(found, str):
        pytest.skip(found)
    return found


def cap(ref, c, esr, esl):
    return {"ref": ref, "c_f": c, "esr_ohm": esr, "esl_h": esl}


def pdn(dc, caps, method="closed_form", band=(1e5, 1e9)):
    return pp.run("pdn_ac", "PWR", {"capacitors": caps, "band_hz": band, "method": method},
                  tolerance={"max_z_ohm": (0.0, 1000.0)}, dc=dc)


# ------------------------------------------------------------------------------ dc and order


def test_dc_is_the_copper_solver_with_its_counts_as_objects(dc):
    assert dc.kind == "simulation" and dc.detail["status"] == "SOLVED" and dc.detail["profile"] == "dc"
    assert dc.required_objects == dc.evaluated_objects == ["objects 1", "objects 2", "objects 3",
                                                           "terminals 1", "terminals 2"]
    hand = RHO * 20.0e-3 / (0.5e-3 * 35e-6)  # pad edge to pad edge, rho L / (w t)
    assert dc.values["resistance_ohm"] == pytest.approx(hand, rel=0.02)
    assert set(dc.inputs) == {"board", "parameters"}


def test_dc_on_terminals_of_another_net_is_refused(tmp_path):
    claim = pp.run("dc", "GND", dc_params(coupon(tmp_path)), tolerance={"voltage_drop_v": (0.0, 1.0)})
    s, why = state(claim)
    assert s == "INCOMPLETE" and "TP1.TP and TP2.TP are on ['PWR'], not GND" in why


def test_a_missing_parameter_is_listed_exactly_and_nothing_is_defaulted(dc):
    claim = pp.run("pdn_ac", "PWR", {"method": "closed_form"}, tolerance={"max_z_ohm": (0, 1)}, dc=dc)
    s, why = state(claim)
    assert s == "INCOMPLETE" and "missing parameters: capacitors, band_hz" in why and claim.values == {}
    thermal = pp.run("thermal", "PWR", {"current_a": 1.0, "layer": None}, dc=dc)
    assert "missing parameters: width_mm, copper_um, layer" in state(thermal)[1]
    with pytest.raises(ValueError, match="has no parameters esr"):
        pp.run("pdn_ac", "PWR", {"esr": 1.0}, dc=dc)


def test_ac_on_an_open_path_net_is_refused(tmp_path, dc):
    opened = pp.run("dc", "PWR", dc_params(coupon(tmp_path, broken=True)), tolerance={"voltage_drop_v": (0, 1)})
    assert state(opened)[0] == "FAIL" and opened.detail["note"].startswith("open path")
    caps = [cap("C1", 100e-9, 0.01, 1e-9)]
    for given in (opened, None):
        s, why = state(pdn(given, caps))
        assert s == "NOT_RUN" and why[0].startswith("grounded DC first")
    assert "open path" in state(pdn(opened, caps))[1][0]
    other = pp.run("pdn_ac", "VCC", {"capacitors": caps, "band_hz": (1e5, 1e9), "method": "closed_form"}, dc=dc)
    assert state(other)[1][0] == "grounded DC first: the dc claim given is not the dc profile on VCC"
    hot = pp.run("thermal", "PWR", {"current_a": 3.0, "width_mm": 1.0, "copper_um": 35.0, "layer": "external"},
                 dc=opened)
    assert state(hot)[0] == "NOT_RUN" and hot.values == {}


# ------------------------------------------------------------------------------------- pdn_ac

C, ESR, ESL = 100e-9, 0.01, 1e-9
F0 = 1.0 / (2.0 * math.pi * math.sqrt(ESL * C))  # series RLC: |Z| is least where X = 0


def check_single_capacitor(claim, dc, tol):
    assert state(claim) == ("PASS", []), state(claim)
    (f, z), = claim.detail["minima"]
    assert claim.detail["maxima"] == []
    assert abs(f / F0 - 1.0) <= tol
    assert abs(z / (ESR + dc.values["resistance_ohm"]) - 1.0) <= tol  # the real part alone at f0


def test_pdn_ac_single_capacitor_matches_the_series_resonance(dc):
    claim = pdn(dc, [cap("C1", C, ESR, ESL)])
    check_single_capacitor(claim, dc, pp.REL_TOL)
    assert claim.required_objects == claim.evaluated_objects == ["C1"]
    assert claim.detail["path_resistance_ohm"] == dc.values["resistance_ohm"]
    assert claim.detail["measured_fixture"] == pp.MEASURED


TWO = [cap("C1", 100e-9, 0.001, 1e-9), cap("C2", 1e-9, 0.001, 0.5e-9)]
# lossless hand formula: the branch reactances cancel where w^2 (L1 + L2) = 1/C1 + 1/C2
F_AR = 1.0 / (2.0 * math.pi * math.sqrt((1e-9 + 0.5e-9) * (100e-9 * 1e-9 / (100e-9 + 1e-9))))


def test_pdn_ac_two_capacitors_anti_resonance_against_hand_calculation(dc):
    claim = pdn(dc, TWO)
    assert state(claim) == ("PASS", [])
    (f, z), = claim.detail["maxima"]
    # 1 mOhm ESR against about 0.8 Ohm of branch reactance moves the peak by (ESR/X)^2, about 1e-6
    assert f == pytest.approx(F_AR, rel=1e-4)  # 130.6 MHz
    assert len(claim.detail["minima"]) == 2 and claim.detail["minima"][0][0] < f < claim.detail["minima"][1][0]
    assert claim.values["max_z_ohm"] == pytest.approx(z)
    assert state(pp.run("pdn_ac", "PWR", {"capacitors": TWO, "band_hz": (1e5, 1e9), "method": "closed_form"},
                        tolerance={"max_z_ohm": (0.0, 1.0)}, dc=dc))[0] == "FAIL"  # the peak is above 1 Ohm


def test_pdn_ac_through_ngspice_matches_the_same_analytic_points(dc, engine):
    claim = pdn(dc, [cap("C1", C, ESR, ESL)], method="ngspice")
    check_single_capacitor(claim, dc, pp.REL_TOL)
    assert claim.detail["engine"] == engine.version
    two, closed = pdn(dc, TWO, method="ngspice"), pdn(dc, TWO)
    assert state(two) == ("PASS", [])
    assert two.detail["maxima"][0][0] == pytest.approx(F_AR, rel=1e-4)  # lossless hand formula, as above
    for key in ("minima", "maxima"):  # the two solvers agree point by point
        for (f, z), (fc, zc) in zip(two.detail[key], closed.detail[key], strict=True):
            assert f == pytest.approx(fc, rel=pp.REL_TOL) and z == pytest.approx(zc, rel=pp.REL_TOL)


def test_a_sweep_too_coarse_to_converge_is_incomplete(dc, monkeypatch):
    monkeypatch.setattr(pp, "PER_DECADE", 1)  # 1 and 2 points a decade miss different turns
    claim = pdn(dc, TWO)
    s, why = state(claim)
    assert s == "INCOMPLETE" and why[0] == "the extrema moved on refinement: not converged"
    assert claim.values == {}


def test_without_ngspice_the_ac_sweep_is_not_run(dc, monkeypatch):
    monkeypatch.setattr(spice_scenario, "find_engine", lambda: "ngspice is not on PATH")
    s, why = state(pdn(dc, TWO, method="ngspice"))
    assert s == "NOT_RUN" and why[0] == "ngspice is not on PATH"


def test_pdn_ac_refuses_invalid_capacitors(dc):
    s, why = state(pdn(dc, [cap("C1", C, 0.0, ESL), cap("C1", C, ESR, ESL)]))
    assert s == "INCOMPLETE" and "capacitor C1: esr_ohm must be a positive number" in why
    assert "every capacitor needs its own ref" in why


# ------------------------------------------------------------------------------------ thermal


def ipc2221_current(rise_c, width_mm, copper_um, k):
    """IPC-2221 as published: I = k dT^0.44 A^0.725, A in square mils."""
    return k * rise_c ** 0.44 * ((width_mm / 0.0254) * (copper_um / 25.4)) ** 0.725


def thermal(dc, current, width=1.0, copper=35.0, layer="external"):
    return pp.run("thermal", "PWR", {"current_a": current, "width_mm": width, "copper_um": copper,
                                     "layer": layer}, tolerance={"temperature_rise_c": (0.0, 30.0)}, dc=dc)


def test_thermal_inverts_the_published_curve_fit(dc):
    for layer, k in (("external", 0.048), ("internal", 0.024)):
        current = ipc2221_current(20.0, 1.0, 35.0, k)  # 3.23 A external, half that internal
        claim = thermal(dc, current, layer=layer)
        assert state(claim) == ("PASS", [])
        assert claim.values["temperature_rise_c"] == pytest.approx(20.0, rel=1e-12)
    assert "IPC-2221" in claim.method and "not a field solve" in claim.method


@pytest.mark.parametrize("change, why", [
    ({"current": 40.0, "width": 10.0, "copper": 105.0}, "current 40 A over 35 A"),
    ({"current": 3.0, "width": 11.0}, "width 11 mm over 400 mil"),
    ({"current": 0.5, "copper": 10.0}, "copper 10 um outside 0.5..3 oz"),
    ({"current": 0.5}, "outside 10..100 C"),  # a cool trace is below the fit's range too
    ({"current": 30.0}, "outside 10..100 C")])
def test_thermal_refuses_outside_its_validity_range(dc, change, why):
    claim = thermal(dc, **change)
    s, reasons = state(claim)
    assert s == "NOT_RUN" and why in reasons[0] and claim.values == {}


# ----------------------------------------------------------------------------------------- si


def si(dc, geometry, h, er, w, copper):
    return pp.run("si", "PWR", {"geometry": geometry, "height_mm": h, "er": er, "width_mm": w, "copper_um": copper},
                  tolerance={"z0_ohm": (0.0, 200.0)}, dc=dc)


def test_microstrip_where_the_log_is_one_gives_87_over_root_er_plus_1_41(dc):
    h, t, er = 0.1, 0.07, 4.3
    w = (5.98 * h / math.e - t) / 0.8  # w/h = 1.87, inside 0.1..2
    claim = si(dc, "microstrip", h, er, w, t * 1000.0)
    assert claim.kind == "geometry" and "not a measured impedance" in claim.method
    assert state(claim) == ("PASS", [])
    assert claim.values["z0_ohm"] == pytest.approx(87.0 / math.sqrt(er + 1.41), rel=1e-12)
    assert claim.values["delay_ps_per_mm"] == pytest.approx(math.sqrt(0.475 * er + 0.67) / C_MM_PER_PS, rel=1e-12)


def test_stripline_matches_its_formula_and_the_exact_tem_delay(dc):
    b, w, t, er = 1.0, 0.2, 0.035, 4.3
    claim = si(dc, "stripline", b, er, w, t * 1000.0)
    assert state(claim) == ("PASS", [])
    expected = 60.0 / math.sqrt(er) * math.log(4.0 * b / (0.67 * math.pi * (0.8 * w + t)))  # 65.9 Ohm
    assert claim.values["z0_ohm"] == pytest.approx(expected, rel=1e-12)
    assert claim.values["delay_ps_per_mm"] == pytest.approx(math.sqrt(er) / C_MM_PER_PS, rel=1e-12)


@pytest.mark.parametrize("args, why", [
    (("microstrip", 0.1, 4.3, 0.25, 35.0), "w/h = 2.5 outside 0.1..2.0"),
    (("microstrip", 0.2, 20.0, 0.2, 35.0), "Er = 20 outside 1..15"),
    (("stripline", 1.0, 4.3, 0.5, 35.0), "w/(b-t) not under 0.35"),
    (("stripline", 0.1, 4.3, 0.01, 35.0), "t/b = 0.35 not under 0.25")])
def test_si_refuses_outside_its_validity_range(dc, args, why):
    claim = si(dc, *args)
    s, reasons = state(claim)
    assert s == "NOT_RUN" and why in reasons[0] and claim.values == {}


# --------------------------------------------------------------------- no solver, no GPU


def test_emi_and_mechanical_are_not_run_and_give_no_number():
    for name in ("emi", "mechanical"):
        params = {k: "declared" for k in pp.PROFILES[name].required}
        claim = pp.run(name, "PWR", params)
        assert state(claim) == ("NOT_RUN", ["no solver implemented"]) and claim.values == {}


def test_a_gpu_request_is_not_run_with_its_reason(dc):
    claim = pp.run("pdn_ac", "PWR", {"capacitors": [cap("C1", C, ESR, ESL)], "band_hz": (1e5, 1e9),
                                     "method": "closed_form"}, dc=dc, device="cuda")
    s, why = state(claim)
    assert s == "NOT_RUN" and "no GPU solver" in why[0] and claim.values == {}
    assert claim.detail["device"] == "cuda"
