"""Incremental check of one edit: the gates of ``Snapshot.route_checks`` on an explicit dependency closure.

The closure starts from impact.py (old and new copper, neighbours within the clearance on every layer the
copper or its vias span, touched pours as whole pours, pairs over them, both members of a pair) and adds
the nets whose trace numbers shifted with their neighbours, since findings name traces by number. Pours
are refilled only where impact says the fill can change; every other pour keeps the before revision's
fill. Gates then run on the board less the traces and vias of nets outside the closure: pads, holes,
pours and policy stay whole. Whatever cannot be proven local runs in full and says why.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import board_gates as gates
from easyeda_conv.board_reader import Board
from .electrical_gates import _rules_data
from .evidence import untouched_digest
from easyeda_conv.geom import Box, box_gap, box_of
from .impact import _inferred_pairs, _pour_key, impact
from .iteration import Snapshot
from .mains import of
from .model import Finding, GateResult
from .pour_fill import refill

REACH_MM = 0.5  # impact.py's smallest neighbour radius
# A whole-board aggregate in the findings: PCB-VIAS "the board has no via"; PCB-UNROUTED's count of the
# file's open ratlines, which depends on the pads at every ratline end.
GLOBAL = {"PCB-VIAS": lambda layout, rules: gates.vias(layout),
          "PCB-UNROUTED": lambda layout, rules: gates.unrouted(layout, rules)}
New = Counter[tuple[str, Finding]]


@dataclass
class Incremental:
    mode: str  # "incremental" or "full"
    reasons: list[str]  # why full; empty when incremental
    new: New  # (gate id, finding) in the after board and not in the before one
    scope: dict[str, Any]


def _new(before: Iterable[GateResult], after: Iterable[GateResult]) -> New:
    old = Counter((g.id, f) for g in before for f in g.findings)
    return Counter((g.id, f) for g in after for f in g.findings) - old


def _route_checks(board: Board, rules: Path | None) -> tuple[GateResult, ...]:
    snapshot = Snapshot(board, rules)
    snapshot.__dict__["layout"] = gates.Layout(board)  # pours are filled already: no second refill
    return snapshot.route_checks


def _within(board: Board, nets: set[str]) -> Board:
    keep = nets | {None}
    return replace(board, segments=[s for s in board.segments if s.net in nets],
                   pads=[p for p in board.pads if not p.via or p.net in keep],
                   turns=[t for t in board.turns if t.net in nets])


def _numbered(board: Board) -> dict[str, list]:
    traces = defaultdict(list)
    for s in board.segments:
        traces[s.net].append((s.trace, s.layer, s.width, s.a, s.b))
    return traces


def _fab_reach(spec: Any) -> float:
    if isinstance(spec, dict):
        return max(map(_fab_reach, spec.values()), default=0.0)
    return float(spec) if isinstance(spec, (int, float)) and not isinstance(spec, bool) else 0.0


def check(before: Snapshot, after: Snapshot, nets: Iterable[str], box: Box | None) -> Incremental:
    """``nets``/``box``: the editable region, as in ``evidence.untouched_digest``. Raises ValueError when
    copper outside it changed; routing policy is impact's to compare and sends the check to full."""
    nets = set(nets)

    def outside(s: Snapshot) -> str:
        # untouched_digest keeps every drill hole, so a via added inside the region would read as an
        # edit outside it: a via in the region is editable together with its drill.
        pads = [replace(p, hole=0.0) if p.via and p.net in nets and (box is None or box_gap(p.shape.box, box) <= 0)
                else p for p in s.board.pads]
        return untouched_digest(replace(s.board, pads=pads, routing_policy_sha256=""), nets, box)

    if outside(before) != outside(after):
        raise ValueError("copper outside the editable region changed")
    found = impact(before.board.path, after.board.path, before_rules=before.rules, after_rules=after.rules)
    if (found.before.source_sha256, found.after.source_sha256) != (before.board.source_sha256,
                                                                   after.board.source_sha256):
        raise ValueError("a board file changed after its snapshot was read")
    report = found.report
    names = {n for b in (before.board, after.board) for n in [*(p.net for p in b.pads if p.net),
                                                                *(s.net for s in b.segments)]}
    full_ids = {"PCB-VIAS"} | ({"PCB-UNROUTED"} if before.board.ratlines or after.board.ratlines else set())
    reasons = list(report["fallback_reasons"])
    if [_pour_key(p) for p in before.board.pours] != [_pour_key(p) for p in after.board.pours] and not reasons:
        reasons.append("pour order changed")  # impact compares pours as a set; refill reuse pairs them by place
    spec = _rules_data(after.rules).get("fab", gates.JLCPCB_LIMITS) if after.rules else gates.JLCPCB_LIMITS
    if of(after.board) or of(before.board):
        reasons.append("the mains gap is judged on the whole board")
    if _fab_reach(spec) > REACH_MM:
        reasons.append(f"a fab limit reaches past the {REACH_MM} mm neighbour radius")
    if reasons:
        return Incremental("full", reasons, _new(before.route_checks, after.route_checks), {
            "checked_nets": sorted(names), "unchecked_nets": [], "refilled_pours": "all",
            "local_gates": [], "full_gates": [g.id for g in after.route_checks]})

    # A pour's fill depends on the copper under it and the outlines of the pours before it, poured or
    # not: an untouched pour is set unpoured for the refill, then takes the before revision's fill.
    touched = {(row["layer"], row["net"], tuple(row["box_mm"])) for row in report["pours"]}
    mask = [(after.board.layer_name(p.layer), p.net, box_of(p.outline)) in touched for p in after.board.pours]
    fresh = refill(replace(after.board, pours=[p if m else replace(p, poured=False)
                                               for p, m in zip(after.board.pours, mask)]))
    poured = gates.Layout(replace(after.board, pours=[p if m else q for p, q, m in
                                                      zip(fresh.pours, before.layout.board.pours, mask, strict=True)]))
    closure = set(report["check_nets"])
    old, new = _numbered(before.board), _numbered(after.board)
    shifted = {n for n in old.keys() | new.keys() if old.get(n) != new.get(n)}
    board = after.board  # PCB-CLEARANCE's reach; a trace is its own neighbour, so a shifted net joins too
    reach = max(REACH_MM, board.class_clearance or 0.0, *(g for *_, g in board.diff_pairs),
                *(v for table in board.clearances.values() for v in table.values()))
    for items, grid in poured.layers.values():
        for c in items:
            if c.kind == "trace" and c.net in shifted:
                closure |= {items[j].net for j in grid.near(c.shape.box, reach) if items[j].kind in ("trace", "via")}
    for x, y in _inferred_pairs(before.board) | _inferred_pairs(after.board):
        if x in closure or y in closure:
            closure |= {x, y}
    closure.discard(None)

    def checks(full: gates.Layout, rules: Path | None) -> list[GateResult]:
        return [GLOBAL[g.id](full, rules) if g.id in full_ids else g
                for g in _route_checks(_within(full.board, closure), rules)]

    after_checks = checks(poured, after.rules)
    return Incremental("incremental", [], _new(checks(before.layout, before.rules), after_checks), {
        "checked_nets": sorted(closure), "unchecked_nets": sorted(names - closure),
        "refilled_pours": report["pours"], "dirty_box_by_layer_mm": report["dirty_box_by_layer_mm"],
        "local_gates": [g.id for g in after_checks if g.id not in full_ids], "full_gates": sorted(full_ids)})
