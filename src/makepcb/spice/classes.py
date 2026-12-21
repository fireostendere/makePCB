"""S6a: from scenario evidence to a net-class PROPOSAL. It reads evidence, writes one JSON file and changes nothing.

A schematic simulation knows the current at each terminal, not which trace will carry it, so the demand here is a
net-wide conservative envelope: per scenario the current through the net, across scenarios the largest (mutually
exclusive peaks are not added). Widths come from the reviewed stack profile through the IPC-2221 estimate PCB-WIDTH
already uses. No stack profile, a scenario that is not PASS, or a pad that cannot be named: no number.
A proposed width is not a routed width; voltage drop, vias and clearance are listed as not evaluated.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from ..board_gates import ipc2221_width_mm
from . import evaluate

PROPOSAL_SCHEMA = "makepcb.netclass-proposal.v1"
STACK_SCHEMA = "makepcb.stack-profile.v1"
NOT_EVALUATED = ["voltage_drop: needs the routed length and return path (S6b)",
                 "via_capacity: needs finished drill, plating and span (S6b)",
                 "clearance: needs the approved voltage and fabrication table",
                 "branch_currents: a split of the net before routing is a hypothesis, the envelope is net-wide"]


def _pad(owner: str, pad: str, endpoint: str | None) -> str:
    """ "RefDes.pad", the way the board rules name a pad."""
    if endpoint:
        return endpoint.rsplit("/", 1)[1]
    return f"{owner.rsplit('/', 1)[1]}.{pad}"


def demand(evidence_dir: Path) -> tuple[dict[str, dict], list[str], dict]:
    """(net -> {scenario id -> {amps, from, to, volts}}, problems, the evidence document)."""
    doc = json.loads((evidence_dir / "evidence.json").read_text(encoding="utf-8"))
    nets: dict[str, dict] = {}
    problems: list[str] = []
    for record in doc["scenarios"]:
        sid, folder = record["id"], evidence_dir / record["id"]
        if record["verdict"] != "PASS":
            problems.append(f"scenario_not_pass:{sid}:{record['verdict']}")
            continue
        if {p.name: evaluate.sha256(p) for p in sorted(folder.iterdir()) if p.is_file()} != record["artifacts"]:
            problems.append(f"artifacts_changed:{sid}")
            continue
        op = json.loads((folder / f"{sid}.stdout.txt").read_text(encoding="utf-8"))
        node_map = json.loads((folder / "node-map.json").read_text(encoding="utf-8"))
        if op.get("analysis") != "op":
            problems.append(f"no_operating_point:{sid}")
            continue
        net_of = {node: net for net, node in node_map["nets"].items()} | node_map.get("aliases", {})
        if not {t["element"] for t in node_map["terminals"]} <= set(op.get("part_ids") or []):
            problems.append(f"no_terminal_currents:{sid}")  # a run with a vendor model reports node voltages only
            continue
        volts = dict(zip(op["net_names"], op["node_v"]))
        for t in node_map["terminals"]:
            if t["node"] not in net_of or (t["owner"].startswith("@") and not t["endpoint"]):
                continue  # the node inside a source, between the ideal source and its series resistance
            amps = op["pin_i"][op["part_ids"].index(t["element"])][t["ordinal"] - 1]
            if not math.isfinite(amps):
                problems.append(f"non_finite_current:{sid}:{t['element']}")
                continue
            mine = nets.setdefault(net_of[t["node"]], {}).setdefault(
                sid, {"amps": 0.0, "from": {}, "to": {}, "volts": volts.get(t["node"])})
            if abs(amps) > 1e-12:  # into the part: the part draws from the net; out of it: the part feeds the net
                side = mine["to" if amps > 0 else "from"]
                pad = t.get("board") or _pad(t["owner"], t["pad"], t["endpoint"])
                side[pad] = side.get(pad, 0.0) + abs(amps)
        for net, per in nets.items():
            if sid in per:
                fed, drawn = sum(per[sid]["from"].values()), sum(per[sid]["to"].values())
                per[sid]["amps"] = drawn
                if abs(fed - drawn) > 1e-9 + 1e-6 * drawn:
                    problems.append(f"kirchhoff:{sid}:{net}")
    refs = [t["owner"] for s in doc["scenarios"] if (evidence_dir / s["id"] / "node-map.json").is_file()
            for t in json.loads((evidence_dir / s["id"] / "node-map.json").read_text(encoding="utf-8"))["terminals"]
            if not t["owner"].startswith("@")]
    by_ref: dict[str, set[str]] = {}
    for owner in refs:
        by_ref.setdefault(owner.rsplit("/", 1)[1], set()).add(owner)
    problems += sorted(f"ambiguous_refdes:{ref}" for ref, owners in by_ref.items() if len(owners) > 1)
    return nets, problems, doc


def _sha(path: Path | None) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path else None


def propose(evidence_dir: Path, stack_path: Path | None, rules_path: Path | None = None,
            constraints_path: Path | None = None) -> dict:
    nets, problems, doc = demand(evidence_dir)
    stack = json.loads(stack_path.read_text(encoding="utf-8")) if stack_path else None
    if stack is not None and (stack.get("schema") != STACK_SCHEMA or not stack.get("reviewed_by") or not stack.get("layers")):
        stack, problems = None, problems + ["stack_profile_not_reviewed_or_incomplete"]
    if stack_path is None:
        problems.append("no_stack_profile")
    old = (json.loads(rules_path.read_text(encoding="utf-8")).get("nets") or {}) if rules_path else {}
    limits = json.loads(constraints_path.read_text(encoding="utf-8")) if constraints_path else {}
    blocked = any(not p.startswith("ambiguous_refdes") for p in problems)  # incomplete evidence: no envelope at all
    out = {}
    for net in sorted(nets):
        per = nets[net]
        worst = max(per, key=lambda sid: per[sid]["amps"])
        amps = per[worst]["amps"]
        to: dict[str, float] = {}
        for sid in per:
            for pad, a in per[sid]["to"].items():
                to[pad] = max(to.get(pad, 0.0), a)
        entry = {"status": "proposed", "envelope_amps": amps, "limiting_scenario": worst, "envelope": "net-wide, conservative",
                 "from": sorted({p for sid in per for p in per[sid]["from"]}), "to": to,
                 "volts_min": min(per[s]["volts"] for s in per), "volts_max": max(per[s]["volts"] for s in per),
                 "per_scenario": per, "widths_mm": None, "unresolved": list(NOT_EVALUATED)}
        was = old.get(net)
        old_amps = float(was.get("amps", sum((was.get("to") or {}).values())) if isinstance(was, dict) else was) if was is not None else None
        entry["existing_rule_amps"] = old_amps
        refs = {p.split(".")[0] for p in entry["from"] + list(to)}
        mine = sorted(p for p in problems if p.startswith("ambiguous_refdes") and p.split(":")[1] in refs)
        if amps <= 0 and not (blocked or mine):
            out[net] = entry | {"status": "no_demand", "unresolved": ["no current in any scenario: a signal net, no class is proposed"]}
            continue
        if blocked or stack is None or mine:
            entry |= {"status": "not_evaluated", "unresolved": entry["unresolved"] + (mine or problems or ["no_current_in_any_scenario"])}
            if blocked:
                entry |= {"envelope_amps": None, "to": {}, "from": []}  # a missing case is not a zero
            out[net] = entry
            continue
        design = max(amps * stack["current_margin"], old_amps or 0.0)  # an existing signed rule is a floor
        entry |= {"design_amps": design, "limiting": "existing_rule" if old_amps and old_amps >= amps * stack["current_margin"] else "simulated_demand",
                  "method": f"IPC-2221, dT {stack['temperature_rise_c']} C, margin x{stack['current_margin']}"}
        step, widths = stack["width_step_mm"], {}
        for layer in stack["layers"]:
            need = ipc2221_width_mm(design, layer["copper_oz_min"], stack["temperature_rise_c"], layer["outer"])
            widths[layer["name"]] = round(max(math.ceil(need / step - 1e-9) * step, stack["min_width_mm"]), 6)  # never rounded down
        entry["widths_mm"] = widths
        table = (stack.get("clearance") or {}).get("table")
        if table:  # the approved voltage table of the stack profile; the net's own voltage to ground is the bound used
            volts = max(abs(entry["volts_min"]), abs(entry["volts_max"]))
            rows = sorted((r for r in table if r["up_to_v"] >= volts), key=lambda r: r["up_to_v"])
            entry["unresolved"] = [u for u in entry["unresolved"] if not u.startswith("clearance")]
            if rows:
                entry |= {"clearance_mm": rows[0]["mm"], "clearance_basis": f"{volts:.3f} V to ground, table row up to {rows[0]['up_to_v']} V"}
            else:
                entry |= {"status": "conflict", "conflict": f"{volts:.3f} V is above the clearance table"}
                out[net] = entry
                continue
        entry["rules_fragment"] = {"nets": {net: {"amps": round(design, 6), "from": entry["from"], "to": {p: round(a, 6) for p, a in to.items()}}}}
        cap = (limits.get(net) or {}).get("width_max_mm")
        if cap is not None and max(widths.values()) > cap:
            entry |= {"status": "conflict", "conflict": f"needs {max(widths.values())} mm, {limits[net].get('why', 'a constraint')} allows {cap} mm"}
        out[net] = entry
    depends = {"evidence_run_id": doc["run_id"], "schematic_sha256": doc["inputs"]["schematic_sha256"],
               "scenario_fingerprints": {s["id"]: s["physics_fingerprint"] for s in doc["scenarios"]},
               "stack_sha256": _sha(stack_path), "rules_sha256": _sha(rules_path), "constraints_sha256": _sha(constraints_path)}
    statuses = sorted({e["status"] for e in out.values()} - {"no_demand"}) or ["not_evaluated"]
    return {"schema": PROPOSAL_SCHEMA, "proposal_id": hashlib.sha256(json.dumps([depends, out], sort_keys=True).encode()).hexdigest()[:16],
            "status": "proposed" if statuses == ["proposed"] else "conflict" if "conflict" in statuses else "not_evaluated",
            "note": "a proposal for review: no rule, class or board was changed, and no width here is a routed width",
            "depends_on": depends, "problems": problems, "nets": out}
