"""Run design scenarios: schematic -> scratch circuit -> connectivity reconciled with the source -> measurement."""
from __future__ import annotations

import json
from pathlib import Path

from . import backend, compiler, evaluate
from .graph import Graph


def run_design_scenario(graph: Graph, models: dict, scenario: dict, work: Path, exe: str | None) -> list[dict]:
    """One row per required check. The schematic is only ever read; everything written goes to `work`."""
    try:
        made = compiler.compile_scenario(graph, models, scenario)
    except compiler.Blocked as stop:
        return evaluate.blocked(scenario, stop.verdict, stop.reason)
    if exe is None:
        return evaluate.blocked(scenario, "NOT_RUN", "missing_bspice")
    work.mkdir(parents=True, exist_ok=True)
    name = "circuit.bsc"
    (work / name).write_text(made.bsc, encoding="utf-8")
    (work / "circuit.verify.json").write_text(made.sidecar, encoding="utf-8")
    (work / "node-map.json").write_text(json.dumps(made.node_map, indent=1), encoding="utf-8")
    done = backend.run(exe, ["export-spice", name, "-o", "circuit.cir"], work)
    deck = work / "circuit.cir"
    if done.failure or done.returncode or not deck.is_file():
        return evaluate.blocked(scenario, "ERROR", "export_spice_failed")
    try:
        seen = compiler.deck_incidence(deck.read_text(encoding="utf-8"), made.node_map["nets"][made.node_map["ground"]])
        back = compiler.deck_relation(seen, made.node_map)
    except compiler.Blocked as stop:
        return evaluate.blocked(scenario, stop.verdict, stop.reason)
    # the deck must hold every element the compiler meant, and read back to exactly the schematic's own pin groups
    if seen != made.incidence or back != compiler.source_relation(graph, models):
        return evaluate.blocked(scenario, "ERROR", "connectivity_mismatch")
    return evaluate.measure(scenario, work, name, exe, solver=made.solver)
