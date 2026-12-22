"""Run native KiCad DRC on a candidate board under the author's original rule deck.

The candidate is copied into a scratch directory next to byte-identical copies of the original
.kicad_pro (rules, severities, exclusions, net classes) and .kicad_dru, so a rule file written
beside the candidate can never weaken the check. No kicad-cli means NOT_RUN, never PASS.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .model import Finding, GateResult, not_run

IMAGE = "kicad/kicad:10.0"
GATE = ("NATIVE-DRC", "KiCad DRC on the candidate under the original author rules")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _runner(folder: Path) -> tuple[list[str], str, str] | str:
    """(command prefix, board directory as the tool sees it, label), or why none can run."""
    local = shutil.which("kicad-cli")
    if local:
        return [local], str(folder), local
    if not shutil.which("docker"):
        return "kicad-cli not on PATH and docker not installed"
    try:
        probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return "kicad-cli not on PATH and docker did not answer within 60 s"
    if probe.returncode:
        detail = probe.stderr.decode(errors="replace").strip()[-300:]
        return f"kicad-cli not on PATH and docker image {IMAGE} unavailable: {detail}"
    return ["docker", "run", "--rm", "-v", f"{folder}:/w", IMAGE, "kicad-cli"], "/w", f"docker {IMAGE}"


def run(candidate: Path, project: Path, timeout: int = 600) -> GateResult:
    """`project`: the author's original .kicad_pro; the .kicad_dru beside it, if any, goes with it."""
    rules = project.with_suffix(".kicad_dru")
    originals = {".kicad_pro": project, **({".kicad_dru": rules} if rules.exists() else {})}
    before = {suffix: _sha(path) for suffix, path in originals.items()}
    for suffix in (".kicad_pro", ".kicad_dru"):
        beside = candidate.with_suffix(suffix)
        if beside.exists() and _sha(beside) != before.get(suffix):
            raise ValueError(f"refused: {beside} differs from the original author rule deck")
    with TemporaryDirectory() as name:
        folder = Path(name)
        runner = _runner(folder)
        if isinstance(runner, str):
            result = not_run(*GATE, runner)
            result.numbers["rules_sha256"] = before
            return result
        prefix, inside, label = runner
        folder.chmod(0o777)  # the container's user may differ from ours
        shutil.copyfile(candidate, folder / "board.kicad_pcb")
        for suffix, path in originals.items():
            shutil.copyfile(path, folder / ("board" + suffix))
        try:
            proc = subprocess.run([*prefix, "pcb", "drc", "--severity-error", "--units", "mm", "--format", "json",
                                   "--exit-code-violations", "-o", f"{inside}/report.json",
                                   f"{inside}/board.kicad_pcb"], capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"native DRC exceeded {timeout} s") from exc
        report = folder / "report.json"
        if proc.returncode not in (0, 5) or not report.is_file():
            detail = (proc.stderr or proc.stdout).decode(errors="replace").strip()[-2000:]
            raise ValueError(f"kicad-cli pcb drc exited {proc.returncode}: {detail}")
        after = {suffix: _sha(path) for suffix, path in originals.items()}
        used = {suffix: _sha(folder / ("board" + suffix)) for suffix in originals}
        if after != before or used != before:
            raise ValueError("the rule deck changed during the native DRC run")
        data = json.loads(report.read_bytes())
    gate = GateResult(*GATE)
    try:
        for group in ("violations", "unconnected_items", "schematic_parity"):
            for item in data.get(group, []):
                gate.add(Finding(group, tuple(obj["description"] for obj in item["items"]),
                                 f"{item['type']}: {item['description']}"))
        violations = Counter(item["type"] for item in data.get("violations", []))
        unconnected = Counter(item["type"] for item in data.get("unconnected_items", []))
    except (TypeError, KeyError) as exc:
        raise ValueError("unrecognized KiCad JSON report") from exc
    if proc.returncode and not gate.findings:
        gate.add(Finding("KiCad", (), "KiCad reported violations"))
    gate.numbers.update(kicad_version=data.get("kicad_version", ""), runner=label, rules_sha256=before,
                        violations=dict(violations), unconnected=dict(unconnected))
    return gate.close()
