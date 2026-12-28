"""Run every gate of a file's kind and print or return the results.

    makepcb <design or netlist> [--adapter <name>] [--native <folder>] [--rules <file.json>]
            [--schematic <file.dchxml>] [--preserve-drawing <original.dchxml>]
            [--pin-contract <pins.json>] [--presentation-of <original.dchxml>]
            [--refill] [--json] [--offline]

A gate either blocks or remarks. A blocking gate looks for what can stop the circuit or
the board from working; its finding is a FAIL. A remarking gate looks at how the drawing
reads; its finding is a REMARK, printed and counted but never a reason to stop.

Exit 0 only when no gate FAILs and none is NOT_RUN. ``--offline`` lets NOT_RUN pass,
and the output says so: an offline pass is not an acceptance. Exit 1 when a gate stops
the file, 2 when the file cannot be read at all.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from importlib.metadata import entry_points

from easyeda_conv import easyeda_pro

from . import altium, easyeda, interchange, kicad
from .drawing import preserve
from .pin_contract import check_pins
from .presentation import check_presentation
from easyeda_conv.xml_load import diptrace_export, parse_xml, read_bytes
from easyeda_conv.board_reader import read_board
from .board_gates import run_board_gates
from .model import GateResult
from easyeda_conv.schematic_reader import read_schematic
from .schematic_gates import NATIVE_COPIES, run_schematic_gates


def _design_bytes(path: Path) -> bytes:
    data = read_bytes(path)
    if data.startswith(b"\x07DTSCHEM"):
        raise ValueError("native DipTrace schematic; export as DipTrace XML before running makePCB")
    return data


def run_gates(
    path: Path, *, native: Path | None = None, rules: Path | None = None,
    schematic: Path | None = None, adapter: str = "auto", refill: bool = False,
    preserve_drawing: Path | None = None, pin_contract: Path | None = None, document: str | None = None,
    presentation: Path | None = None,
) -> list[GateResult]:
    """All gates for one export; the kind comes from the file, not from its name.
    ``schematic`` is the board's own schematic for PCB-NETLIST, or a reference schematic
    for a presentation-only edit (SCH-IDENTITY). ``refill``: judge freshly
    poured copper, not the fill saved in the file (a DipTrace board's pours computed by
    makePCB, a KiCad board's zones refilled by KiCad's DRC). ``presentation``: the original
    of a presentation-only edit (SCH-PRESENTATION and its review remarks)."""
    if preserve_drawing is not None or pin_contract is not None or presentation is not None:
        if adapter != "auto":
            raise ValueError("--preserve-drawing, --pin-contract and --presentation-of require DipTrace XML "
                             "auto-detection")
        data = _design_bytes(path)
        export = diptrace_export(path, data, parse_xml(data))
        kind = export.root.get("Type")
        if kind == "DipTrace-PCB" and pin_contract is not None and preserve_drawing is None and presentation is None:
            if schematic is None:
                raise ValueError("--pin-contract on a board also requires --schematic")
            board = read_board(path, export=export)
            data = _design_bytes(schematic)
            other = diptrace_export(schematic, data, parse_xml(data))
            if other.root.get("Type") != "DipTrace-Schematic":
                raise ValueError("--pin-contract requires a DipTrace schematic export")
            fw = check_pins(pin_contract, read_schematic(schematic, export=other), other, board)
            return [*fw, *run_board_gates(board, native, rules, schematic, refill)]
        if kind != "DipTrace-Schematic":
            raise ValueError("expected a DipTrace schematic export")
        sch = read_schematic(path, export=export)
        guards = []
        if preserve_drawing is not None:
            copies = [native / name for name in NATIVE_COPIES if (native / name).is_file()] if native else []
            guards.append(preserve(export, preserve_drawing, copies))
        if pin_contract is not None:
            guards.extend(check_pins(pin_contract, sch, export))
        if presentation is not None:
            guards.extend(check_presentation(presentation, path))
        return [*guards, *run_schematic_gates(sch, native, rules, schematic)]
    options = dict(native=native, rules=rules, schematic=schematic)
    if adapter not in ("auto", "board-import", "netlist"):
        matches = list(entry_points(group="makepcb.adapters", name=adapter))
        if len(matches) != 1:
            raise ValueError(f"expected one installed adapter named {adapter!r}, found {len(matches)}")
        results = matches[0].load()(path, **options)
        if not isinstance(results, list) or not results or not all(isinstance(g, GateResult) for g in results):
            raise ValueError(f"adapter {adapter!r} must return a nonempty list of GateResult")
        return results
    ext = path.suffix.lower()
    if adapter == "auto" and ext == ".schdoc":
        if any(options.values()):
            raise ValueError("single-sheet Altium review does not accept sidecars")
        return altium.sheet(path)
    if adapter == "auto" and easyeda_pro.is_project(path):  # read here; --adapter board-import still goes through KiCad
        path, document = easyeda_pro._named(path, document)
        if native:
            raise ValueError("an EasyEDA Pro project has no DipTrace native evidence")
        # one file holds the sheets and the boards: the board is checked against its own sheets
        project = easyeda_pro.load(path)
        sheets = easyeda_pro.read_schematic(path, name=document) if project.sheets else None
        results = run_schematic_gates(sheets, None, rules) if sheets is not None else []
        if project.boards:
            board = easyeda_pro.read_board(path, name=document)
            results += run_board_gates(board, None, rules, schematic or sheets, refill)
        if not results:
            raise ValueError("the project holds no sheet and no board")
        return results
    board_import = adapter == "board-import" or (adapter == "auto" and ext in
                   (".pcbdoc", ".brd", ".cspcbdoc", ".cmpcbdoc"))
    if board_import or (adapter == "auto" and ext in (".kicad_sch", ".kicad_pcb")):
        if native or ((rules or schematic) and ext == ".kicad_sch"):
            raise ValueError("KiCad boards support routing rules and a reference schematic")
        if board_import:
            return kicad.imported(path, rules, schematic, refill)
        return kicad.board_checks(path, rules, schematic, refill) if ext == ".kicad_pcb" else kicad.native(path)
    data = _design_bytes(path)
    if adapter == "auto" and ext == ".json" and data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"{"):
        payload = json.loads(data)
        head = payload.get("head") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and ("schematics" in payload or
                (isinstance(head, dict) and str(head.get("docType")) == "1")):
            if any(options.values()):
                raise ValueError("EasyEDA schematic review does not accept sidecars")
            return easyeda.schematic(payload)
        if isinstance(payload, dict) and "shape" in payload and "head" in payload:
            if native:
                raise ValueError("board import does not read DipTrace native evidence")
            return kicad.imported(path, rules, schematic, refill)
    xml = data.lstrip().startswith((b"<", b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf<", b"\x00<"))
    root = parse_xml(data) if xml else None
    if adapter == "netlist" or root is None or root.tag == "export":
        if native is not None or rules is not None:
            raise ValueError("netlist inputs support --schematic for reference connectivity comparison")
        design = interchange.from_kicad(root) if root is not None else interchange.decode(data)
        reference = interchange.decode(read_bytes(schematic)) if schematic is not None else None
        return interchange.check(design, reference)
    export = diptrace_export(path, data, root)
    kind = root.get("Type", "")
    if kind == "DipTrace-Schematic":
        return run_schematic_gates(read_schematic(path, export=export), native, rules, schematic)
    if kind == "DipTrace-PCB":
        return run_board_gates(read_board(path, export=export), native, rules, schematic, refill)
    raise ValueError(f"{path} is a {kind!r} export; the gates read schematics and boards")


def blocking(results: list[GateResult], *, offline: bool = False) -> list[GateResult]:
    """The gates that stop a stage: every FAIL, and every NOT_RUN unless offline."""
    stop = {"FAIL"} if offline else {"FAIL", "NOT_RUN"}
    return [gate for gate in results if gate.status in stop]


def report(results: list[GateResult], source: str, offline: bool = False) -> dict:
    return {"file": source, "verdict": "FAIL" if blocking(results, offline=offline) else "PASS",
            "offline": offline, "not_run": [g.id for g in results if g.status == "NOT_RUN"],
            "gates": [g.to_dict() for g in results]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path, help="CAD design, board export or portable netlist")
    parser.add_argument("--adapter", default="auto", help="auto, netlist, board-import or installed adapter name")
    parser.add_argument("--native", type=Path, help="folder of a native acceptance run")
    parser.add_argument("--rules", type=Path,
                        help="JSON of the project: the 'schematic' contract for SCH-RULES, "
                        "the 'nets' currents for PCB-WIDTH")
    parser.add_argument("--schematic", type=Path,
                        help="board's schematic, original DipTrace schematic for SCH-IDENTITY, "
                        "or reference netlist")
    parser.add_argument("--pin-contract", type=Path,
                        help="check pinned C header GPIO declarations against DipTrace XML terminals")
    parser.add_argument("--preserve-drawing", type=Path,
                        help="protect the original DipTrace symbols, wires and junctions against loss")
    parser.add_argument("--presentation-of", type=Path, metavar="ORIGINAL",
                        help="original DipTrace schematic of a presentation-only edit: the circuit must "
                        "stay the same; frames and descriptions are listed for a human review")
    parser.add_argument("--refill", action="store_true",
                        help="judge freshly poured copper, not the fill saved in the file "
                        "(computed anyway for a DipTrace board whose saved fill is missing or stale)")
    parser.add_argument("--document", help="the board to check when an EasyEDA Pro project holds several "
                                           "(the same as project.eprj#NAME)")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--offline", action="store_true",
                        help="let NOT_RUN gates pass; the result is then not an acceptance")
    args = parser.parse_args(argv)
    try:
        results = run_gates(args.file, native=args.native, rules=args.rules,
                            schematic=args.schematic, adapter=args.adapter, refill=args.refill,
                            preserve_drawing=args.preserve_drawing, pin_contract=args.pin_contract,
                            document=args.document, presentation=args.presentation_of)
    except (OSError, ValueError) as error:
        print(f"ERROR: {args.file}: {error}", file=sys.stderr)
        return 2
    stopped = blocking(results, offline=args.offline)
    skipped = [gate.id for gate in results if gate.status == "NOT_RUN"]
    verdict = "FAIL" if stopped else "PASS"
    if args.json:
        print(json.dumps(report(results, str(args.file), args.offline), ensure_ascii=False, indent=1))
        return 1 if stopped else 0
    for gate in results:
        print(gate.line())
    for gate in results:
        for finding in gate.findings:
            print(f"{gate.id}: {finding.line()}")
    print(f"{verdict}: {len(results)} gates, "
          f"{sum(g.status == 'FAIL' for g in results)} failed, "
          f"{sum(g.status == 'REMARK' for g in results)} with remarks, {len(skipped)} not run")
    if args.offline and skipped:
        print(f"OFFLINE: {', '.join(skipped)} not run and let through; "
              "this is not an acceptance of the file")
    return 1 if stopped else 0
