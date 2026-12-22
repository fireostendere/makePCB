"""One record for any physical claim, fail-closed (physics_evidence.py): each rule by its own case."""

from __future__ import annotations

from dataclasses import asdict

import pytest
from makepcb.copper_solver import Solution
from makepcb.physics_evidence import Claim, record_copper, record_spice, state, summary


def claim(kind="simulation", **change) -> Claim:
    args = dict(subject=("PWR",), required_parameters=("current_a",), parameters={"current_a": 1.0},
                inputs={"board": "ab12"}, tolerance={"drop_v": (0.0, 0.1)})
    return Claim(kind, **{**args, **change})


def passing(**change) -> Claim:
    return claim(**change).record(["track 1"], ["track 1"], values={"drop_v": 0.05})


def test_a_complete_claim_inside_its_tolerance_passes():
    assert state(passing()) == ("PASS", [])


def test_a_value_outside_the_tolerance_fails():
    c = claim().record(["track 1"], ["track 1"], values={"drop_v": 0.2})
    assert state(c) == ("FAIL", ["drop_v = 0.2, outside 0..0.1"])


def test_zero_evaluated_is_never_pass():
    for required in ([], ["track 1"]):
        s, why = state(claim().record(required, [], values={"drop_v": 0.05}))
        assert s == "INCOMPLETE" and "zero objects evaluated" in why


def test_evaluated_other_than_required_is_incomplete():
    s, why = state(claim().record(["track 1", "via 1"], ["track 1"], values={"drop_v": 0.05}))
    assert s == "INCOMPLETE" and why == ["not evaluated: via 1"]
    s, why = state(claim().record(["track 1"], ["track 1", "via 9"], values={"drop_v": 0.05}))
    assert s == "INCOMPLETE" and why == ["evaluated but not required: via 9"]


@pytest.mark.parametrize("value", [None, float("nan")])
def test_a_missing_or_unknown_parameter_is_incomplete(value):
    s, why = state(passing(parameters={"current_a": value}))
    assert s == "INCOMPLETE" and why == ["missing parameters: current_a"]
    s, why = state(passing(parameters={}))
    assert s == "INCOMPLETE" and why == ["missing parameters: current_a"]


def test_a_subject_picked_by_its_name_cannot_pass():
    s, why = state(passing(basis="name"))
    assert s == "INCOMPLETE" and why == ["subject chosen by its name only: needs an explicit declaration"]


def test_no_tolerance_and_no_input_hash_are_incomplete():
    assert state(passing(tolerance=None))[1] == ["no tolerance declared before the run"]
    assert state(passing(tolerance={}))[1] == ["no tolerance declared before the run"]
    assert state(passing(inputs={}))[1] == ["no input hashes"]


def test_a_tolerance_quantity_without_a_value_is_incomplete():
    c = claim().record(["track 1"], ["track 1"], values={})
    assert state(c) == ("INCOMPLETE", ["drop_v: no value"])


def test_a_tolerance_set_after_the_result_is_refused():
    c = claim(tolerance=None)
    c.declare_tolerance({"drop_v": (0.0, 0.1)})  # before the run: accepted
    c.record(["track 1"], ["track 1"], values={"drop_v": 0.5})
    with pytest.raises(ValueError, match="declared before the run"):
        c.declare_tolerance({"drop_v": (0.0, 1.0)})
    assert state(c)[0] == "FAIL"
    with pytest.raises(ValueError, match="already has a result"):
        c.record(["track 1"], ["track 1"], values={"drop_v": 0.05})


def test_unrecorded_and_not_run_claims_are_not_run():
    assert state(claim()) == ("NOT_RUN", ["no result recorded"])
    s, why = state(claim().record([], [], not_run=["no solver implemented"]))
    assert s == "NOT_RUN" and why[0] == "no solver implemented"


def test_kinds_are_checked_and_a_measurement_needs_its_instrument():
    with pytest.raises(ValueError, match="kind"):
        claim("estimate")
    with pytest.raises(ValueError, match="instrument"):
        claim("measurement")
    with pytest.raises(ValueError, match="instrument"):
        claim("simulation", instrument="DMM 34465A cal 2026-03")  # a simulation is not a measurement
    m = claim("measurement", instrument="DMM 34465A, calibration cert 12345 (2026-03)")
    assert state(m.record(["track 1"], ["track 1"], values={"drop_v": 0.05}))[0] == "PASS"
    with pytest.raises(ValueError, match="simulation, not measurement"):
        record_copper(claim("measurement", instrument="DMM"), Solution("SOLVED", "x"))


