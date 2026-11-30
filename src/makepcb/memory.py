"""Append a handoff check result to a RAG-readable Markdown memory: ``makepcb-memory``."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .handoff import gate_report


def event_id(report: dict[str, Any]) -> str:
    stable = {key: value for key, value in report.items() if key != "captured_at"}
    return hashlib.sha256(
        json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


def render_event(report: dict[str, Any]) -> str:
    gates = ", ".join(
        f"{item['number']}={item['status']}" for item in report.get("gates", [])
    ) or "none"
    artifacts = report.get("artifacts", {})
    board = artifacts.get("board", {})
    schematic = artifacts.get("schematic", {})
    recorded_shas = report.get("recorded_shas", {})
    design = report.get("design_gates") or []
    blocked = report.get("blocked") or ["none"]
    pending = report.get("pending") or ["none"]
    marker = f"<!-- quality-gate-event: {event_id(report)} -->"
    qc_line = "- Design gates: " + (
        ", ".join(f"{gate['id']}={gate['status']}" for gate in design) or "none run"
    )
    finding_lines = "\n".join(
        f"- `{gate['id']}`: {len(gate['findings'])} finding(s), first: "
        f"{gate['findings'][0]['message']}"
        for gate in design
        if gate["findings"]
    ) or "- none"
    blocked_lines = "\n".join(f"- {item}" for item in blocked)
    pending_lines = "\n".join(f"- {item}" for item in pending)
    return f"""{marker}
## {report.get('captured_at', 'unknown')} — {report.get('status', 'UNKNOWN')}

- Project: `{report.get('project', 'unknown')}`
- Handoff: `{report.get('handoff', 'unknown')}`
- Gates: {gates}
- Board: `{board.get('path', 'unknown')}`
- Board SHA-256: `{board.get('sha256', 'unknown')}`
- Schematic: `{schematic.get('path', 'unknown')}`
- Schematic SHA-256: `{schematic.get('sha256', 'unknown')}`
- Recorded input SHA-256: `{recorded_shas.get('input schematic', 'unknown')}`
- Recorded board SHA-256: `{recorded_shas.get('current board', 'unknown')}`
{qc_line}

### Blocking evidence

{blocked_lines}

### Pending gates

{pending_lines}

### Failing design gates

{finding_lines}

"""


def append_event(path: Path, report: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    marker = f"<!-- quality-gate-event: {event_id(report)} -->"
    if marker in existing:
        return False
    separator = "\n" if existing and not existing.endswith("\n") else ""
    # ponytail: no cross-process lock; duplicate event IDs are harmless and
    # append mode avoids losing a concurrent checkpoint.
    with path.open("a", encoding="utf-8") as stream:
        stream.write(separator + render_event(report))
    return True


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="directory containing PCB_BUILD.md")
    parser.add_argument(
        "--memory",
        type=Path,
        default=None,
        help="Markdown file to append (default: docs/engineering-memory/quality-gates.md)",
    )
    parser.add_argument("--board", type=Path, default=None)
    parser.add_argument("--schematic", type=Path, default=None)
    parser.add_argument("--native", type=Path, default=None)
    parser.add_argument("--rules", type=Path, default=None)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)

    project = args.project.resolve()
    memory = args.memory or project / "docs/engineering-memory/quality-gates.md"
    if not memory.is_absolute():
        memory = project / memory
    report = gate_report(project, board=args.board, schematic=args.schematic,
                         native=args.native, rules=args.rules, offline=args.offline)
    if append_event(memory, report):
        print(f"memory appended: {memory}")
    else:
        print(f"memory unchanged: event {event_id(report)} already recorded")
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 1 if report["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
