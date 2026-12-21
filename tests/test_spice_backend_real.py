"""S0 against the real local bspice and its ngspice comparison. This is the only test that proves the backend works.

Optional lane: skipped when bspice is absent. Required lane (MAKEPCB_SPICE_REQUIRED=1): absent bspice, a check that
did not run or a missing result all fail.
"""
from __future__ import annotations

import json
import math
import os
import shutil
from pathlib import Path

import pytest

from makepcb.spice import backend, evaluate

FIXTURES = Path(__file__).parent / "fixtures" / "spice"


def test_real_bspice_measures_the_divider_and_the_rc_and_fails_the_seeded_fault(tmp_path):
    if backend.find() is None:
        if os.environ.get("MAKEPCB_SPICE_REQUIRED") == "1":
            pytest.fail("required lane: no bspice (set MAKEPCB_BSPICE or put it on PATH)")
        pytest.skip("optional lane: no local bspice; S0 is not proven by this run")
    code = evaluate.main([str(FIXTURES), str(tmp_path)])
    report = json.loads((tmp_path / "results.json").read_text())
    assert report["inputs_unchanged"] and report["bspice"]["version"]
    assert {s["scenario"]: s["verdict"] for s in report["scenarios"]} == {
        "divider.nominal": "PASS", "divider.r2_2k": "FAIL", "rc.step10u": "PASS", "rc.step5u": "PASS"}, report
    assert report["check_counts"] == {"FAIL": 1, "ERROR": 0, "NOT_RUN": 0, "PASS": 8} and code == 0
    mid = next(r for r in report["rows"] if r["scenario"] == "divider.r2_2k" and r["check"].startswith("band"))
    assert mid["measured"] == pytest.approx(10 / 3, abs=1e-3)


def test_real_bspice_without_its_ngspice_leaves_the_comparison_not_run(tmp_path, monkeypatch):
    exe = backend.find()
    if exe is None:
        pytest.skip("optional lane: no local bspice")
    bare = tmp_path / "bare" / "bspice"  # the program alone, away from its vendor/ngspice folder
    bare.parent.mkdir()
    shutil.copy(exe, bare)
    monkeypatch.delenv("BSPICE_NGSPICE", raising=False)
    s = next(s for s in evaluate.load_scenarios(FIXTURES / "scenarios.json") if s["id"] == "divider.nominal")
    rows = evaluate.run_scenario(s, FIXTURES, tmp_path / "work", str(bare))
    assert [(r["verdict"], r["reason"]) for r in rows] == [("PASS", ""), ("NOT_RUN", "missing_ngspice")]
    assert evaluate.aggregate(s, rows)["verdict"] == "NOT_RUN"  # an analytical pass alone is not a passing job


# --- S1: a schematic compiled to a scratch circuit, measured by the real bspice ---

import copy  # noqa: E402

import spice_design as d  # noqa: E402
from makepcb.spice import graph, runner  # noqa: E402


def design(tmp_path, name, sch=None, models=None, scenario=None):
    exe = backend.find()
    if exe is None:
        if os.environ.get("MAKEPCB_SPICE_REQUIRED") == "1":
            pytest.fail("required lane: no bspice")
        pytest.skip("optional lane: no local bspice")
    source = (sch or d.schematic()).write(tmp_path, f"{name}.dchxml")
    before = evaluate.sha256(source)
    scenario = scenario or d.SCENARIO
    rows = runner.run_design_scenario(graph.read(source), models or d.models(), scenario, tmp_path / name, exe)
    assert evaluate.sha256(source) == before
    return rows, evaluate.aggregate(scenario, rows)["verdict"]


def test_real_design_scenario_passes_and_reads_back_to_the_schematic(tmp_path):
    rows, verdict = design(tmp_path, "nominal")
    assert verdict == "PASS" and len(rows) == 6 and {r["verdict"] for r in rows} == {"PASS"}, rows
    measured = {r["check"]: r["measured"] for r in rows if "measured" in r}
    assert measured["band:V(VSYS)@dc"] == pytest.approx(4.3184, abs=5e-3)
    shuffled, verdict = design(tmp_path, "shuffled", d.schematic(order=list(reversed(range(len(d.PARTS))))))
    assert verdict == "PASS" and {r["check"]: r["measured"] for r in shuffled if "measured" in r} == measured


