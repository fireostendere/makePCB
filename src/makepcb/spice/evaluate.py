"""Turn raw bspice output into per-check verdicts. An exit code or a plot is never a verdict.

PASS: measured and inside the frozen band. FAIL: measured and outside it. NOT_RUN: the evidence could not be
produced (no bspice, no ngspice comparison). ERROR: the tool or its output failed (timeout, bad JSON, missing signal).

The JSON shapes are those of BetterSPICE e249ea80 (bs-engine types.rs OpResult / Waves, bs-verify CircuitResult),
read from its source and confirmed on bspice 1.2.0 with ngspice-47.
"""
from __future__ import annotations

import os
import hashlib
import json
import math
import re
import shutil
import sys
from pathlib import Path

from . import backend

SCHEMA = "makepcb.spice-scenario.v1"
RANK = {"FAIL": 3, "ERROR": 2, "NOT_RUN": 1, "PASS": 0}
_SI = {"m": 1e-3, "u": 1e-6, "n": 1e-9}
_PROBE = re.compile(r"V\((\w+)\)\Z")


class BadOutput(Exception):
    """The tool answered, but not with data a verdict can stand on. The message is the machine-readable reason."""


def si(text: str) -> float:
    return float(text[:-1]) * _SI[text[-1]] if text[-1] in _SI else float(text)


def _load(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        raise BadOutput("malformed_json") from None
    if not isinstance(data, dict):
        raise BadOutput("malformed_json")
    return data


def _finite(x: object) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise BadOutput("non_finite_value")
    return float(x)


def op_value(text: str, probe: str) -> float:
    data, net = _load(text), _net(probe)
    names, volts = data.get("net_names"), data.get("node_v")
    if not isinstance(names, list) or not isinstance(volts, list) or not names or len(names) != len(volts):
        raise BadOutput("empty_or_incomplete_op")
    hits = [i for i, n in enumerate(names) if str(n).lower() == net.lower()]  # ngspice answers in upper case
    if len(hits) != 1:
        raise BadOutput(f"missing_signal:{probe}")
    return _finite(volts[hits[0]])


def tran_value(text: str, probe: str, at: float, max_step: float) -> float:
    """V(probe) at time `at`, linear between the two samples around it; the gap there may not exceed max_step."""
    data = _load(text)
    t, series = data.get("t"), data.get("series")
    if not isinstance(t, list) or not isinstance(series, list) or len(t) < 2:
        raise BadOutput("empty_or_incomplete_tran")
    found = [s for s in series if isinstance(s, dict) and str(s.get("name")).lower() == probe.lower()]
    if len(found) != 1:
        raise BadOutput(f"missing_signal:{probe}")
    if found[0].get("unit") != "V":
        raise BadOutput(f"wrong_unit:{probe}")
    v = found[0].get("values")
    if not isinstance(v, list) or len(v) != len(t):
        raise BadOutput("empty_or_incomplete_tran")
    t = [_finite(x) for x in t]
    if any(b <= a for a, b in zip(t, t[1:])):
        raise BadOutput("time_not_increasing")
    if not t[0] <= at <= t[-1]:
        raise BadOutput("time_not_covered")
    i = max(k for k in range(len(t) - 1) if t[k] <= at)
    if t[i + 1] - t[i] > max_step * (1 + 1e-6):
        raise BadOutput("sample_gap_over_max_step")
    a, b = _finite(v[i]), _finite(v[i + 1])
    return a + (b - a) * (at - t[i]) / (t[i + 1] - t[i])


def sweep_value(text: str, probe: str, at: float, step: float) -> float:
    """V(probe) of a DC sweep at source value `at`, linear between the two sweep points around it."""
    return tran_value(text, probe, at, step)  # the same columns: `t` holds the swept value


def ac_value(text: str, probe: str, at_hz: float, measure: str) -> float:
    """Magnitude (dB) or phase (deg) at a frequency the sweep sampled; no interpolation between points."""
    data = _load(text)
    f, series = data.get("f"), data.get("series")
    if not isinstance(f, list) or not isinstance(series, list) or not f:
        raise BadOutput("empty_or_incomplete_ac")
    found = [s for s in series if isinstance(s, dict) and s.get("name") == probe]
    if len(found) != 1:
        raise BadOutput(f"missing_signal:{probe}")
    values = found[0].get({"ac_db": "mag_db", "ac_deg": "phase_deg"}[measure])
    if not isinstance(values, list) or len(values) != len(f):
        raise BadOutput("empty_or_incomplete_ac")
    near = [k for k, x in enumerate(f) if abs(_finite(x) - at_hz) <= 1e-6 * at_hz]
    if len(near) != 1:
        raise BadOutput("frequency_not_sampled")
    return _finite(values[near[0]])


def check_id(r: dict) -> str:
    at = next((r[k] for k in ("at_s", "at_v", "at_hz") if k in r), "dc")
    return f"band:{r['probe']}@{at}" + (f":{r['measure']}" if r["measure"].startswith("ac_") else "")


def analysis_args(analysis: dict, name: str, out: str) -> list[str]:
    """The bspice argument vector of one analysis; only these four shapes are ever started."""
    kind = analysis["kind"]
    temp = ["--temp", repr(float(analysis["temp_c"]))] if "temp_c" in analysis else []  # one temperature a scenario
    if kind == "op":
        return ["op", name, *temp]
    if kind == "tran":
        # bspice's own limit for the long analysis: it holds on Windows too, where the child has no address-space limit
        return ["tran", name, "--stop", analysis["stop"], "--max-step", analysis["max_step"], "--out", out, *temp,
                "--max-memory", os.environ.get("MAKEPCB_SPICE_MAX_MEMORY_MB", "4096") + "meg"]
    if kind == "dc":
        return ["dc", name, "--source", analysis["source"], "--start", repr(float(analysis["start"])),
                "--stop", repr(float(analysis["stop"])), "--step", repr(float(analysis["step"])), "--out", out, *temp]
    return ["ac", name, "--source", analysis["source"], "--fstart", repr(float(analysis["fstart"])),
            "--fstop", repr(float(analysis["fstop"])), "--ppd", str(int(analysis["ppd"])), "--out", out, *temp]


def read_value(analysis: dict, text: str, signal: str, r: dict) -> float:
    kind = analysis["kind"]
    want = {"op": ("dc",), "tran": ("at",), "dc": ("sweep_at",), "ac": ("ac_db", "ac_deg")}[kind]
    if r["measure"] not in want:
        raise BadOutput(f"measure_not_of_this_analysis:{r['measure']}")
    if "temp_c" in analysis:  # bspice wraps a temperature run: {"runs": [{"label", "result"}]}
        try:
            runs = json.loads(text)["runs"]
        except (ValueError, KeyError, TypeError):
            raise BadOutput("temperature_run_not_wrapped") from None
        if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], dict) or "result" not in runs[0]:
            raise BadOutput("temperature_run_count")
        text = json.dumps(runs[0]["result"])
    if kind == "op":
        return op_value(text, signal)
    if kind == "tran":
        return tran_value(text, signal, r["at_s"], si(analysis["max_step"]))
    if kind == "dc":
        return sweep_value(text, signal, r["at_v"], float(analysis["step"]))
    return ac_value(text, signal, r["at_hz"], r["measure"])


