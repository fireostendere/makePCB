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


def _switch(tmp_path, name="sw"):
    """A high-side P-channel switch on sheet Main with two drain pads, and an unmodelled part on another sheet."""
    from makepcb.synthetic import Sch
    import spice_design as d
    sch = Sch()
    sch.sheets = ["Main", "Aux"]
    sch.part("J1", "TwoPin", (0, 0), ["VIN", "GND"], value="CONN2")
    sch.part("Q1", "FourPin", (20, 0), ["VOUT", "VOUT", "GATE", "VIN"], value="PFET")
    sch.part("R1", "TwoPin", (40, 0), ["GATE", "GND"], value="1k")
    sch.part("R2", "TwoPin", (60, 0), ["VOUT", "GND"], value="100")
    sch.part("R9", "TwoPin", (80, 0), ["VOUT", "GND"], value="far away", sheet=1)
    folder = tmp_path / name
    folder.mkdir()
    g = graph.read(sch.write(folder))
    pins = g.instances["/Main/Q1"].pins
    models = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "instances": {
        "/Main/J1": d._two("builtin:port", {}, ("VIN", "GND")), "/Main/R1": d._two("builtin:R", {"r": 1000.0}, ("GATE", "GND")),
        "/Main/R2": d._two("builtin:R", {"r": 100.0}, ("VOUT", "GND")),
        "/Main/Q1": {"model": "builtin:PMOS", "params": {"vto": -1.0, "kp": 10.0, "lambda": 0.0}, "terminals": [
            {"ordinal": i + 1, "terminal": t, "cad_pin_number": p.number, "pad": p.pad, "net": p.net}
            for i, (p, t) in enumerate(zip(pins, (1, 1, 2, 3)))]}}}
    return g, models


