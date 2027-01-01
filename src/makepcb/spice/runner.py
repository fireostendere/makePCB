"""Run design scenarios: schematic -> scratch circuit -> connectivity reconciled with the source -> measurement,
and the evidence file of a whole run with reuse of unchanged scenarios by fingerprint."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from pathlib import Path

from . import backend, compiler, evaluate
from .graph import Graph, read, sha256 as design_sha256

EVIDENCE_SCHEMA = "makepcb.spice-evidence.v1"
ADAPTER_VERSION = "12"  # bump on any change to compiling, parsing or judging: old evidence is then never reused
NAME = "circuit.bsc"


def run_design_scenario(graph: Graph, models: dict, scenario: dict, work: Path, exe: str | None) -> list[dict]:
    """One row per required check. The schematic is only ever read; everything written goes to `work`."""
    try:
        made = compiler.compile_scenario(graph, models, scenario)
    except compiler.Blocked as stop:
        return evaluate.blocked(scenario, stop.verdict, stop.reason)
    if exe is None:
        return evaluate.blocked(scenario, "NOT_RUN", "missing_bspice")
    return _execute(graph, models, scenario, made, work, exe)


def _execute(graph: Graph, models: dict, scenario: dict, made: compiler.Compiled, work: Path, exe: str) -> list[dict]:
    work.mkdir(parents=True, exist_ok=True)
    (work / NAME).write_text(made.bsc, encoding="utf-8")
    (work / "circuit.verify.json").write_text(made.sidecar, encoding="utf-8")
    (work / "node-map.json").write_text(json.dumps(made.node_map, indent=1), encoding="utf-8")
    done = backend.run(exe, ["export-spice", NAME, "-o", "circuit.cir"], work)
    deck = work / "circuit.cir"
    if done.failure or done.returncode or not deck.is_file():
        return evaluate.blocked(scenario, "ERROR", "export_spice_failed")
    try:
        seen = compiler.deck_incidence(deck.read_text(encoding="utf-8"), made.node_map["nets"][made.node_map["ground"]])
        back = compiler.deck_relation(seen, made.node_map)
    except compiler.Blocked as stop:
        return evaluate.blocked(scenario, stop.verdict, stop.reason)
    # the deck must hold every element the compiler meant, and read back to exactly the schematic's own pin groups
    if seen != made.incidence or back != compiler.source_relation(graph, models, set(made.node_map["instances"])):
        return evaluate.blocked(scenario, "ERROR", "connectivity_mismatch")
    return evaluate.measure(scenario | {"analysis": made.node_map["analysis"]}, work, NAME, exe, solver=made.solver)


def _sha(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def backend_identity(exe: str | None) -> dict:
    if exe is None:
        return {"bspice_sha256": None, "bspice_version": None, "ngspice_sha256": None}
    lib = [p for p in Path(exe).resolve().parent.parent.glob("lib/BetterSPICE/vendor/ngspice/bin/libngspice.*")]
    return {"bspice_sha256": evaluate.sha256(Path(exe)), "bspice_version": backend.run(exe, ["--version"], Path.cwd()).stdout.strip(),
            "ngspice_sha256": evaluate.sha256(lib[0]) if len(lib) == 1 else None}


def physics_fingerprint(made: compiler.Compiled, scenario: dict, identity: dict) -> str:
    """Everything a raw result depends on: the circuit, what is compared, the part values and pin map behind it,
    the tools. The bands are not in it: a changed band is judged again on the same raw result."""
    depends = {k: v for k, v in made.node_map.items() if k not in ("schematic_sha256", "electrical_identity")}
    return _sha([made.bsc, made.sidecar, depends, scenario["analysis"], sorted(scenario["comparators"]), identity,
                 ADAPTER_VERSION])


def _files(folder: Path) -> dict[str, str]:
    return {p.name: evaluate.sha256(p) for p in sorted(folder.iterdir()) if p.is_file()}


def run(design: Path, scenarios_path: Path, models_path: Path, out: Path, *, baseline: Path | None = None,
        exe: str | None = None, interconnect: dict | None = None) -> dict:
    """Run every scenario of a design into `out` and write evidence.json there. With `baseline` (an earlier run's
    folder) a scenario whose physics fingerprint and stored raw files are unchanged is not simulated again: its
    raw output is copied and judged against the current bands, and says where it was first run. Without one, or
    when anything about the baseline cannot be proven, the scenario is simulated."""
    inputs = (design, scenarios_path, models_path)
    if any(out.resolve() in (p.resolve(), *p.resolve().parents) for p in inputs):
        raise ValueError("the output folder may not hold an input")
    hashes = (design_sha256, evaluate.sha256, evaluate.sha256)
    before = [sha(p) for sha, p in zip(hashes, inputs)]
    graph = read(design)
    scenarios = evaluate.load_scenarios(scenarios_path)
    models = compiler.load_models(models_path.read_text(encoding="utf-8"), models_path.parent)
    identity = backend_identity(exe)
    old = {}
    if baseline is not None:
        try:
            doc = json.loads((baseline / "evidence.json").read_text(encoding="utf-8"))
            old = {s["id"]: s for s in doc["scenarios"]} if doc.get("schema") == EVIDENCE_SCHEMA else {}
        except (OSError, ValueError, KeyError, TypeError):
            old = {}  # no provable baseline: everything runs
    run_id = uuid.uuid4().hex
    out.mkdir(parents=True, exist_ok=True)
    records = []
    for scenario in scenarios:
        start = time.monotonic()
        work = out / scenario["id"]
        record = {"id": scenario["id"], "execution": "not_executed", "physics_fingerprint": None,
                  "first_run": None, "artifacts": {}}
        try:
            made = compiler.compile_scenario(graph, models, scenario, interconnect)
        except compiler.Blocked as stop:
            rows = evaluate.blocked(scenario, stop.verdict, stop.reason)
        else:
            fp = record["physics_fingerprint"] = physics_fingerprint(made, scenario, identity)
            record["external_models"] = made.node_map["external_models"]
            was = old.get(scenario["id"]) or {}
            kept = baseline / scenario["id"] if baseline is not None else None
            if exe is None:
                rows = evaluate.blocked(scenario, "NOT_RUN", "missing_bspice")
            elif (kept is not None and was.get("physics_fingerprint") == fp and was.get("first_run")
                  and kept.is_dir() and _files(kept) == was.get("artifacts") and not work.exists()):
                shutil.copytree(kept, work)
                rows = evaluate.measure(scenario | {"analysis": made.node_map["analysis"]}, work, NAME, None, solver=made.solver)
                record |= {"execution": "cached", "first_run": was["first_run"]}
            else:
                rows = _execute(graph, models, scenario, made, work, exe)
                record |= {"execution": "executed", "first_run": {"run_id": run_id, "physics_fingerprint": fp}}
            record["artifacts"] = _files(work) if work.is_dir() else {}
        record |= evaluate.aggregate(scenario, rows) | {"rows": rows, "seconds": round(time.monotonic() - start, 3),
                                                        "scenario_sha256": _sha(scenario)}
        record.pop("scenario")
        records.append(record)
    rows = [r for rec in records for r in rec["rows"]]
    unchanged = before == [sha(p) for sha, p in zip(hashes, inputs)]
    evidence = {
        "schema": EVIDENCE_SCHEMA, "run_id": run_id, "adapter_version": ADAPTER_VERSION, "backend": identity,
        "inputs": {"schematic_sha256": before[0], "electrical_identity": graph.identity(),
                   "scenarios_sha256": before[1], "models_sha256": before[2], "unchanged_by_run": unchanged},
        "mode": "eco" if baseline is not None else "full",
        "interconnect": "extracted from a routed board" if interconnect else "ideal",
        "counts": {"scenarios": len(records), "executed": sum(r["execution"] == "executed" for r in records),
                   "cached": sum(r["execution"] == "cached" for r in records),
                   "required_checks": len(rows), **{v: sum(r["verdict"] == v for r in rows) for v in evaluate.RANK}},
        "note": "scenario folders hold the generated circuit, with the text of any external model: share them only "
                "as that model's licence allows; evidence.json itself holds hashes, not model text",
        "scenarios": records,
        "ok": unchanged and bool(records) and all(r["verdict"] == "PASS" for r in records),
    }
    (out / "evidence.json").write_text(json.dumps(evidence, indent=1), encoding="utf-8")
    return evidence
