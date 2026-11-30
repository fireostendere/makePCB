"""Run KiCad's installed ERC or DRC against the original project file."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .model import Finding, GateResult


def native(path: Path) -> list[GateResult]:
    board = path.suffix.lower() == ".kicad_pcb"
    kind, action = ("pcb", "drc") if board else ("sch", "erc")
    gate = GateResult("KICAD-" + action.upper(), "KiCad native error-level design checks")
    with TemporaryDirectory() as folder:
        report = Path(folder) / "report.json"
        try:
            proc = subprocess.run(["kicad-cli", kind, action, "--severity-error", "--units", "mm",
                                   "--format", "json", "--exit-code-violations", "-o", str(report),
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


def imported(path: Path) -> list[GateResult]:
    """Check a temporary KiCad conversion while retaining the original CAD evidence gap."""
    import os
    import sys

    from .model import not_run

    configured = os.environ.get("MAKEPCB_KICAD_PYTHON")
    interpreters = [configured] if configured else [sys.executable, "/usr/bin/python3"]
    with TemporaryDirectory() as folder:
        target = Path(folder) / "converted.kicad_pcb"
        for interpreter in dict.fromkeys(interpreters):
            if not Path(interpreter).is_file():
                continue
            try:
                proc = subprocess.run([interpreter, str(Path(__file__).with_name("import_board.py")),
                                       str(path.resolve()), str(target)], capture_output=True, timeout=300)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("KiCad board import timed out") from exc
            if proc.returncode == 78:
                continue
            if proc.returncode or not target.is_file():
                raise ValueError("KiCad board import failed: " + proc.stderr.decode(errors="replace")[-2000:])
            result = native(target)[0]
            result.id = "KICAD-IMPORT-DRC"
            diagnostics = list(dict.fromkeys(proc.stderr.decode(errors="replace").splitlines()))
            result.note = "\n".join(diagnostics)[:2000]
            result.title = "KiCad DRC on imported board geometry"
            return [result, not_run("CAD-NATIVE", "original CAD design rules",
                                    "conversion cannot establish the source CAD's DRC verdict")]
    raise ValueError("set MAKEPCB_KICAD_PYTHON to a Python executable with KiCad pcbnew bindings")