# 5 V behind 1 ohm, the channel about 25 mohm (1 / (kp * (Vsg - 1))), 100 ohm load: 4.9493 V
SWITCH = {"id": "switch.on", "analysis": {"kind": "op"}, "ground": "/Main/J1.2", "sheets": ["Main"],
          "sources": [{"id": "S", "volts_dc": 5.0, "series_ohm": 1.0, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
          "loads": [], "required": [{"probe": "V(VOUT)", "unit": "V", "measure": "dc", "min": 4.945, "max": 4.953}],
          "comparators": ["analytical", "ngspice"]}


def test_real_block_of_one_sheet_with_a_transistor_corners_and_a_sweep(tmp_path):
    from makepcb.spice import compiler
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    g, models = _switch(tmp_path)

    def rows(scenario, n):
        return [(r["verdict"], r["reason"]) for r in runner.run_design_scenario(g, models, scenario, tmp_path / n, backend.find())]

    assert rows(SWITCH, "on") == [("PASS", ""), ("PASS", "")]
    made = compiler.compile_scenario(g, models, SWITCH)
    assert made.node_map["outside"] == ["/Aux/R9"]  # the boundary of the block is on record
    drain = next(t for t in made.node_map["terminals"] if t["owner"] == "/Main/Q1" and t["ordinal"] == 1)
    assert len(drain["also"]) == 1
    whole = {k: v for k, v in SWITCH.items() if k != "sheets"}
    assert rows(whole, "whole")[0] == ("NOT_RUN", "missing_model:/Aux/R9")  # without the boundary nothing is assumed
    assert rows(SWITCH | {"overrides": {"/Main/R2": {"r": 50.0}}}, "corner")[0][0] == "FAIL"  # a stated corner is judged
    assert rows(SWITCH | {"overrides": {"/Main/R7": {"r": 1.0}}}, "bad")[0] == ("ERROR", "override_of_unknown_part:/Main/R7")
    split = {"schema": models["schema"], "reviewed_by": "test", "instances": dict(models["instances"])}
    split["instances"]["/Main/Q1"] = models["instances"]["/Main/Q1"] | {"terminals": [
        t | {"terminal": n} for t, n in zip(models["instances"]["/Main/Q1"]["terminals"], (1, 2, 2, 3))]}
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(g, split, SWITCH)
    assert e.value.reason == "terminal_split:/Main/Q1.2"  # pads of two nets cannot be one terminal
    sweep = SWITCH | {"id": "switch.sweep", "analysis": {"kind": "dc", "source": "S", "start": 0, "stop": 5, "step": 2.5},
                      "comparators": ["analytical"], "required": [
        {"probe": "V(VOUT)", "unit": "V", "measure": "sweep_at", "at_v": 0.0, "min": -0.001, "max": 0.001},
        {"probe": "V(VOUT)", "unit": "V", "measure": "sweep_at", "at_v": 5.0, "min": 4.945, "max": 4.953}]}
    assert rows(sweep, "sweep") == [("PASS", ""), ("PASS", "")]
    assert rows(sweep | {"analysis": sweep["analysis"] | {"source": "nobody"}}, "nosrc")[0] == ("ERROR", "analysis_source_unknown:nobody")


def test_real_ac_on_a_compiled_design(tmp_path):
    import math
    import spice_design as d
    from makepcb.spice import compiler
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    g = graph.read(d.schematic(d.PARTS_RC).write(tmp_path))
    corner = 1 / (2 * math.pi * 1001.0 * 1e-6)  # the source's 1 ohm is in the loop
    scenario = {"id": "rc.ac", "analysis": {"kind": "ac", "source": "S", "fstart": corner / 100, "fstop": corner * 100, "ppd": 10},
                "ground": "/Main/J1.2", "loads": [], "comparators": ["analytical", "ngspice"],
                "sources": [{"id": "S", "volts_dc": 1.0, "series_ohm": 1.0, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
                "required": [{"probe": "V(OUT)", "unit": "dB", "measure": "ac_db", "at_hz": corner, "min": -3.02, "max": -3.0},
                             {"probe": "V(OUT)", "unit": "deg", "measure": "ac_deg", "at_hz": corner, "min": -45.1, "max": -44.9}]}
    rows = runner.run_design_scenario(g, d.models_rc(), scenario, tmp_path / "ac", backend.find())
    assert [(r["verdict"], r["reason"]) for r in rows] == [("PASS", "")] * 3  # two bands and one cross-engine comparison of the probe
    doubled = d.models_rc()
    doubled["instances"]["/Main/C1"]["params"]["c"] = 2e-6
    rows = runner.run_design_scenario(g, doubled, scenario, tmp_path / "ac2", backend.find())
    assert rows[0]["verdict"] == "FAIL"


def test_real_temperature_moves_a_diode_and_a_memory_limit_stops_the_backend(tmp_path, monkeypatch):
    import spice_design as d
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    g = graph.read(d.schematic().write(tmp_path))
    wide = [r | {"min": 0.0, "max": 6.0} for r in d.SCENARIO["required"]]

    def vsys(temp, name):
        scenario = d.SCENARIO | {"analysis": {"kind": "op", "temp_c": temp}, "required": wide, "comparators": ["analytical"]}
        rows = runner.run_design_scenario(g, d.models(), scenario, tmp_path / name, backend.find())
        assert {r["verdict"] for r in rows} == {"PASS"}, rows
        return next(r["measured"] for r in rows if "VSYS" in r["check"])

    cold, hot = vsys(-40.0, "cold"), vsys(85.0, "hot")
    assert 0.05 < hot - cold < 0.5  # the diode drops less when hot: about 2 mV per kelvin over 125 K
    both = d.SCENARIO | {"analysis": {"kind": "op", "temp_c": 85.0}, "required": wide}
    rows = runner.run_design_scenario(g, d.models(), both, tmp_path / "both", backend.find())
    assert ("NOT_RUN", "temperature_not_compared") in {(r["verdict"], r["reason"]) for r in rows}
    monkeypatch.setenv("MAKEPCB_SPICE_MAX_MEMORY_MB", "8")
    rows = runner.run_design_scenario(g, d.models(), d.SCENARIO, tmp_path / "small", backend.find())
    assert {r["verdict"] for r in rows} == {"ERROR"}  # the backend could not run inside 8 MB: never a PASS


def test_real_inductor_is_a_short_at_the_operating_point(tmp_path):
    import spice_design as d
    from makepcb.synthetic import Sch
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    sch = Sch()
    sch.part("J1", "TwoPin", (0, 0), ["TOP", "GND"], value="CONN2")
    sch.part("L1", "TwoPin", (20, 0), ["TOP", "MID"], value="4.7uH")
    sch.part("R1", "TwoPin", (40, 0), ["MID", "GND"], value="1k")
    models = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "instances": {
        "/Main/J1": d._two("builtin:port", {}, ("TOP", "GND")), "/Main/L1": d._two("builtin:L", {"l": 4.7e-6}, ("TOP", "MID")),
        "/Main/R1": d._two("builtin:R", {"r": 1000.0}, ("MID", "GND"))}}
    scenario = {"id": "l.op", "analysis": {"kind": "op"}, "ground": "/Main/J1.2", "loads": [], "comparators": ["analytical", "ngspice"],
                "sources": [{"id": "S", "volts_dc": 5.0, "series_ohm": 1000.0, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
                "required": [{"probe": "V(MID)", "unit": "V", "measure": "dc", "min": 2.499, "max": 2.501}]}
    rows = runner.run_design_scenario(graph.read(sch.write(tmp_path)), models, scenario, tmp_path / "w", backend.find())
    assert [(r["verdict"], r["reason"]) for r in rows] == [("PASS", ""), ("PASS", "")]


def test_real_averaged_buck_settles_where_its_divider_says(tmp_path):
    """5 V in, the self-authored averaged regulator on two paralleled input pads, 76.8k / 24k feedback: 3.36 V."""
    import hashlib
    import shutil
    import spice_design as d
    from makepcb.spice import compiler
    from makepcb.synthetic import Sch
    if backend.find() is None:
        pytest.skip("optional lane: no local bspice") if os.environ.get("MAKEPCB_SPICE_REQUIRED") != "1" else pytest.fail("no bspice")
    sch = Sch()
    sch.part("J1", "TwoPin", (0, 0), ["VIN", "GND"], value="CONN2")
    sch.part("U1", "SixPin", (20, 0), ["FB", "VIN", "VIN", "GND", "SW", "BST"], value="BUCK")
    for i, (ref, value, nets) in enumerate((("L1", "4.7u", ("SW", "OUT")), ("C1", "44u", ("OUT", "GND")), ("R1", "76.8k", ("OUT", "FB")),
                                            ("R2", "24k", ("FB", "GND")), ("R3", "6.6", ("OUT", "GND")), ("C2", "100n", ("BST", "SW")))):
        sch.part(ref, "TwoPin", (40 + 20 * i, 0), list(nets), value=value)
    design = sch.write(tmp_path)
    shutil.copy(Path(__file__).parent / "fixtures" / "spice" / "avgbuck.lib", tmp_path / "avgbuck.lib")
    g = graph.read(design)
    file = {"file": "avgbuck.lib", "sha256": hashlib.sha256((tmp_path / "avgbuck.lib").read_bytes()).hexdigest(),
            "origin": "self-authored in makePCB", "license": "Apache-2.0"}
    rows = lambda key, which: [{"ordinal": i + 1, "terminal": t, "cad_pin_number": p.number, "pad": p.pad, "net": p.net}
                               for i, (p, t) in enumerate(zip(g.instances[key].pins, which))]
    two = lambda model, params, nets: d._two(model, params, nets)
    models = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "_root": str(tmp_path), "instances": {
        "/Main/J1": two("builtin:port", {}, ("VIN", "GND")),
        "/Main/U1": {"model": "subckt:AVGBUCK", **file, "terminals": rows("/Main/U1", (1, 2, 2, 3, 4, 5))},
        "/Main/L1": two("builtin:L", {"l": 4.7e-6}, ("SW", "OUT")), "/Main/C1": two("builtin:C", {"c": 44e-6}, ("OUT", "GND")),
        "/Main/R1": two("builtin:R", {"r": 76800.0}, ("OUT", "FB")), "/Main/R2": two("builtin:R", {"r": 24000.0}, ("FB", "GND")),
        "/Main/R3": two("builtin:R", {"r": 6.6}, ("OUT", "GND")), "/Main/C2": two("builtin:C", {"c": 1e-7}, ("BST", "SW"))}}
    scenario = {"id": "buck.start", "analysis": {"kind": "tran", "stop": "50m", "max_step": "20u"}, "ground": "/Main/J1.2", "loads": [],
                "sources": [{"id": "S", "step": {"from": 0.0, "to": 5.0, "delay_s": 0.001, "rise_s": 1e-4}, "series_ohm": 0.05,
                             "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
                "required": [{"probe": "V(OUT)", "unit": "V", "measure": "at", "at_s": 0.0009, "min": -0.01, "max": 0.01},
                             {"probe": "V(OUT)", "unit": "V", "measure": "at", "at_s": 0.04, "min": 3.35, "max": 3.37}],
                "comparators": ["analytical"]}
    got = runner.run_design_scenario(g, models, scenario, tmp_path / "w", backend.find())
    assert [(r["verdict"], r["reason"]) for r in got] == [("PASS", ""), ("PASS", "")], got
    assert got[1]["measured"] == pytest.approx(3.36, abs=0.002)  # 0.8 V * (1 + 76.8k / 24k)
    models["instances"]["/Main/R1"]["params"]["r"] = 75000.0  # the earlier divider of the same design: 3.30 V
    assert runner.run_design_scenario(g, models, scenario, tmp_path / "w2", backend.find())[1]["verdict"] == "FAIL"
    models["instances"]["/Main/U1"]["terminals"] = rows("/Main/U1", (1, 2, 2, 3, 4, 4))  # five model pins, four mapped
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(g, models, scenario)
    assert e.value.reason == "subckt_pin_count:/Main/U1"
