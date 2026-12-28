"""Versioned evidence envelope around one Plan: hashes, checks, connectivity and untouched copper.

A record to verify, not an acceptance. Verification is fail-closed: missing evidence is a refusal,
NOT_RUN or zero evaluated objects is never a PASS. Native DRC is a separate step whose result is
stored in ``native_drc``; it must have run on the original author rule deck.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from easyeda_conv.board_reader import Board, read_board
from easyeda_conv.geom import Box, box_gap
from .impact import _copper, _partitions
from .iteration import Plan, Snapshot

SCHEMA = "makepcb.evidence.v1"
OUTCOMES = ("candidate", "partial", "generated", "rejected", "timeout", "verified")
EDITABLE = {"trace", "arc", "via"}
Partition = dict[str, list[list[str]]]


def file_sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def rule_deck(files: Iterable[Path]) -> dict[str, str | None]:
    """Author rule deck and dependencies (.kicad_pro, .kicad_dru, exclusions, ...); a missing file is None."""
    return {str(path): file_sha256(path) for path in files}


@dataclass
class Check:
    id: str
    state: str  # PASS / FAIL / NOT_RUN
    reason: str = ""
    evaluated: int | None = None  # objects the check looked at; None = not reported
    required: int | None = None   # objects it had to look at; None = not reported


@dataclass
class Evidence:
    outcome: str
    input_sha256: str | None
    candidate_sha256: str | None
    output_sha256: str | None
    rules_before: dict[str, str | None]
    rules_after: dict[str, str | None]
    checks: list[Check]
    required_checks: list[str]
    partition_before: Partition
    partition_after: Partition
    untouched_before: str | None
    untouched_after: str | None
    native_drc: dict[str, Any] | None = None  # GateResult.to_dict() of the separate native DRC step
    schema: str = SCHEMA

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1, sort_keys=True, allow_nan=False)

    @classmethod
    def from_json(cls, text: str) -> Evidence:
        data = json.loads(text)
        try:
            return cls(**dict(data, checks=[Check(**c) for c in data["checks"]]))
        except (KeyError, TypeError) as exc:
            raise ValueError(f"not an evidence envelope: {exc}") from exc


def untouched_digest(board: Board, nets: Iterable[str], box: Box | None) -> str:
    """Everything outside the allowed edit scope: copper, holes, keepouts, mask and the routing policy.

    Pour fills are left out: they are derived from the copper and belong to the verification scope;
    pour definitions are part of the routing policy.
    """
    nets = set(nets)
    kept = sorted(repr(c) for c in _copper(board).elements()
                  # A via's drill carries no part identity: it is editable with its via.
                  if not ((c.kind in EDITABLE or c.kind == "hole" and not c.identity)
                          and c.net in nets and (box is None or box_gap(c.shape.box, box) <= 0)))
    payload = json.dumps([board.routing_policy_sha256, repr(board.mask_openings), kept])
    return hashlib.sha256(payload.encode()).hexdigest()


def partition(snapshot: Snapshot) -> Partition:
    """Net -> groups of component pads joined by copper, after a full refill (planes included)."""
    return {net: [list(group) for group in groups]
            for net, groups in _partitions(snapshot.board, None, snapshot.rules).items()}


def checks(snapshot: Snapshot, joined: Partition) -> list[Check]:
    # A gate reports its coverage as numbers "evaluated" and "required"; one that does not stays None
    # and is refused, never guessed. PCB-UNROUTED is cross-checked against the independent partition.
    nets = sum(1 for groups in joined.values() if sum(map(len, groups)) > 1)
    return [Check(g.id, g.status, g.note,
                  *((g.numbers.get("nets"), nets) if g.id == "PCB-UNROUTED"
                    else (g.numbers.get("evaluated"), g.numbers.get("required"))))
            for g in snapshot.route_checks]


def envelope(plan: Plan, outcome: str, rules_before: dict[str, str | None], *, nets: Iterable[str] = (),
             box: Box | None = None, output: Path | None = None,
             required: Iterable[str] | None = None) -> Evidence:
    """``rules_before``: ``rule_deck(...)`` taken when planning started; rehashed here as the after state.

    ``nets``/``box``: the allowed edit scope. ``output``: the written board; without it there is no output.
    """
    if outcome not in OUTCOMES or outcome == "verified":
        raise ValueError(f"outcome must be one of {OUTCOMES[:-1]}; verified is earned by verify()")
    candidate = plan.document()["proposal_sha256"]  # also rechecks the rules JSON and the proposal
    after = plan.after if output is None else Snapshot(read_board(output), plan.after.rules)
    before_deck = dict(rules_before, **{"routing policy": plan.before.board.routing_policy_sha256})
    after_deck = dict(rule_deck(map(Path, rules_before)), **{"routing policy": after.board.routing_policy_sha256})
    if plan.before.rules is not None:
        before_deck[str(plan.before.rules)] = plan.before.rules_sha256
        after_deck[str(plan.before.rules)] = file_sha256(plan.before.rules)
    nets = sorted(nets)
    joined_before, joined_after = partition(plan.before), partition(after)
    return Evidence(
        outcome="rejected" if plan.rejected else outcome, input_sha256=plan.before.board.source_sha256,
        candidate_sha256=candidate, output_sha256=after.board.source_sha256 if output else None,
        rules_before=before_deck, rules_after=after_deck, checks=checks(after, joined_after),
        required_checks=[g.id for g in after.route_checks] if required is None else list(required),
        partition_before=joined_before, partition_after=joined_after,
        untouched_before=untouched_digest(plan.before.board, nets, box),
        untouched_after=untouched_digest(after.board, nets, box))


def lost_connections(before: Partition, after: Partition) -> list[str]:
    """Every pad group joined before must lie wholly inside one group after."""
    where = {(net, pad): i for net, groups in after.items() for i, group in enumerate(groups) for pad in group}
    lost = []
    for net, groups in before.items():
        for group in groups:
            pieces = {where.get((net, pad)) for pad in group}
            if None in pieces or len(pieces) != 1:
                lost.append(f"{net}: {', '.join(group)} no longer joined")
    return lost


def verify(ev: Evidence) -> list[str]:
    """Reasons to refuse; an empty list means verified."""
    if ev.schema != SCHEMA:
        return [f"unknown evidence schema {ev.schema!r}"]
    failures = []
    if ev.outcome not in ("candidate", "verified"):
        failures.append(f"outcome {ev.outcome!r} cannot be verified")
    for name in ("input_sha256", "candidate_sha256", "output_sha256", "untouched_before", "untouched_after"):
        if not getattr(ev, name):
            failures.append(f"{name} missing")
    if not ev.rules_before or not all(ev.rules_before.values()) or not all(ev.rules_after.values()):
        failures.append("rule deck hash missing")
    changed = sorted(k for k in ev.rules_before.keys() | ev.rules_after.keys()
                     if ev.rules_before.get(k) != ev.rules_after.get(k))
    if changed:
        failures.append(f"rule deck changed: {', '.join(changed)}")
    if ev.untouched_before != ev.untouched_after:
        failures.append("copper or policy outside the allowed edit scope changed")
    if not ev.required_checks:
        failures.append("no required checks")
    by_id = {c.id: c for c in ev.checks}
    for name in ev.required_checks:
        check = by_id.get(name)
        if check is None:
            failures.append(f"{name}: required check absent")
        elif check.state != "PASS":
            failures.append(f"{name}: {check.state} {check.reason}".rstrip())
        elif not check.evaluated:
            failures.append(f"{name}: PASS on zero or unreported evaluated objects")
        elif check.required is None or check.evaluated < check.required:
            failures.append(f"{name}: coverage {check.evaluated}/{check.required}")
    failures += lost_connections(ev.partition_before, ev.partition_after)
    if ev.native_drc is not None:
        hashes = ev.native_drc.get("numbers", {}).get("rules_sha256")
        if not isinstance(hashes, dict) or not hashes or not set(hashes.values()) <= set(ev.rules_before.values()):
            failures.append("native DRC did not run on the original rule deck")
        if ev.native_drc.get("status") != "PASS":
            failures.append(f"native DRC {ev.native_drc.get('status')} {ev.native_drc.get('note', '')}".rstrip())
    return failures


def verified(ev: Evidence) -> Evidence:
    failures = verify(ev)
    if failures:
        raise ValueError("evidence refused: " + "; ".join(failures))
    return replace(ev, outcome="verified")