def test_real_design_faults_fail_the_unchanged_expectation(tmp_path):
    flipped_parts = list(d.PARTS)
    flipped_parts[1] = ("D1", 0, "DIODE", ("VSYS", "VIN"))  # the diode drawn the other way round, mapped faithfully
    flipped_models = d.models()
    rows = flipped_models["instances"]["/Main/D1"]["terminals"]
    rows[0]["net"], rows[1]["net"] = "VSYS", "VIN"
    got, verdict = design(tmp_path, "reversed", d.schematic(flipped_parts), flipped_models)
    assert verdict == "FAIL" and got[0]["verdict"] == "FAIL" and got[0]["measured"] < 0.1, got

    no_terminator = copy.deepcopy(d.SCENARIO)
    no_terminator["loads"] = []
    got, verdict = design(tmp_path, "open", scenario=no_terminator)
    assert verdict == "FAIL" and [r["verdict"] for r in got[:3]] == ["PASS", "FAIL", "FAIL"], got

    fitted = d.models()
    fitted["instances"]["/Main/R9"] = d._two("builtin:R", {"r": 10}, ("VSYS", "GND"))
    got, verdict = design(tmp_path, "r9", models=fitted)
    assert verdict == "FAIL" and got[0]["measured"] == pytest.approx(3.808, abs=0.01), got

    broken = d.models()
    broken["instances"]["/Main/D1"] = {"fitted": False}  # the diode missing: nothing feeds VSYS
    got, verdict = design(tmp_path, "broken", models=broken)
    print("diode absent:", verdict, sorted({r["reason"] for r in got}))
    assert verdict != "PASS" and not any(r["verdict"] == "PASS" and r["check"].startswith("band") for r in got), got


def test_real_s5_ac_and_dc_sweep_with_their_seeded_faults(tmp_path):
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    code = evaluate.main([str(FIXTURES), str(tmp_path), "scenarios_s5.json"])
    report = json.loads((tmp_path / "results.json").read_text())
    assert {s["scenario"]: s["verdict"] for s in report["scenarios"]} == {
        "lowpass.ac": "PASS", "lowpass.c_2u": "FAIL", "divider.sweep": "PASS", "divider.sweep_r2_2k": "FAIL"}, report
    assert code == 0 and report["check_counts"]["ERROR"] == 0 and report["check_counts"]["NOT_RUN"] == 0
    rows = {(r["scenario"], r["check"]): r for r in report["rows"]}
    assert rows[("lowpass.c_2u", "compare.ngspice:V(OUT)")]["verdict"] == "PASS"  # the engines agree on the wrong part
    assert rows[("lowpass.ac", "band:V(OUT)@159.15494309189535:ac_db")]["measured"] == pytest.approx(-3.0103, abs=1e-3)
    assert rows[("divider.sweep_r2_2k", "band:V(MID)@5.0")]["measured"] == pytest.approx(10 / 3, abs=1e-6)


def test_real_transient_design_scenario_and_its_fault(tmp_path):
    rows, verdict = design(tmp_path, "rc", d.schematic(d.PARTS_RC), d.models_rc(), d.SCENARIO_RC)
    assert verdict == "PASS" and len(rows) == 3, rows
    assert rows[1]["measured"] == pytest.approx(1 - math.exp(-1 / 1.001), abs=5e-4) and rows[0]["measured"] == pytest.approx(0, abs=1e-6)
    slow = d.models_rc()
    slow["instances"]["/Main/C1"]["params"]["c"] = 2e-6
    rows, verdict = design(tmp_path, "rc2", d.schematic(d.PARTS_RC), slow, d.SCENARIO_RC)
    assert verdict == "FAIL" and rows[1]["measured"] == pytest.approx(1 - math.exp(-0.5 / 1.001), abs=5e-4)


def test_real_external_subckt_model_is_measured_and_has_no_second_engine(tmp_path):
    import test_spice_compiler as c
    from makepcb.spice import compiler
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    folder = c.external(tmp_path, c.PAIR)
    models = compiler.load_models((folder / "models.json").read_text(), folder)
    g = graph.read(folder / "design.dchxml")
    rows = runner.run_design_scenario(g, models, c.SCENARIO_X, tmp_path / "w1", backend.find())
    assert [(r["verdict"], r["reason"]) for r in rows] == [("PASS", "")] and rows[0]["measured"] == pytest.approx(2.5, abs=1e-6)
    both = c.SCENARIO_X | {"comparators": ["analytical", "ngspice"]}
    rows = runner.run_design_scenario(g, models, both, tmp_path / "w2", backend.find())
    assert [(r["verdict"], r["reason"]) for r in rows] == [("PASS", ""), ("NOT_RUN", "vendor_model_single_engine")]
    assert evaluate.aggregate(both, rows)["verdict"] == "NOT_RUN"  # ngspice alone ran it: that is not a comparison
    other = c.external(tmp_path, c.PAIR.replace("1k", "2k"))  # the model file changed: the old claim fails
    rows = runner.run_design_scenario(graph.read(other / "design.dchxml"), compiler.load_models((other / "models.json").read_text(), other),
                                      c.SCENARIO_X, tmp_path / "w3", backend.find())
    assert rows[0]["verdict"] == "FAIL" and rows[0]["measured"] == pytest.approx(2.0, abs=1e-6)