def ngspice_compare(text: str, kind: str, probe: str) -> tuple[str, str]:
    """(verdict, reason) of `bspice verify --json` for one signal of one analysis of the one circuit it ran."""
    results = _load(text).get("results")
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        raise BadOutput("verify_result_count")
    circuit = results[0]
    if circuit.get("skipped"):
        return "NOT_RUN", "ngspice_skipped"
    if circuit.get("approximate") is not None:
        # a vendor subcircuit runs in ngspice alone: there is no second engine to compare it with
        return "NOT_RUN", "vendor_model_single_engine"
    if circuit.get("error"):
        return "ERROR", "verify_error"
    analyses = [a for a in circuit.get("analyses") or [] if isinstance(a, dict) and a.get("kind") == kind]
    if len(analyses) != 1:
        raise BadOutput(f"missing_analysis:{kind}")
    error = str(analyses[0].get("error") or "")
    if "libngspice" in error and "not found" in error:  # bspice 1.2.0's wording, seen on a real run without the library
        return "NOT_RUN", "missing_ngspice"
    if error:
        return "ERROR", "verify_analysis_error"
    if not analyses[0].get("ng_points"):
        return "NOT_RUN", "ngspice_no_points"
    rows = [s for s in analyses[0].get("signals") or [] if isinstance(s, dict) and s.get("name") == probe]
    if len(rows) != 1:
        raise BadOutput(f"missing_signal:{probe}")
    _finite(rows[0].get("max_abs"))
    if rows[0].get("pass") is True and not rows[0].get("reference"):
        return "PASS", ""
    # a starred pass (converged / edge / fine / known) is not the plain point-by-point agreement S0 asks for
    return "FAIL", f"ngspice_disagrees:{rows[0].get('reference') or 'pointwise'}"


