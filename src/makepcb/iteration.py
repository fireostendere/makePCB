"""One edit proposal, not an acceptance. No native evidence or project handoff required."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from . import board_gates as gates
from .board_reader import Board
from .model import Finding, GateResult
from .pour_fill import refill

SCHEMA = "makepcb.edits.v1"
Box = tuple[float, float, float, float]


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

    def __post_init__(self) -> None:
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
        return gates.unrouted(self.layout, self.rules)

    @cached_property
    def _common(self) -> tuple[GateResult, ...]:
        return (gates.stub(self.layout), self.connectivity, gates.clearance(self.layout),
                gates.fab_limits(self.layout, self.rules))

    @cached_property
    def blockers(self) -> Counter[tuple[str, Finding]]:
        """Nine cleanup invariants. Keep multiplicity and coordinates, not formatted CLI text."""
        layout = self.layout
        checks = (*self._common, gates.vias(layout), gates.diffpair(layout), gates.refplane(layout),
                  gates.via_in_pad(layout.board, self.rules), gates.thermal(layout.board, self.rules))
        return Counter((g.id, finding) for g in checks for finding in g.findings)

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

    def document(self) -> dict[str, Any]:
        return {"schema": SCHEMA, "board": str(self.before.board.path),
                "source_sha256": self.before.board.source_sha256, "edits": self.edits}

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
    if args.candidate:
        from .diptrace import candidate
        digest = candidate(plan, args.candidate, args.diptrace_stdio)
        print(f"Candidate (not acceptance): {args.candidate} SHA-256 {digest}")
