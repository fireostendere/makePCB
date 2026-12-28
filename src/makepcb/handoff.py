"""Check a project's PCB_BUILD.md handoff: ``makepcb-handoff <project-dir>``.

Verifies what the prose handoff only claims:
  1. Gate table is parseable and monotonic (no PASS above a non-PASS gate).
  2. Recorded SHAs match the actual schematic/board files on disk.
  3. The file of the stage passes its design gates:
     --stage board (default): the PCB-* gates on the current board;
     --stage schematic: no board is required, the SCH-* gates on the schematic.
     A gate that FAILs blocks, and so does one that was NOT_RUN, such as the
     native ERC/DRC gate without the folder of a native run or SCH-RULES without
     the project's contract. ``--offline`` lets NOT_RUN gates through and says so;
     that result is not an acceptance. A gate on how the drawing reads ends in
     REMARK: listed, never a reason to block.

The handoff names the stage and its inputs on plain lines (CLI flags override them):
``Gate stage:``, ``Input schematic:``, ``Current board:``, ``Native evidence:`` (folder
of the native acceptance run) and ``Design rules:`` (JSON of the project:
contract for SCH-RULES, currents for PCB-WIDTH). Optional ``Original drawing:`` and
``Original drawing SHA-256:`` protect the schematic against graphical regressions.
``Firmware pin contract:`` and its SHA-256 lock a static firmware-to-pin review.

Exit code: 0 = consistent (pending handoff gates are reported, not fatal),
1 = BLOCKED (reasons listed). docs/QUALITY_GATES.md describes every design gate.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .drawing import preserve
from .model import GateResult
from easyeda_conv.xml_load import load_export
from .run import run_gates

OK_STATUSES = {"PASS"}
OPEN_STATUSES = {"PENDING", "TODO", "MANUAL", "PARTIAL"}
# The status cell is taken whole: "PASS*" or "FAIL (10 chains)" must block, not vanish.
GATE_ROW = re.compile(r"^\|\s*(\d+)\.\s*(.+?)\s*\|\s*(?:\*\*)?([^|]*?)(?:\*\*)?\s*\|")
SHA_LINE = re.compile(r"^(.*?) SHA-256:\s*`([0-9a-f]{64})`", re.MULTILINE)
# Plain "Label: value" lines naming what this handoff gates; CLI flags override them.
FIELD_LINE = re.compile(
    r"^(Gate stage|Input schematic|Current board|Native evidence|Design rules|Original drawing|Firmware pin contract):"
    r"[ \t]*`?([^`\n]*?)`?[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)
STAGES = ("board", "schematic")


def parse_handoff(text: str) -> tuple[dict[int, tuple[str, str]], dict[str, str]]:
    gates: dict[int, tuple[str, str]] = {}
    for line in text.splitlines():
        row = GATE_ROW.match(line)
        if row:
            number = int(row.group(1))
            if number in gates:
                raise ValueError(f"duplicate gate number {number} in PCB_BUILD.md")
            gates[number] = (row.group(2), row.group(3).upper())
    shas = {label.strip().casefold(): digest for label, digest in SHA_LINE.findall(text)}
    return gates, shas


def parse_fields(text: str) -> dict[str, str]:
    """Declared stage and file paths; template placeholders and `none` are ignored."""
    return {
        label.casefold(): value.strip()
        for label, value in FIELD_LINE.findall(text)
        if value.strip() and not value.strip().startswith("<") and value.strip() != "none"
    }


def check_order(gates: dict[int, tuple[str, str]]) -> list[str]:
    violations: list[str] = []
    first_open = None
    for number, (name, status) in sorted(gates.items()):
        label = f"gate {number} ({name})"
        if status in OK_STATUSES:
            if first_open is not None:
                violations.append(f"{label} is PASS while earlier {first_open}")
            continue
        if status == "FAIL":
            violations.append(f"{label} is FAIL")
        elif status not in OPEN_STATUSES:
            violations.append(f"{label}: unknown status '{status}'")
        if first_open is None:
            first_open = f"{label} is {status}"
    return violations


def resolve_unique(project: Path, pattern: str) -> Path | None:
    candidates = [
        item for item in project.glob(pattern)
        if not item.name.startswith("~") and not item.name.startswith(".")
    ]
    return candidates[0] if len(candidates) == 1 else None


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gate_reasons(
    results: list[GateResult], *, offline: bool
) -> tuple[list[str], list[str], list[str]]:
    """(blocked, pending, remarks) lines for the design gates of one file."""
    blocked: list[str] = []
    pending: list[str] = []
    remarks: list[str] = []
    for gate in results:
        if gate.status in ("FAIL", "REMARK"):
            (blocked if gate.status == "FAIL" else remarks).append(
                f"{gate.id} {gate.status}: {len(gate.findings)} finding(s), first: "
                f"{gate.findings[0].line()}")
        elif gate.status == "NOT_RUN":
            (pending if offline else blocked).append(f"{gate.id} NOT_RUN: {gate.note}")
    return blocked, pending, remarks


def gate_report(
    project: Path,
    *,
    stage: str | None = None,
    board: Path | None = None,
    schematic: Path | None = None,
    native: Path | None = None,
    preserve_drawing: Path | None = None,
    pin_contract: Path | None = None,
    rules: Path | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """The same report the CLI prints with ``--json``."""
    argv = [str(project), "--json"] + (["--offline"] if offline else [])
    for flag, value in (("--stage", stage), ("--board", board), ("--schematic", schematic),
                        ("--native", native), ("--rules", rules), ("--preserve-drawing", preserve_drawing),
                        ("--pin-contract", pin_contract)):
        if value:
            argv += [flag, str(value)]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        main(argv)
    report: dict[str, Any] = json.loads(output.getvalue())
    return report


def _input(project: Path, shas: dict[str, str], path: Path | None, role: str, label: str,
           pattern: str, blocked: list[str]) -> Path | None:
    """The stage's file, checked against the SHA the handoff records for it."""
    path = path or resolve_unique(project, pattern)
    if path is not None and not path.is_absolute():
        path = project / path
    recorded = shas.get(label)
    if path is None:
        blocked.append(f"cannot verify {label} SHA (no unique {pattern})")
    elif not path.is_file():
        blocked.append(f"{label} not found: {path}")
        return None
    elif recorded is None:
        blocked.append(f"cannot verify {label} SHA (PCB_BUILD.md has no record)")
    elif sha256_of(path) != recorded:
        blocked.append(f"{role} SHA stale: {path.name} does not match PCB_BUILD.md record")
    return path


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path, help="directory containing PCB_BUILD.md")
    parser.add_argument("--board", type=Path, default=None, help="explicit board file override")
    parser.add_argument(
        "--schematic", type=Path, default=None, help="explicit schematic file override"
    )
    parser.add_argument(
        "--stage",
        choices=STAGES,
        default=None,
        help="schematic: no board required, gate the schematic with the SCH-* gates "
        "(default: the handoff's 'Gate stage:' line, else board)",
    )
    parser.add_argument("--pin-contract", type=Path,
                        help="firmware pin contract; requires its SHA-256 in PCB_BUILD.md")
    parser.add_argument("--preserve-drawing", type=Path,
                        help="original schematic; requires its SHA-256 in PCB_BUILD.md")
    parser.add_argument("--native", type=Path, default=None,
                        help="folder of the native acceptance run of the stage's file "
                        "(default: the handoff's 'Native evidence:' line)")
    parser.add_argument("--rules", type=Path, default=None,
                        help="JSON of the project: contract for SCH-RULES, "
                        "net currents for PCB-WIDTH "
                        "(default: the handoff's 'Design rules:' line)")
    parser.add_argument("--offline", action="store_true",
                        help="let NOT_RUN gates through; the result is then not an acceptance")
    for datum in ("x", "y"):
        parser.add_argument(f"--centerline-{datum}", default="",
                            help="ignored: kept so that older commands still run")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    args = parser.parse_args(argv)

    project = args.project.resolve()
    handoff = project / "PCB_BUILD.md"
    blocked: list[str] = []
    if not handoff.is_file():
        if args.json:
            print(json.dumps({
                "schema": "diptrace-engineering-memory/v1",
                "captured_at": datetime.now(UTC).isoformat(),
                "project": str(project),
                "status": "BLOCKED",
                "blocked": [f"no PCB_BUILD.md in {project}"],
            }, ensure_ascii=False, indent=2, sort_keys=True))
            return 1
        print(f"BLOCKED: no PCB_BUILD.md in {project}")
        return 1
    text = handoff.read_text(encoding="utf-8")
    try:
        gates, shas = parse_handoff(text)
    except ValueError as error:
        blocked.append(str(error))
        gates, shas = {}, {}
    fields = parse_fields(text)
    stage = args.stage or fields.get("gate stage", "board").casefold()
    if stage not in STAGES:
        blocked.append(f"unknown Gate stage '{stage}' (expected one of {', '.join(STAGES)})")
        stage = "board"

    def declared(flag: Path | None, label: str) -> Path | None:
        path = flag or (Path(fields[label]) if label in fields else None)
        return path if path is None or path.is_absolute() else project / path

    if not gates and not blocked:
        blocked.append("PCB_BUILD.md has no parseable gate table rows")
    blocked += check_order(gates)

    board = None
    if stage == "board":
        board = _input(project, shas, declared(args.board, "current board"), "board",
                       "current board", "*-pcb.dipxml", blocked)
    schematic = _input(project, shas, declared(args.schematic, "input schematic"), "schematic",
                       "input schematic", "*.dchxml", blocked)

    original = declared(args.preserve_drawing, "original drawing")
    if original is not None:
        original = _input(project, shas, original, "original drawing", "original drawing",
                          "*.dchxml", blocked)
    elif "original drawing" in shas:
        blocked.append("Original drawing SHA-256 recorded without an Original drawing path")
    label = "firmware pin contract"
    contract = declared(args.pin_contract, label)
    if contract is not None:
        if (not contract.resolve().is_relative_to(project) or not contract.is_file()
                or contract.stat().st_size > 1024 * 1024 or contract.is_symlink()):
            blocked.append("firmware pin contract missing, indirect, too large or outside project")
            contract = None
        elif (sum(k.strip().casefold() == label for k, _ in SHA_LINE.findall(text)) != 1
              or sum(k.casefold() == label for k, _ in FIELD_LINE.findall(text)) > 1
              or sha256_of(contract) != shas.get(label)):
            blocked.append("firmware pin contract SHA stale, missing or ambiguous")
            contract = None
    elif label in shas:
        blocked.append("firmware pin contract SHA recorded without a path")
    target = board if stage == "board" else schematic
    results: list[GateResult] = []
    pending_gates: list[str] = []
    remarks: list[str] = []
    if target is not None:
        try:
            # A board is judged against the stage's schematic as well (PCB-NETLIST).
            results = run_gates(target, native=declared(args.native, "native evidence"),
                                rules=declared(args.rules, "design rules"),
                                schematic=schematic if stage == "board" else None,
                                preserve_drawing=original if stage == "schematic" else None,
                                pin_contract=contract)
            if original and schematic and stage == "board":
                results.append(preserve(load_export(schematic), original))
        except (OSError, ValueError) as error:
            blocked.append(f"design gates cannot read {target.name}: {error}")
        found, pending_gates, remarks = gate_reasons(results, offline=args.offline)
        blocked += found

    pending = [
        f"gate {number} ({name})"
        for number, (name, status) in sorted(gates.items())
        if status in OPEN_STATUSES | {"FAIL"}
    ] + pending_gates
    if args.json:
        artifacts = {role: {"path": str(path), "sha256": sha256_of(path)}
                     for role, path in (("board", board), ("schematic", schematic),
                                        ("original drawing", original), ("firmware pin contract", contract))
                     if path is not None}
        print(json.dumps({
            "schema": "diptrace-engineering-memory/v1",
            "captured_at": datetime.now(UTC).isoformat(),
            "project": str(project),
            "handoff": str(handoff),
            "stage": stage,
            "status": "BLOCKED" if blocked else "CONSISTENT",
            "offline": args.offline,
            "gates": [
                {"number": number, "name": name, "status": status}
                for number, (name, status) in sorted(gates.items())
            ],
            "recorded_shas": shas,
            "artifacts": artifacts,
            "design_gates": [gate.to_dict() for gate in results],
            "blocked": blocked,
            "pending": pending,
            "remarks": remarks,
        }, ensure_ascii=False, indent=2, sort_keys=True))
        return 1 if blocked else 0
    for gate in results:
        print(gate.line())
    if blocked:
        print("BLOCKED:")
        for item in blocked:
            print(f"  - {item}")
        if results and target is not None:
            print(f"All findings: makepcb {target}")
        return 1
    print(f"PASS: handoff consistent, {stage} gates passed")
    if remarks:
        print(f"Remarks on the drawing ({len(remarks)} gates, not blocking): "
              + ", ".join(item.split(",")[0] for item in remarks))
    if args.offline and pending_gates:
        print("OFFLINE: " + "; ".join(pending_gates) + " -- this is not an acceptance")
    if pending:
        print("Pending: " + "; ".join(pending))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