def _net(probe: str) -> str:
    m = _PROBE.match(probe)
    if not m:
        raise BadOutput(f"unsupported_probe:{probe}")
    return m.group(1)


def load_scenarios(path: Path) -> list[dict]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema is not {SCHEMA}")
    scenarios = doc["scenarios"]
    ids = [s["id"] for s in scenarios]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: duplicate scenario id")
    for s in scenarios:
        if s["analysis"]["kind"] not in ("op", "tran", "dc", "ac") or not s["required"]:
            raise ValueError(f"{path}: {s['id']}: unsupported analysis or no required probe")
        if set(s["comparators"]) - {"analytical", "ngspice"} or "analytical" not in s["comparators"]:
            raise ValueError(f"{path}: {s['id']}: comparators")
        for r in s["required"]:
            if r["unit"] != {"ac_db": "dB", "ac_deg": "deg"}.get(r["measure"], "V") or not r["min"] <= r["max"]:
                raise ValueError(f"{path}: {s['id']}: band or unit")
    return scenarios


def expected_checks(scenario: dict) -> list[str]:
    """Every check the scenario requires, from the scenario alone: the denominator of the verdict."""
    out = [check_id(r) for r in scenario["required"]]
    if "ngspice" in scenario["comparators"]:
        out += [f"compare.ngspice:{p}" for p in sorted({r["probe"] for r in scenario["required"]})]
    return out


def _row(scenario: dict, check: str, verdict: str, reason: str = "", **more) -> dict:
    ran = more.pop("ran", False)
    execution = "executed" if ran or verdict in ("PASS", "FAIL") else "not_executed"
    return {"scenario": scenario["id"], "check": check, "execution": execution, "verdict": verdict,
            "reason": reason, **more}


def _failure(run: backend.Run) -> str:
    return run.failure or (f"nonzero_exit:{run.returncode}" if run.returncode else "")


def run_scenario(scenario: dict, fixtures: Path, work: Path, exe: str | None, timeout: float = 120.0) -> list[dict]:
    """Run one fixture scenario on copies in `work`; the raw output of every command stays there. One row per check."""
    if exe is None:
        return blocked(scenario, "NOT_RUN", "missing_bspice")
    name = scenario["fixture"]
    work.mkdir(parents=True, exist_ok=True)
    for f in (name, f"{name.removesuffix('.bsc')}.verify.json"):
        shutil.copyfile(fixtures / f, work / f)
    return measure(scenario, work, name, exe, timeout)


def blocked(scenario: dict, verdict: str, reason: str) -> list[dict]:
    """Every required check of a scenario that could not be run, with the one reason."""
    return [_row(scenario, c, verdict, reason) for c in expected_checks(scenario)]


def measure(scenario: dict, work: Path, name: str, exe: str | None, timeout: float = 120.0,
            solver: dict[str, str] | None = None) -> list[dict]:
    """Run the scenario's analysis and comparison on `work/name` (with its sidecar). `solver` maps a scenario probe
    to the signal name the circuit file uses; without it they are the same. With `exe` None nothing is started:
    the raw outputs an earlier run left in `work` are judged again (rows say `cached`)."""
    solver = solver or {r["probe"]: r["probe"] for r in scenario["required"]}
    analysis = scenario["analysis"]
    out = None if analysis["kind"] == "op" else work / f"{scenario['id']}.{analysis['kind']}.json"
    args = analysis_args(analysis, name, out.name if out else "")
    done = _run(exe, args, work, timeout, scenario["id"])
    rows = []
    for r in scenario["required"]:
        check = check_id(r)
        band = {"unit": r["unit"], "min": r["min"], "max": r["max"], "comparator": "analytical"}
        if _failure(done):
            rows.append(_row(scenario, check, "ERROR", _failure(done), ran=True, **band))
            continue
        try:
            if r["probe"] not in solver:
                raise BadOutput(f"missing_signal:{r['probe']}")
            text = done.stdout if out is None else out.read_text(encoding="utf-8") if out.is_file() else ""
            value = read_value(analysis, text, solver[r["probe"]], r)
        except BadOutput as e:
            rows.append(_row(scenario, check, "ERROR", str(e), ran=True, **band))
            continue
        inside = r["min"] <= value <= r["max"]
        rows.append(_row(scenario, check, "PASS" if inside else "FAIL", "" if inside else "outside_band",
                         measured=value, **band))
    if "ngspice" in scenario["comparators"]:
        report = work / f"{scenario['id']}.compare.json"
        done = _run(exe, ["verify", name, "--json", report.name], work, timeout, scenario["id"] + ".verify")
        for probe in sorted({r["probe"] for r in scenario["required"]}):
            check = f"compare.ngspice:{probe}"
            try:
                if done.failure:  # exit 1 is how verify reports a disagreement, so only a process failure stops here
                    raise BadOutput(done.failure)
                if not report.is_file():
                    raise BadOutput(_failure(done) or "no_verify_report")
                if probe not in solver:
                    raise BadOutput(f"missing_signal:{probe}")
                verdict, reason = ngspice_compare(report.read_text(encoding="utf-8"), analysis["kind"], solver[probe])
                if "temp_c" in analysis:  # verify compares at its own default temperature, not at the scenario's
                    verdict, reason = "NOT_RUN", "temperature_not_compared"
            except BadOutput as e:
                verdict, reason = "ERROR", str(e)
            rows.append(_row(scenario, check, verdict, reason, ran=True, comparator="ngspice"))
    if exe is None:
        for r in rows:
            r["execution"] = "cached"
    return rows