def test_the_summary_keeps_kinds_apart_and_an_absent_kind_is_not_run():
    out = summary([passing(), claim("geometry").record(["gap 1"], ["gap 1"], values={"drop_v": 0.5})])
    assert set(out) == {"geometry", "simulation", "measurement"}
    assert out["simulation"]["state"] == "PASS" and out["geometry"]["state"] == "FAIL"
    assert out["measurement"] == {"state": "NOT_RUN", "note": "no measurement evaluated", "counts": {},
                                  "claims": []}
    assert summary([])["simulation"]["state"] == "NOT_RUN"
    row = out["simulation"]["claims"][0]
    assert row["required_objects"] == ["track 1"] and row["evaluated_objects"] == ["track 1"]
    mixed = summary([passing(), claim().record([], [], not_run=["engine missing"]), passing(basis="name")])
    assert mixed["simulation"]["state"] == "NOT_RUN"
    assert mixed["simulation"]["counts"] == {"PASS": 1, "NOT_RUN": 1, "INCOMPLETE": 1}


# ------------------------------------------------------------------------------- adapters


def test_a_solved_copper_solution_keeps_everything():
    s = Solution("SOLVED", "1 A from TP1.TP to TP2.TP on PWR", {"objects": 3, "vias": 0, "terminals": 2,
                                                               "cells": 900},
                 {"objects": 3, "vias": 0, "terminals": 2}, 0.0215, 0.0215, 62.6, (0, (4.5, 5.0)), 1e-12)
    c = record_copper(claim(tolerance={"voltage_drop_v": (0.0, 0.03)}), s)
    assert c.detail == asdict(s)
    assert c.required_objects == ["objects 1", "objects 2", "objects 3", "terminals 1", "terminals 2"]
    assert c.evaluated_objects == c.required_objects
    assert c.values == {"voltage_drop_v": 0.0215, "resistance_ohm": 0.0215,
                        "peak_current_density_a_mm2": 62.6, "kcl_residual_a": 1e-12}
    assert state(c) == ("PASS", [])


def test_copper_fail_and_incomplete_map_to_fail_and_incomplete():
    opened = record_copper(claim(), Solution("FAIL", "open path: no copper of PWR joins TP1.TP to TP2.TP"))
    assert state(opened)[0] == "FAIL"
    assert state(opened)[1][0] == "open path: no copper of PWR joins TP1.TP to TP2.TP"
    assert opened.values == {}
    partial = Solution("INCOMPLETE", "use a smaller cell", {"objects": 2, "vias": 0, "terminals": 2},
                       {"objects": 3, "vias": 0, "terminals": 2})
    s, why = state(record_copper(claim(tolerance={"voltage_drop_v": (0.0, 1.0)}), partial))
    assert s == "INCOMPLETE" and "use a smaller cell" in why and "not evaluated: objects 3" in why


def spice_record(status="PASS", evaluated=("usb",), not_evaluated=(), missing=(), engine="ngspice-42"):
    return {"kind": "screening", "status": status, "engine": engine,
            "inputs": [{"role": "schematic", "path": "/x/design.dchxml", "sha256": "aa"},
                       {"role": "models", "path": "/x/models.json", "sha256": "bb"}],
            "sheets_in_schematic": ["Main"],
            "models": {"required": ["D1", "R1"], "supplied": sorted({"D1", "R1"} - set(missing)),
                       "missing": list(missing)},
            "scenarios": {"required": ["usb"], "undefined": [], "evaluated": list(evaluated),
                          "not_evaluated": list(not_evaluated)},
            "results": [{"name": n, "status": status, "volts": {"VOUT": 4.3}, "reasons": []} for n in evaluated]}


def test_a_passing_spice_record_keeps_everything():
    record = spice_record()
    c = record_spice(claim(inputs={}, tolerance={"usb:VOUT": (4.0, 4.6)}), record)
    assert c.detail == record
    assert c.inputs == {"schematic /x/design.dchxml": "aa", "models /x/models.json": "bb"}
    assert c.required_objects == ["scenario usb", "part D1", "part R1"] == c.evaluated_objects
    assert c.values == {"usb:VOUT": 4.3}
    assert state(c) == ("PASS", [])


def test_a_spice_record_with_nothing_evaluated_is_never_pass():
    c = record_spice(claim(tolerance={"usb:VOUT": (4.0, 4.6)}),
                     spice_record("NOT_RUN", evaluated=(), not_evaluated=("usb",),
                                  engine="ngspice is not on PATH and docker image makepcb-ngspice is not available"))
    assert state(c)[0] == "NOT_RUN" and "ngspice is not on PATH" in state(c)[1][0]
    assert c.evaluated_objects == []  # no part counts as evaluated when no scenario ran
    lacking = record_spice(claim(tolerance={"usb:VOUT": (4.0, 4.6)}),
                           spice_record("INCOMPLETE", evaluated=(), not_evaluated=("usb",), missing=("R1",)))
    s, why = state(lacking)
    assert s == "INCOMPLETE" and "no model for R1" in why and "zero objects evaluated" in why
