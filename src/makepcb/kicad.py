"""Run KiCad's installed ERC or DRC against the original project file."""

import json
import os
import sys
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from . import interchange, routing
from easyeda_conv.xml_load import read_bytes
from .model import Finding, GateResult, not_run


def native(path: Path, refill: bool = False) -> list[GateResult]:
    """`refill`: KiCad refills every zone before its DRC (kicad-cli 9), as it would for the fab."""
    board = path.suffix.lower() == ".kicad_pcb"
    kind, action = ("pcb", "drc") if board else ("sch", "erc")
    gate = GateResult("KICAD-" + action.upper(), "KiCad native error-level design checks")
    with TemporaryDirectory() as folder:
        report = Path(folder) / "report.json"
        try:
            proc = subprocess.run(["kicad-cli", kind, action, "--severity-error", "--units", "mm",
                                   "--format", "json", "--exit-code-violations", "-o", str(report),
                                   *(["--refill-zones"] if refill and board else []),
                                   str(path.resolve())], capture_output=True, timeout=300)
        except FileNotFoundError as exc:
            raise ValueError("install kicad-cli or supply a netlist export") from exc
        except subprocess.TimeoutExpired as exc:
            raise ValueError("KiCad exceeded the 300 second check timeout") from exc
        if proc.returncode not in (0, 5) or not report.is_file():
            detail = (proc.stderr or proc.stdout).decode(errors="replace").strip()
            raise ValueError(f"KiCad {action} exited {proc.returncode}: {detail}")
        data = json.loads(report.read_bytes())
    try:
        groups = ([(key, data[key]) for key in ("violations", "unconnected_items", "schematic_parity")]
                  if board else [(sheet["path"], sheet["violations"]) for sheet in data["sheets"]])
        for where, violations in groups:
            for item in violations:
                objects = tuple(obj["description"] for obj in item["items"])
                gate.add(Finding(where, objects, item["description"]))
    except (TypeError, KeyError) as exc:
        raise ValueError("unrecognized KiCad JSON report") from exc
    if proc.returncode and not gate.findings:
        gate.add(Finding("KiCad", (), "KiCad reported violations"))
    gate.numbers["kicad_version"] = data.get("kicad_version", "")
    return [gate.close()]


def _worker(*args: str) -> str | None:
    configured = os.environ.get("MAKEPCB_KICAD_PYTHON")
    candidates = [configured] if configured else [sys.executable, "/usr/bin/python3"]
    for interpreter in dict.fromkeys(candidates):
        if not Path(interpreter).is_file():
            continue
        try:
            proc = subprocess.run([interpreter, str(Path(__file__).with_name("import_board.py")), *args],
                                  capture_output=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("KiCad board reader timed out") from exc
        if proc.returncode == 78:
            continue
        diagnostics = proc.stderr.decode(errors="replace")
        if proc.returncode:
            raise ValueError("KiCad board reader failed: " + diagnostics[-2000:])
        return "\n".join(dict.fromkeys(diagnostics.splitlines()))[:2000]
    return None


def _reference(path: Path) -> interchange.Netlist:
    if path.suffix.lower() != ".kicad_sch":
        return interchange.decode(read_bytes(path))
    with TemporaryDirectory() as folder:
        target = Path(folder) / "reference.xml"
        try:
            result = subprocess.run(["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml",
                                     "-o", str(target), str(path.resolve())], capture_output=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("KiCad reference schematic export timed out") from exc
        if result.returncode or not target.is_file():
            raise ValueError("KiCad netlist export failed: " + result.stderr.decode(errors="replace"))
        return interchange.decode(read_bytes(target))


def board_checks(path: Path, rules: Path | None = None,
                 schematic: Path | None = None, refill: bool = False) -> list[GateResult]:
    results = native(path, refill)
    with TemporaryDirectory() as folder:
        snapshot = Path(folder) / "routing.json"
        flags = ["--netlist"] if schematic else []
        reader_note = _worker("--routing", str(path.resolve()), str(snapshot), *flags)
        if reader_note is None:
            missing = "set MAKEPCB_KICAD_PYTHON to a Python with pcbnew bindings"
            results.append(not_run("CAD-ROUTING", "shared routing checks", missing))
            if schematic:
                results.append(not_run("NET-PARITY", "schematic comparison", missing))
            return results
        results[0].note = reader_note
        data = json.loads(snapshot.read_bytes())
        results.extend(routing.check(data, set(data["nets"]), rules))
        if schematic:
            netlist = interchange.from_json(data["netlist"])
            results.extend([interchange.integrity(netlist), interchange.parity(netlist, _reference(schematic))])
        return results


def imported(path: Path, rules: Path | None = None,
                 schematic: Path | None = None, refill: bool = False) -> list[GateResult]:
    """Check the temporary conversion with both the native KiCad and shared routing gates."""
    with TemporaryDirectory() as folder:
        target = Path(folder) / "converted.kicad_pcb"
        import_note = _worker(str(path.resolve()), str(target))
        if import_note is None:
            raise ValueError("set MAKEPCB_KICAD_PYTHON to a Python executable with KiCad pcbnew bindings")
        results = board_checks(target, rules, schematic, refill)
        results[0].note = "\n".join(filter(None, (import_note, results[0].note)))
        results[0].id = "KICAD-IMPORT-DRC"
        results[0].title = "KiCad DRC on imported board geometry"
        return [*results, not_run("CAD-NATIVE", "original CAD design rules",
                                  "conversion cannot establish the source CAD's DRC verdict")]
