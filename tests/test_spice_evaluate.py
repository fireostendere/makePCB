"""S0 of the BetterSPICE adapter without the backend: fixtures, verdict rules and every way the tool can let us down.

The fake runner below stands in for bspice only to exercise parsing and error paths. It proves nothing about the real
simulator; tests/test_spice_backend_real.py does that.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

from makepcb.spice import backend, evaluate

FIXTURES = Path(__file__).parent / "fixtures" / "spice"
SCENARIOS = {s["id"]: s for s in evaluate.load_scenarios(FIXTURES / "scenarios.json")}


def parts(path: Path) -> dict:
    return {p["id"]: p.get("p", {}) for p in json.loads(path.read_text())["parts"]}


def rc_exact(t: float, p: dict) -> float:
    """Response of R-C, initially at 0 V, to a 0 -> v2 ramp of length `rise` starting at `delay` (closed form)."""
    tau, rise, x = p["R1"]["r"] * p["C1"]["c"], p["V1"]["rise"], t - p["V1"]["delay"]
    if x <= 0:
        return 0.0
    if x <= rise:
        return p["V1"]["v2"] * (x - tau * (1 - math.exp(-x / tau))) / rise
    return p["V1"]["v2"] * (1 - tau / rise * (math.exp(rise / tau) - 1) * math.exp(-x / tau))


def fake(mode: str = "good"):
    """A stand-in for backend.run that answers from the copied fixture with the closed forms."""
    def run(exe, args, cwd, timeout=120.0):
        assert args[0] in backend.ALLOWED
        done = lambda out="", code=0, failure="": backend.Run((exe, *args), None if failure else code, out, "", 0.0, failure)
        if args[0] == "--version":
            return done("fake bspice, not a simulator")
        p = parts(cwd / args[1])
        if mode == "timeout":
            return done(failure="timeout")
        if mode == "nonzero":  # also how a solver that does not converge ends: diagnostics and exit 1
            return done('{"code":"E_CONVERGENCE"}', 1)
        if args[0] == "op":
            if mode == "malformed":
                return done('{"net_names": ["VIN", "MI')
            mid = p["V1"]["v"] * p["R2"]["r"] / (p["R1"]["r"] + p["R2"]["r"])
            names = ["VIN"] if mode == "missing_signal" else ["VIN", "MID"]
            volts = [5.0, float("nan") if mode == "nan" else mid][:len(names)]
            return done(json.dumps({"net_names": names, "node_v": volts, "analysis": "op"}))
        if args[0] == "tran":
            step = evaluate.si(args[args.index("--max-step") + 1]) * (3 if mode == "coarse" else 1)
            t = [k * step for k in range(round(evaluate.si(args[args.index("--stop") + 1]) / step) + 1)]
            if mode == "truncated":
                t = t[:50]
            series = [] if mode == "missing_signal" else [{"name": "V(OUT)", "unit": "V", "values": [rc_exact(x, p) for x in t]}]
            text = json.dumps({"t": t, "series": series, "analysis": "tran"})
            (cwd / args[args.index("--out") + 1]).write_text(text[:40] if mode == "malformed" else text)
            return done()
        kind = "op" if "R2" in p else "tran"
        signal = {"name": "V(MID)" if kind == "op" else "V(OUT)", "unit": "V", "max_abs": 1e-12, "tol": 1e-6, "pass": True}
        result = {"file": args[1], "analyses": [{"kind": kind, "signals": [signal], "ng_points": 1, "pass": True}], "pass": True}
        if mode == "ngspice_skipped":
            result = {"file": args[1], "analyses": [], "skipped": "no reference simulator", "pass": False}
        if mode == "ngspice_missing":
            result["analyses"][0] |= {"error": "ngspice op failed: libngspice.so was not found (looked in $BSPICE_NGSPICE)", "ng_points": 0, "signals": []}
            result["pass"] = False
        if mode == "empty_analyses":
            result["analyses"] = []
        if mode == "ngspice_disagrees":
            signal["pass"] = False
        (cwd / args[args.index("--json") + 1]).write_text(json.dumps({"summary": {}, "results": [result]}))
        return done(code=0 if result["pass"] else 1)
    return run


def verdict(monkeypatch, tmp_path, scenario: str, mode: str) -> dict:
    monkeypatch.setattr(backend, "run", fake(mode))
    s = SCENARIOS[scenario]
    return evaluate.aggregate(s, evaluate.run_scenario(s, FIXTURES, tmp_path, "bspice"))


def test_the_frozen_bands_are_the_closed_forms_not_fitted_to_a_run():
    d, rc = parts(FIXTURES / "divider.bsc"), parts(FIXTURES / "rc.bsc")
    assert d["V1"]["v"] * d["R2"]["r"] / (d["R1"]["r"] + d["R2"]["r"]) == 2.5
    assert d["V1"]["v"] / (d["R1"]["r"] + d["R2"]["r"]) == 2.5e-3
    assert rc["R1"]["r"] * rc["C1"]["c"] == pytest.approx(1e-3) and rc["C1"]["ic"] == 0 and rc["V1"]["v1"] == 0
    band = SCENARIOS["divider.nominal"]["required"][0]
    assert (band["min"], band["max"]) == (2.499, 2.501)
    assert SCENARIOS["divider.r2_2k"]["required"] == SCENARIOS["divider.nominal"]["required"]  # the claim did not move
    for s in ("rc.step10u", "rc.step5u"):
        before, at_tau = SCENARIOS[s]["required"]
        assert before["at_s"] < rc["V1"]["delay"] and (before["min"], before["max"]) == (-0.001, 0.001)
        assert at_tau["at_s"] == pytest.approx(rc["V1"]["delay"] + 1e-3)  # one time constant after the edge
        assert (at_tau["min"], at_tau["max"]) == pytest.approx((0.6321 - 0.005, 0.6321 + 0.005))
        assert rc_exact(at_tau["at_s"], rc) == pytest.approx(1 - math.exp(-1), abs=3e-4)  # the 1 us ramp costs 0.2 mV


def test_good_answers_pass_every_required_check(monkeypatch, tmp_path):
    for s in ("divider.nominal", "rc.step10u", "rc.step5u"):
        assert verdict(monkeypatch, tmp_path / s, s, "good") == {"scenario": s, "verdict": "PASS", "reasons": []}


def test_a_changed_resistor_fails_the_old_claim_though_both_engines_agree(monkeypatch, tmp_path):
    s = SCENARIOS["divider.r2_2k"]
    monkeypatch.setattr(backend, "run", fake())
    rows = evaluate.run_scenario(s, FIXTURES, tmp_path, "bspice")
    assert [(r["check"], r["verdict"]) for r in rows] == [("band:V(MID)@dc", "FAIL"), ("compare.ngspice:V(MID)", "PASS")]
    assert rows[0]["measured"] == pytest.approx(10 / 3)
    assert evaluate.aggregate(s, rows)["verdict"] == "FAIL"


def test_no_bspice_is_not_run_for_every_required_check(tmp_path):
    s = SCENARIOS["divider.nominal"]
    rows = evaluate.run_scenario(s, FIXTURES, tmp_path, None)
    assert [r["check"] for r in rows] == evaluate.expected_checks(s)
    assert {(r["verdict"], r["execution"], r["reason"]) for r in rows} == {("NOT_RUN", "not_executed", "missing_bspice")}
    assert all("measured" not in r for r in rows) and not list(tmp_path.iterdir())


@pytest.mark.parametrize(("scenario", "mode", "want", "reason"), [
    ("divider.nominal", "ngspice_skipped", "NOT_RUN", "ngspice_skipped"),  # the band passed; the job still does not
    ("divider.nominal", "ngspice_missing", "NOT_RUN", "missing_ngspice"),
    ("divider.nominal", "ngspice_disagrees", "FAIL", "ngspice_disagrees:pointwise"),
    ("divider.nominal", "empty_analyses", "ERROR", "missing_analysis:op"),
    ("divider.nominal", "malformed", "ERROR", "malformed_json"),
    ("divider.nominal", "missing_signal", "ERROR", "missing_signal:V(MID)"),
    ("divider.nominal", "nan", "ERROR", "non_finite_value"),
    ("divider.nominal", "nonzero", "ERROR", "nonzero_exit:1"),
    ("divider.nominal", "timeout", "ERROR", "timeout"),
    ("rc.step10u", "malformed", "ERROR", "malformed_json"),
    ("rc.step10u", "truncated", "ERROR", "time_not_covered"),
    ("rc.step10u", "missing_signal", "ERROR", "missing_signal:V(OUT)"),
    ("rc.step10u", "coarse", "ERROR", "sample_gap_over_max_step"),
    ("rc.step10u", "timeout", "ERROR", "timeout"),
])
def test_a_tool_failure_is_never_green(monkeypatch, tmp_path, scenario, mode, want, reason):
    got = verdict(monkeypatch, tmp_path, scenario, mode)
    assert got["verdict"] == want and any(reason in r for r in got["reasons"]), got


def test_a_fail_outranks_a_check_that_did_not_run_and_a_lost_check_is_an_error(monkeypatch, tmp_path):
    got = verdict(monkeypatch, tmp_path, "divider.r2_2k", "ngspice_skipped")
    assert got["verdict"] == "FAIL" and len(got["reasons"]) == 2  # both reasons shown, not one light
    s = SCENARIOS["divider.nominal"]
    rows = evaluate.run_scenario(s, FIXTURES, tmp_path, "bspice")
    assert evaluate.aggregate(s, rows[:1])["verdict"] == "ERROR"
    assert evaluate.aggregate(s, rows + rows[:1])["verdict"] == "ERROR"


def test_inputs_are_copied_never_written_and_the_run_reports_itself(monkeypatch, tmp_path, capsys):
    before = {p.name: evaluate.sha256(p) for p in FIXTURES.iterdir()}
    monkeypatch.setattr(backend, "find", lambda: None)
    assert evaluate.main([str(FIXTURES), str(tmp_path / "none")]) == 1  # no backend: nothing ran, so not a success
    report = json.loads((tmp_path / "none" / "results.json").read_text())
    assert report["check_counts"] == {"FAIL": 0, "ERROR": 0, "NOT_RUN": 9, "PASS": 0} and report["bspice"]["version"] is None
    monkeypatch.setattr(backend, "find", lambda: sys.executable)
    monkeypatch.setattr(backend, "run", fake())
    assert evaluate.main([str(FIXTURES), str(tmp_path / "fake")]) == 0
    report = json.loads((tmp_path / "fake" / "results.json").read_text())
    assert report["check_counts"] == {"FAIL": 1, "ERROR": 0, "NOT_RUN": 0, "PASS": 8} and report["inputs_unchanged"]
    assert {s["scenario"]: s["verdict"] for s in report["scenarios"]}["divider.r2_2k"] == "FAIL"
    assert before == {p.name: evaluate.sha256(p) for p in FIXTURES.iterdir()}


def test_the_runner_starts_only_listed_sub_commands_and_bounds_time(tmp_path):
    for banned in (["mcp"], ["app", "x"], ["import", "x"], []):
        with pytest.raises(ValueError):
            backend.run(sys.executable, banned, tmp_path)
    done = backend.run(sys.executable, ["--version"], tmp_path)  # a real subprocess, no shell
    assert done.returncode == 0 and "Python" in done.stdout + done.stderr
    assert backend.run(str(tmp_path / "absent"), ["--version"], tmp_path).failure == "cannot_start"
    (tmp_path / "op").write_text("import time; time.sleep(30)")  # `python op` runs this file
    slow = backend.run(sys.executable, ["op"], tmp_path, timeout=0.5)
    assert slow.failure == "timeout" and slow.returncode is None and slow.seconds < 10


def test_a_named_bspice_that_is_absent_is_not_replaced_by_another(monkeypatch, tmp_path):
    monkeypatch.setenv("MAKEPCB_BSPICE", str(tmp_path / "bspice"))
    assert backend.find() is None


def test_sweep_and_ac_readings_refuse_what_was_not_sampled():
    ac = json.dumps({"f": [10.0, 100.0], "series": [{"name": "V(OUT)", "mag_db": [-1.0, -3.0], "phase_deg": [-10.0, -45.0]}]})
    assert evaluate.ac_value(ac, "V(OUT)", 100.0, "ac_db") == -3.0 and evaluate.ac_value(ac, "V(OUT)", 100.0, "ac_deg") == -45.0
    for text, probe, hz, reason in ((ac, "V(OUT)", 50.0, "frequency_not_sampled"), (ac, "V(X)", 100.0, "missing_signal:V(X)"),
                                    ('{"f": [], "series": []}', "V(OUT)", 100.0, "empty_or_incomplete_ac"), (ac[:30], "V(OUT)", 100.0, "malformed_json")):
        with pytest.raises(evaluate.BadOutput, match=reason.replace("(", "\\(").replace(")", "\\)")):
            evaluate.ac_value(text, probe, hz, "ac_db")
    dc = json.dumps({"t": [0.0, 2.5, 5.0], "series": [{"name": "V(MID)", "unit": "V", "values": [0.0, 1.25, 2.5]}]})
    assert evaluate.sweep_value(dc, "V(MID)", 2.5, 2.5) == 1.25
    with pytest.raises(evaluate.BadOutput, match="sample_gap_over_max_step"):
        evaluate.sweep_value(dc, "V(MID)", 1.0, 0.5)  # the sweep was coarser than the scenario says
    with pytest.raises(evaluate.BadOutput, match="measure_not_of_this_analysis"):
        evaluate.read_value({"kind": "op"}, "{}", "V(MID)", {"measure": "ac_db"})


def test_the_s5_bands_are_the_closed_forms():
    doc = {s["id"]: s for s in evaluate.load_scenarios(FIXTURES / "scenarios_s5.json")}
    lp = parts(FIXTURES / "lowpass.bsc")
    fc = 1 / (2 * math.pi * lp["R1"]["r"] * lp["C1"]["c"])
    assert doc["lowpass.c_2u"]["required"] == doc["lowpass.ac"]["required"]  # the fault does not move the claim
    for r in doc["lowpass.ac"]["required"]:
        x = r["at_hz"] / fc
        want = -10 * math.log10(1 + x * x) if r["measure"] == "ac_db" else -math.degrees(math.atan(x))
        assert (r["min"] + r["max"]) / 2 == pytest.approx(want, abs=1e-3) and r["max"] - r["min"] <= 0.2001
    assert doc["lowpass.ac"]["required"][0]["at_hz"] == pytest.approx(fc)
    for r in doc["divider.sweep"]["required"]:
        assert (r["min"], r["max"]) == pytest.approx((r["at_v"] / 2 - 0.001, r["at_v"] / 2 + 0.001))
