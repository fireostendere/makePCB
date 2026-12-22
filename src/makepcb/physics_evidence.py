"""Evidence for one physical claim, kept apart by kind: geometry, simulation or measurement.

A claim is built before its run: what kind it is, its subject, the parameters it needs and those
supplied, the input hashes and the tolerance. Its result is recorded once; after that the tolerance
can no longer be set. One function, ``state``, decides PASS / FAIL / INCOMPLETE / NOT_RUN and fails
closed: zero evaluated objects, objects evaluated other than those required, a missing or unknown
parameter, no tolerance, no input hash, or a subject picked only by its name (a net called VBUS)
never PASS. A measurement names the instrument and calibration it came from; a simulation result
can never be recorded as one. Kinds are never merged: ``summary`` reports each on its own, and a
kind with no claim reads NOT_RUN, not "zero findings".
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

from .copper_solver import Solution

KINDS = ("geometry", "simulation", "measurement")
BASES = ("declared", "name")  # name: the subject was chosen by a naming heuristic


@dataclass
class Claim:
    kind: str
    subject: tuple[str, ...]  # net, part and scenario ids
    required_parameters: tuple[str, ...]
    parameters: dict[str, Any]  # what was supplied; None or NaN is unknown
    inputs: dict[str, str]  # role -> sha256
    basis: str = "declared"
    method: str = ""
    instrument: str = ""  # a measurement's instrument and calibration reference
    tolerance: dict[str, tuple[float, float]] | None = None  # quantity -> (low, high)
    recorded: bool = field(default=False, init=False)
    required_objects: list[str] = field(default_factory=list, init=False)
    evaluated_objects: list[str] = field(default_factory=list, init=False)
    values: dict[str, float] = field(default_factory=dict, init=False)
    failures: list[str] = field(default_factory=list, init=False)
    incomplete: list[str] = field(default_factory=list, init=False)
    not_run: list[str] = field(default_factory=list, init=False)
    detail: dict[str, Any] = field(default_factory=dict, init=False)  # the source result, unabridged

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"kind {self.kind!r} is not one of {KINDS}")
        if self.basis not in BASES:
            raise ValueError(f"basis {self.basis!r} is not one of {BASES}")
        if (self.kind == "measurement") != bool(self.instrument.strip()):
            raise ValueError("a measurement needs its instrument and calibration reference,"
                             " and only a measurement has one")

    def declare_tolerance(self, tolerance: dict[str, tuple[float, float]]) -> None:
        if self.recorded:
            raise ValueError("a tolerance is declared before the run; this claim already has a result")
        self.tolerance = dict(tolerance)

    def record(self, required_objects: list[str], evaluated_objects: list[str], *,
               values: dict[str, float] | None = None, failures: list[str] = (),
               incomplete: list[str] = (), not_run: list[str] = (),
               detail: dict[str, Any] | None = None) -> Claim:
        if self.recorded:
            raise ValueError("this claim already has a result")
        self.recorded = True
        self.required_objects, self.evaluated_objects = list(required_objects), list(evaluated_objects)
        self.values = dict(values or {})
        self.failures, self.incomplete, self.not_run = list(failures), list(incomplete), list(not_run)
        self.detail = dict(detail or {})
        return self


def unknown(value: Any) -> bool:
    return value is None or (isinstance(value, float) and not math.isfinite(value)) \
        or (isinstance(value, (str, list, tuple, dict)) and not value)


def missing_parameters(claim: Claim) -> list[str]:
    return [p for p in claim.required_parameters if unknown(claim.parameters.get(p))]


def state(claim: Claim) -> tuple[str, list[str]]:
    """The claim's state and why; the only place a state is decided."""
    if not claim.recorded:
        return "NOT_RUN", ["no result recorded"]
    failures, reasons = list(claim.failures), list(claim.incomplete)
    for quantity, (low, high) in (claim.tolerance or {}).items():
        value = claim.values.get(quantity)
        if unknown(value):
            reasons.append(f"{quantity}: no value")
        elif not low <= value <= high:
            failures.append(f"{quantity} = {value:.6g}, outside {low:g}..{high:g}")
    if failures:
        return "FAIL", failures + claim.not_run + reasons
    if missing := missing_parameters(claim):
        reasons.append("missing parameters: " + ", ".join(missing))
    if claim.not_run:
        return "NOT_RUN", claim.not_run + reasons
    if not claim.tolerance:
        reasons.append("no tolerance declared before the run")
    if not claim.inputs:
        reasons.append("no input hashes")
    if claim.basis == "name":
        reasons.append("subject chosen by its name only: needs an explicit declaration")
    required, evaluated = set(claim.required_objects), set(claim.evaluated_objects)
    if not evaluated:
        reasons.append("zero objects evaluated")
    elif evaluated != required:
        if left := sorted(required - evaluated):
            reasons.append("not evaluated: " + ", ".join(left))
        if extra := sorted(evaluated - required):
            reasons.append("evaluated but not required: " + ", ".join(extra))
    return ("INCOMPLETE", reasons) if reasons else ("PASS", [])


