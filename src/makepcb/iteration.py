"""One edit proposal, not an acceptance. No native evidence or project handoff required."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import board_gates as gates
from easyeda_conv.board_reader import Board
from .mains import mains, mark, of
from .model import Finding, GateResult
from .pour_fill import refill
from easyeda_conv.xml_load import read_bytes

if TYPE_CHECKING:
    from .evidence import Evidence

SCHEMA = "makepcb.edits.v1"
Box = tuple[float, float, float, float]


def rules_digest(rules: Path | None) -> str | None:
    """Do not silently fall back to default rules if an explicit input disappeared."""
    if rules is None:
        return None
    data = read_bytes(rules)
    if not isinstance(json.loads(data.decode("utf-8")), dict):
        raise ValueError("expected a rules JSON object")
    return hashlib.sha256(data).hexdigest()


def proposal_digest(source: str, policy: str, rules: str | None, edits: list, review: dict | None) -> str:
    """Integrity check against accidental changes, not a signature or a CAD acceptance."""
    def canonical(value: Any) -> Any:
        # MCP hosts using JSON.stringify round-trip 15.0 as 15 (and -0.0 as 0).
        # Do not round non-integral coordinates or conflate booleans with numbers.
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, (list, tuple)):
            return [canonical(v) for v in value]
        if isinstance(value, dict):
            return {k: canonical(v) for k, v in value.items()}
        return value

    payload = json.dumps(canonical([source, policy, rules, edits, review]), sort_keys=True, separators=(",", ":"),
                         allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def parse_box(value: str) -> Box:
    x0, y0, x1, y1 = map(float, value.split(","))
    if not all(map(math.isfinite, (x0, y0, x1, y1))) or not (x0 < x1 and y0 < y1):
        raise ValueError("expected a non-empty window x0,y0,x1,y1 in mm")
    return x0, y0, x1, y1


@dataclass
class Snapshot:
    """One board revision. Refill once, sharing results only within this revision."""
    board: Board
    rules: Path | None = None
    rules_sha256: str | None = field(init=False)
    _pad_pieces: list[int] = field(default_factory=list, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.rules_sha256 = rules_digest(self.rules)
        self.board = mark(self.board, self.rules)
        unknown = self.board.stats.get("pad_shapes_as_rectangle", {})
        if unknown:
            raise ValueError(f"cannot plan edits with incomplete pad geometry: {unknown}")

    @cached_property
    def layout(self) -> gates.Layout:
        copper = refill(self.board)
        copper.stats = dict(copper.stats, pour_fill="computed: asked for")
        return gates.Layout(copper)

    @cached_property
    def connectivity(self) -> GateResult:
        return gates.unrouted(self.layout, self.rules, pad_pieces=self._pad_pieces)

    @cached_property
    def pad_partition(self) -> dict[tuple, int]:
        """Stable physical pad keys even after newly inserted or deleted vias."""
        _ = self.connectivity
        return {(p.net, p.owner, p.number, p.at, p.layers): self._pad_pieces[i]
                for i, p in enumerate(self.layout.board.pads) if p.net and p.part}

    @cached_property
    def _common(self) -> tuple[GateResult, ...]:
        return (gates.stub(self.layout), self.connectivity, gates.clearance(self.layout),
                gates.fab_limits(self.layout, self.rules))

    @cached_property
    def checks(self) -> tuple[GateResult, ...]:
        layout = self.layout
        return (*self._common, gates.vias(layout), gates.diffpair(layout), gates.refplane(layout, self.rules),
                gates.via_in_pad(layout.board, self.rules), gates.thermal(layout.board, self.rules))

    @cached_property
    def blockers(self) -> Counter[tuple[str, Finding]]:
        """Nine cleanup invariants. Keep multiplicity and coordinates, not formatted CLI text."""
        return Counter((g.id, finding) for g in self.checks for finding in g.findings)

    @cached_property
    def route_checks(self) -> tuple[GateResult, ...]:
        return (*self.checks, gates.width(self.layout, self.rules), gates.fab(self.layout.board), *([mains(self.layout.board)] if of(self.board) else []))

    @cached_property
    def workmanship(self) -> dict[str, tuple[str, int]]:
        layout = self.layout
        checks = (gates.angles(layout), gates.jogs(layout), gates.pad_entry(layout),
                  gates.via_joint(layout), gates.appendix(layout), *self._common)
        return {g.id: (g.status, len(g.findings)) for g in checks}

    @property
    def score(self) -> int:
        return sum(count for _, count in self.workmanship.values())


@dataclass
class Plan:
    """The ordered edits for a CAD adapter and the two endpoints of the preview."""
    before: Snapshot
    after: Snapshot
    edits: list[dict[str, Any]]
    review: dict[str, Any] | None = None
    _digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._digest = self._proposal_digest()

    def _proposal_digest(self) -> str:
        board = self.before.board
        return proposal_digest(board.source_sha256, board.routing_policy_sha256,
                               self.before.rules_sha256, self.edits, self.review)

    def verify_inputs(self) -> None:
        if self.before.rules_sha256 != rules_digest(self.before.rules):
            raise ValueError("external rules changed after planning")
        if self._digest != self._proposal_digest():
            raise ValueError("proposal changed after planning")

    @property
    def rejected(self) -> bool:
        return bool(self.review and self.review["rejected"])

    def document(self) -> dict[str, Any]:
        self.verify_inputs()
        doc = {"schema": SCHEMA, "board": str(self.before.board.path),
               "source_sha256": self.before.board.source_sha256, "edits": self.edits,
               "routing_policy_sha256": self.before.board.routing_policy_sha256,
               "rules_sha256": self.before.rules_sha256, "proposal_sha256": self._digest}
        if self.review is not None:
            doc["review"] = self.review
        return doc

    def evidence(self, outcome: str, rules_before: dict[str, str | None], **scope: Any) -> Evidence:
        """The versioned evidence envelope around this plan (evidence.envelope: nets, box, output, required)."""
        from .evidence import envelope  # evidence imports this module
        return envelope(self, outcome, rules_before, **scope)

    def preview(self) -> dict[str, Any]:
        return {"plan": self.document(), "source_sha256": self.before.board.source_sha256,
                "acceptance": False, "before": self.before.workmanship, "after": self.after.workmanship}

    def write(self, out: Path, description: str) -> None:
        if out.exists() and out.samefile(self.before.board.path):
            raise ValueError("edits must not overwrite the board")
        out.write_text(json.dumps(self.document(), indent=1), encoding="utf-8")
        print(f"{description} -> {out}")
        for gate, (status, count) in self.before.workmanship.items():
            new_status, new_count = self.after.workmanship[gate]
            print(f"  {gate:15s} {status:6s} {count:4d} -> {new_status:6s} {new_count:4d}")

def output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", type=Path, required=True, help=f"the edits, JSON ({SCHEMA})")
    parser.add_argument("--candidate", type=Path, help="also create a new DipTrace .dipxml on a private copy")
    parser.add_argument("--rule-deck", nargs="+", type=_rule_file, metavar="PATH",
                        help="the author's rule files (.kicad_dru, .kicad_pro, exclusions, ...): hashed now, before "
                        "planning, and an <out>.evidence.json envelope written beside the plan")
    parser.add_argument("--diptrace-stdio", nargs=argparse.REMAINDER,
                        help="DipTrace MCP command and arguments, last option (default diptrace-mcp)")


def emit(plan: Plan, args: argparse.Namespace, description: str) -> None:
    if args.diptrace_stdio is not None and (not args.diptrace_stdio or not args.candidate):
        raise ValueError("--diptrace-stdio requires --candidate and a command")
    if args.candidate and (args.candidate.exists() or args.candidate.resolve() == args.out.resolve()):
        raise ValueError("--candidate must be a new file separate from --out")
    if args.out.exists() and any(p and args.out.samefile(p) for p in (args.rules, getattr(args, "frozen", None))):
        raise ValueError("--out must not overwrite an input")
    plan.write(args.out, description)
    if plan.rejected:
        _evidence(plan, args, None)
        first = plan.review["issues"][0]
        raise ValueError(f"route rejected; no edits or candidate: {first['gate']} "
                         f"{', '.join(first['objects'])}: {first['message']}")
    if args.candidate:
        from .diptrace import candidate
        digest = candidate(plan, args.candidate, args.diptrace_stdio)
        print(f"Candidate (not acceptance): {args.candidate} SHA-256 {digest}")
    _evidence(plan, args, args.candidate)


def _rule_file(text: str) -> tuple[str, str | None]:
    """One rule file and its hash, taken as the arguments are read: before planning starts."""
    from .evidence import rule_deck  # evidence imports this module
    return next(iter(rule_deck([Path(text)]).items()))


def _evidence(plan: Plan, args: argparse.Namespace, output: Path | None) -> None:
    """``--rule-deck``: the envelope beside the plan. The allowed edit scope is the one asked for: the
    named nets, else every net, within --box when one is given."""
    if args.rule_deck is None:
        return
    board = plan.before.board
    named = getattr(args, "nets", None) or getattr(args, "prune_nets", None)
    nets = named.split(",") if named else {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
    ev = plan.evidence("candidate", dict(args.rule_deck), nets=nets, box=getattr(args, "box", None), output=output)
    path = args.out.with_name(args.out.name + ".evidence.json")
    path.write_text(ev.to_json(), encoding="utf-8")
    print(f"Evidence (not acceptance): {path}")
