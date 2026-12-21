"""S0 against the real local bspice and its ngspice comparison. This is the only test that proves the backend works.

Optional lane: skipped when bspice is absent. Required lane (MAKEPCB_SPICE_REQUIRED=1): absent bspice, a check that
did not run or a missing result all fail.
"""
from __future__ import annotations

import json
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