def _simulation(claim: Claim) -> None:
    if claim.kind != "simulation":
        raise ValueError(f"a solver result is a simulation, not {claim.kind}")


def record_copper(claim: Claim, solution: Solution) -> Claim:
    """A copper_solver result. Its objects are anonymous counts, named here by class and index."""
    _simulation(claim)

    def names(counts: dict[str, int]) -> list[str]:
        return [f"{k} {i + 1}" for k in ("objects", "vias", "terminals") for i in range(counts.get(k, 0))]

    solved = solution.status == "SOLVED"
    values = {k: getattr(solution, k) for k in ("voltage_drop_v", "resistance_ohm",
                                                "peak_current_density_a_mm2", "kcl_residual_a")}
    return claim.record(names(solution.required), names(solution.evaluated),
                        values=values if solved else None,
                        failures=[solution.note] if solution.status == "FAIL" else [],
                        incomplete=[solution.note] if solution.status == "INCOMPLETE" else [],
                        detail=asdict(solution))


def record_spice(claim: Claim, record: dict[str, Any]) -> Claim:
    """A spice_scenario.evaluate record. Every declared or required scenario must be evaluated, and
    a part counts as evaluated only when some scenario that holds it ran."""
    _simulation(claim)
    scenarios, models, status = record["scenarios"], record["models"], record["status"]
    reasons = [f"{r['name']}: {why}" for r in record["results"] for why in r["reasons"]]
    reasons += [f"scenario {name} is required but not defined" for name in scenarios["undefined"]]
    claim.inputs.update({f"{i['role']} {i['path']}": i["sha256"] for i in record["inputs"]})
    ran = bool(scenarios["evaluated"])
    return claim.record(
        [f"scenario {n}" for n in sorted(set(scenarios["evaluated"]) | set(scenarios["not_evaluated"]))]
        + [f"part {p}" for p in models["required"]],
        [f"scenario {n}" for n in scenarios["evaluated"]] + [f"part {p}" for p in models["supplied"] if ran],
        values={f"{r['name']}:{net}": v for r in record["results"] for net, v in r["volts"].items()},
        failures=reasons if status == "FAIL" else [],
        incomplete=reasons + [f"no model for {p}" for p in models["missing"]] if status == "INCOMPLETE" else [],
        not_run=(reasons or [record["engine"]]) if status == "NOT_RUN" else [],
        detail=record)


ORDER = ("FAIL", "NOT_RUN", "INCOMPLETE")  # the same precedence as state()


def summary(claims: list[Claim]) -> dict[str, dict[str, Any]]:
    """Per kind, never across kinds; a kind without a claim is NOT_RUN."""
    out = {}
    for kind in KINDS:
        rows = [(c, *state(c)) for c in claims if c.kind == kind]
        states = Counter(s for _, s, _ in rows)
        overall = next((s for s in ORDER if states[s]), "PASS") if rows else "NOT_RUN"
        out[kind] = {
            "state": overall, "note": "" if rows else f"no {kind} evaluated", "counts": dict(states),
            "claims": [{"subject": list(c.subject), "state": s, "reasons": why, "method": c.method,
                        "required_objects": c.required_objects, "evaluated_objects": c.evaluated_objects,
                        "required_parameters": list(c.required_parameters),
                        "missing_parameters": missing_parameters(c)} for c, s, why in rows]}
    return out