def _run(exe: str | None, args: list[str], work: Path, timeout: float, stem: str) -> backend.Run:
    if exe is not None:
        done = backend.run(exe, args, work, timeout)
        _keep(work, stem, done)
        return done
    try:  # replay: the stored raw output of the run that made this folder
        kept = json.loads((work / f"{stem}.command.json").read_text(encoding="utf-8"))
        return backend.Run(tuple(kept["argv"]), kept["returncode"], (work / f"{stem}.stdout.txt").read_text(encoding="utf-8"),
                           "", kept["seconds"], kept["failure"])
    except (OSError, ValueError, KeyError):
        return backend.Run(tuple(args), None, "", "", 0.0, "stored_output_missing")


def _keep(work: Path, stem: str, run: backend.Run) -> None:
    (work / f"{stem}.stdout.txt").write_text(run.stdout, encoding="utf-8")
    (work / f"{stem}.stderr.txt").write_text(run.stderr, encoding="utf-8")
    (work / f"{stem}.command.json").write_text(json.dumps(
        {"argv": ["bspice", *run.argv[1:]], "returncode": run.returncode, "failure": run.failure,
         "seconds": round(run.seconds, 3)}), encoding="utf-8")


def aggregate(scenario: dict, rows: list[dict]) -> dict:
    """One verdict for the scenario. A FAIL is kept over everything; a missing or doubled check is an ERROR."""
    want, got = expected_checks(scenario), [r["check"] for r in rows]
    reasons = [f"{r['check']}: {r['verdict']} {r['reason']}".strip() for r in rows if r["verdict"] != "PASS"]
    verdicts = [r["verdict"] for r in rows]
    if sorted(want) != sorted(got) or len(set(got)) != len(got):
        verdicts.append("ERROR")
        reasons.append(f"checks expected {sorted(want)}, got {sorted(got)}")
    return {"scenario": scenario["id"], "verdict": max(verdicts, key=RANK.__getitem__), "reasons": reasons}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    """`python -m makepcb.spice.evaluate <fixtures dir> <out dir> [scenario file name]`: run every scenario, write results.json, exit 0 only
    when every scenario got the verdict it expects (PASS unless the scenario is a seeded fault)."""
    fixtures, out, *rest = (Path(p) for p in (argv if argv is not None else sys.argv[1:]))
    before = {p.name: sha256(p) for p in sorted(fixtures.iterdir()) if p.is_file()}
    exe = backend.find()
    version = backend.run(exe, ["--version"], fixtures).stdout.strip() if exe else None
    out.mkdir(parents=True, exist_ok=True)
    scenarios = load_scenarios(fixtures / (rest[0].name if rest else "scenarios.json"))
    rows, summary = [], []
    for s in scenarios:
        mine = run_scenario(s, fixtures, out / s["id"], exe)
        rows += mine
        summary.append(aggregate(s, mine) | {"expected": s.get("expect_verdict", "PASS")})
    after = {p.name: sha256(p) for p in sorted(fixtures.iterdir()) if p.is_file()}
    counts = {v: sum(r["verdict"] == v for r in rows) for v in RANK}
    ok = before == after and all(s["verdict"] == s["expected"] for s in summary)
    (out / "results.json").write_text(json.dumps(
        {"schema": "makepcb.spice-s0-results.v0", "bspice": {"sha256": sha256(Path(exe)) if exe else None,
         "version": version}, "inputs_sha256": before, "inputs_unchanged": before == after, "check_counts": counts,
         "scenarios": summary, "rows": rows, "ok": ok}, indent=1), encoding="utf-8")
    print(json.dumps({"ok": ok, "check_counts": counts, "scenarios": {s["scenario"]: s["verdict"] for s in summary}}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
