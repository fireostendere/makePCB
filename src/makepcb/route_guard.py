"""Protect already connected pads and routing constraints on full, freshly refilled copper."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .iteration import Box, Plan, Snapshot
from .model import Finding, GateResult


def _lost_connections(before: Snapshot, after: Snapshot) -> list[Finding]:
    # Every old connected component must map wholly into one new component.
    # This is linear in pad count after union-find, not a list of all pad pairs.
    seen: dict[tuple[str, int], tuple[str, int]] = {}
    losses = []
    new = after.pad_partition
    for pad, old_piece in before.pad_partition.items():
        net, ref, pin, at, _ = pad
        label = f"{ref}.{pin}"
        if pad not in new:
            losses.append(Finding("board", (net, label), "component pad removed or changed", at))
            continue
        anchor, piece = seen.setdefault((net, old_piece), (label, new[pad]))
        if new[pad] != piece:
            losses.append(Finding("board", (net, anchor, label), "previously joined pads separated after refill", at))
    return losses


def _issues(check: GateResult) -> Counter[Finding]:
    if check.id != "PCB-UNROUTED":
        return Counter(check.findings)
    # An improving partial route changes the identity of the largest island, the
    # number of pins outside it, and sometimes the number of saved ratlines.
    # Check the actual partition instead, keeping loose copper and rules findings.
    return Counter(f for f in check.findings if f.where != "board" or f.objects and f.limit != 1.0)


def regressions(before: Snapshot, after: Snapshot) -> list[tuple[str, Finding]]:
    """Block new physical faults, not unchanged failures or a smaller remaining open list."""
    if before is after:
        return []
    if (before.rules_sha256 != after.rules_sha256
            or before.board.routing_policy_sha256 != after.board.routing_policy_sha256):
        raise ValueError("rules or routing policy changed during planning")
    failures = [("PCB-UNROUTED", finding) for finding in _lost_connections(before, after)]
    for old, new in zip(before.route_checks, after.route_checks, strict=True):
        if new.status == "NOT_RUN" and old.status != "NOT_RUN":
            failures.append((new.id, Finding("board", (), "check no longer available: " + new.note)))
        failures.extend((new.id, item) for item in (_issues(new) - _issues(old)).elements())
        if new.id == "PCB-UNROUTED":
            def ratlines(g: GateResult) -> float:
                return sum((f.measured or 0) for f in g.findings if f.where == "board" and not f.objects)
            if ratlines(new) > ratlines(old):
                failures.append((new.id, Finding("board", (), "additional unconnected ratlines",
                                                 measured=ratlines(new), limit=ratlines(old))))
    return failures


def _counts(snapshot: Snapshot) -> dict[str, dict[str, Any]]:
    return {g.id: {"status": g.status, "findings": len(g.findings)} for g in snapshot.route_checks}


def guarded_route(before: Snapshot, after: Snapshot, edits: list[dict[str, Any]],
                  box: Box, nets: list[str], left: list[str], width: float) -> Plan:
    """Reject the entire conflicting proposal, never emit a subset without another refill."""
    issues = regressions(before, after)
    widths: dict[str, set[float]] = defaultdict(set)
    vias: Counter[str] = Counter()
    layers: dict[str, set[str]] = defaultdict(set)
    requested = set(nets)
    for edit in edits:
        net = edit["net"]
        if net not in requested:
            issues.append(("SCOPE", Finding("board", (net,), "route outside the requested net set")))
        widths[net].add(edit["width"])
        layers[net].update(edit["layers"])
        vias[net] += len(edit["vias"])
    power = next(g for g in after.route_checks if g.id == "PCB-WIDTH")
    for net in power.numbers.get("supply_nets_without_current", []):
        if net in widths:
            issues.append((power.id, Finding("rules", (net,), "declare current before routing this supply")))
    required = power.numbers.get("required_mm", {})
    review = {
        "kind": "route", "box_mm": list(box), "requested": list(nets), "base_width_mm": width,
        "left": list(left), "attempted_left": list(left), "rejected": bool(issues), "issue_count": len(issues),
        "issues": [{"gate": gate, **finding.to_dict()} for gate, finding in issues[:20]],
        "before": _counts(before), "attempted": _counts(after),
        "attempted_copper": {n: {"widths_mm": sorted(widths[n]), "layers": sorted(layers[n]),
                                 "via_count": vias[n], "supply_required_mm": required.get(n)}
                             for n in sorted(widths)},
    }
    plan = Plan(before, before if issues else after, [] if issues else edits, review)
    plan.verify_inputs()
    return plan
