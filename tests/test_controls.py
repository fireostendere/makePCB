"""The control catalog against makePCB's checkers and, where the image is present, native KiCad DRC.

A negative control that no makePCB check rejects is a strict xfail naming the missing check: it
records a gap, it does not hide one."""

from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from makepcb.controls import Case, cases

from makepcb import GateResult, run_gates
from makepcb.board_gates import narrowed, run_board_gates
from easyeda_conv.board_reader import read_board
from makepcb.iteration import Snapshot
from makepcb.route_guard import regressions

CASES = cases()
MISSING = {
    "via-span-tenting": "missing check: no makePCB check sees via span or tenting; board_reader builds every via "
                        "as through (layers=None) without tenting, so neither the board gates, PCB-NARROWED nor "
                        "route_guard.regressions can tell a lost blind span or tenting from the original",
    "physical-model": "missing check: PCB-3DMODEL names the missing chip.step but is a remark (blocks=False) "
                      "until the owner decides whether a missing model file blocks, so the board passes every gate",
}
IMAGE = "kicad/kicad:10.0"


def failed(results: list[GateResult]) -> set[str]:
    return {g.id for g in results if g.status == "FAIL"}


def rejected(case: Case, folder: Path) -> set[str]:
    """Ids of every applicable makePCB check that rejects the case."""
    path = case.write(folder)
    if case.name.endswith(".dchxml"):
        return failed(run_gates(path, preserve_drawing=path))   # the file as its own original
    board = read_board(path)
    found = failed(run_board_gates(board))
    if case.reference is not None:
        original = read_board(folder / "reference.dipxml")
        found |= failed([narrowed(board, original)])
        found |= {gate for gate, _ in regressions(Snapshot(original), Snapshot(board))}
    return found


def test_every_negative_control_has_one_positive_twin_judged_by_the_same_check() -> None:
    sides = Counter((c.control, c.check, c.positive) for c in CASES)
    assert all(n == 1 for n in sides.values())
    assert {(k, check) for k, check, positive in sides if positive} == \
        {(k, check) for k, check, positive in sides if not positive}


@pytest.mark.parametrize("case", [c for c in CASES if c.positive], ids=lambda c: c.id)
def test_a_positive_control_passes_its_check(case: Case, tmp_path: Path) -> None:
    assert case.check not in rejected(case, tmp_path)


@pytest.mark.parametrize("case", [
    pytest.param(c, id=c.id, marks=[pytest.mark.xfail(strict=True, reason=MISSING[c.control])]
                 if c.control in MISSING else [])
    for c in CASES if not c.positive])
def test_a_negative_control_is_rejected_by_its_check(case: Case, tmp_path: Path) -> None:
    assert case.check in rejected(case, tmp_path)


def test_a_crossed_pair_also_fails_the_pair_gate(tmp_path: Path) -> None:
    good, bad = sorted((c for c in CASES if c.control == "pair-crossing"), key=lambda c: not c.positive)
    for case, fails in ((good, False), (bad, True)):
        folder = tmp_path / case.id
        folder.mkdir()
        gate = next(g for g in run_board_gates(read_board(case.write(folder))) if g.id == "PCB-DIFFPAIR")
        assert (gate.status == "FAIL") is fails and gate.numbers["crossings"] == int(fails), gate.findings


def _image_missing() -> str | None:
    try:
        proc = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return f"NOT_RUN: docker unavailable ({exc.__class__.__name__})"
    return None if proc.returncode == 0 else f"NOT_RUN: docker image {IMAGE} is not present"


@pytest.fixture(scope="module")
def image_missing() -> str | None:
    return _image_missing()


@pytest.mark.parametrize("case", [c for c in CASES if c.native], ids=lambda c: c.id)
def test_native_drc_judges_the_kicad_copy_alike(case: Case, tmp_path: Path, image_missing: str | None) -> None:
    if image_missing:
        pytest.skip(image_missing)
    case.write_kicad(tmp_path)
    proc = subprocess.run(
        ["docker", "run", "--rm", "-u", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
         "-v", f"{tmp_path}:/work", "-w", "/work", IMAGE, "kicad-cli", "pcb", "drc", "--severity-error",
         "--units", "mm", "--format", "json", "--exit-code-violations", "--refill-zones",
         "-o", "report.json", "board.kicad_pcb"], capture_output=True, timeout=300)
    assert proc.returncode in (0, 5), proc.stderr.decode(errors="replace")
    report = json.loads((tmp_path / "report.json").read_text())
    errors = [v["description"] for v in report["violations"] + report["unconnected_items"]]
    assert bool(errors) != case.positive, errors
