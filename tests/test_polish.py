"""Opt-in polish operators: each accepted only when it improves its objective with nothing new wrong."""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from makepcb import native_drc
from makepcb.board_reader import read_board
from makepcb.evidence import partition
from makepcb.polish import apply, polish, straighten
from makepcb.synthetic import Pcb

W = 0.25


def _parts(pcb: Pcb, far: tuple[float, float] = (13, 12)) -> None:
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)   # SIG pad at (5, 4)
    pcb.comp("R2", "Chip", far, {1: "SIG", 2: "B"}, silk=None)      # SIG pad 1 mm left of `far`


def _board(tmp_path: Path, pcb: Pcb):
    return read_board(pcb.write(tmp_path))


def _accepted(plan, board) -> dict:
    review = plan.review
    assert not review["rejected"], review["reason"]
    assert plan.edits == review["proposed"] and plan.after.board is not board
    assert partition(plan.before) == partition(plan.after)          # every pad group as joined as before
    assert review["before"]["pieces"] == review["after"]["pieces"]
    assert review["after"]["findings"] <= review["before"]["findings"]
    return review


def _rejected(plan, board, segments, gate: str) -> str:
    review = plan.review
    assert review["rejected"] and review["proposed"] and not plan.edits
    assert plan.after is plan.before and plan.after.board is board and board.segments == segments
    assert review["reason"].startswith(gate), review["reason"]
    return review["reason"]


def _again(plan, operator: str, nets: list[str], **options) -> None:
    second = polish(plan.after.board, operator, nets, **options)
    assert second.review["proposed"] == [] and second.review["reason"] == "nothing to propose"


# ------------------------------------------------------------------------------ straighten


def test_straighten_runs_a_zigzag_straight(tmp_path: Path) -> None:
    pcb = Pcb()
    _parts(pcb, (13, 4))
    pcb.trace("SIG", [(5, 4), (7, 4, 0, W), (7, 4.2, 0, W), (9, 4.2, 0, W), (9, 4, 0, W), (12, 4, 0, W)])
    board = _board(tmp_path, pcb)
    plan = polish(board, "straighten", ["SIG"])
    review = _accepted(plan, board)
    assert plan.edits[0]["new"] == [[5, 4], [12, 4]]
    assert (review["before"]["length_mm"], review["after"]["length_mm"]) == (7.4, 7.0)
    assert (review["before"]["corners"], review["after"]["corners"]) == (4, 0)
    _again(plan, "straighten", ["SIG"])


def test_straighten_is_rejected_where_the_chord_cuts_a_plane_island(tmp_path: Path) -> None:
    """CUT goes round the GND pour; its straight chord would split the pour that alone joins R1.1 and R2.2."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "GND", 2: "L"}, silk=None)
    pcb.comp("R2", "Chip", (12, 10), {1: "R", 2: "GND"}, silk=None)
    pcb.comp("J3", "Header", (11.27, 3), {1: "CUT", 2: "N3"}, silk=None)
    pcb.comp("J4", "Header", (11.27, 17), {1: "CUT", 2: "N4"}, silk=None)
    pcb.trace("CUT", [(10, 3), (10, 1, 0, W), (17, 1, 0, W), (17, 19, 0, W), (10, 19, 0, W), (10, 17, 0, W)])
    pcb.pour(0, box=(1.0, 5.0, 15.0, 15.0))
    board = _board(tmp_path, pcb)
    segments = list(board.segments)
    plan = polish(board, "straighten", ["CUT"])
    reason = _rejected(plan, board, segments, "PCB-UNROUTED")
    assert "previously joined pads separated" in reason and "GND" in reason
    assert plan.review["after"]["length_mm"] < plan.review["before"]["length_mm"]   # shorter, still refused


# --------------------------------------------------------------------------- corner_to_arc


def _corner(pcb: Pcb) -> None:
    _parts(pcb)
    pcb.trace("SIG", [(5, 4), (9, 4, 0, W), (9, 12, 0, W), (12, 12, 0, W)])


def test_corner_to_arc_lays_true_arcs_of_the_stated_radius(tmp_path: Path) -> None:
    pcb = Pcb()
    _corner(pcb)
    board = _board(tmp_path, pcb)
    plan = polish(board, "corner_to_arc", ["SIG"], radius=1.0)
    review = _accepted(plan, board)
    arcs = [s for s in plan.after.board.segments if s.arc]
    # two quarter circles: r * theta each, not the chords' length
    assert sum(s.length for s in arcs) == pytest.approx(2 * 1.0 * math.pi / 2, abs=1e-9)
    assert sum(math.dist(s.a, s.b) for s in arcs) < math.pi
    for centre, segs in (((8, 5), arcs[: len(arcs) // 2]), ((10, 11), arcs[len(arcs) // 2:])):
        assert all(math.dist(p, centre) == pytest.approx(1.0, abs=1e-9) for s in segs for p in (s.a, s.b))
    assert review["before"]["length_mm"] == 15.0
    assert review["after"]["length_mm"] == pytest.approx(15.0 - 2 * (2 - math.pi / 2), abs=1e-5)   # 14.14159
    assert (review["before"]["corners"], review["after"]["corners"]) == (2, 0)
    _again(plan, "corner_to_arc", ["SIG"], radius=1.0)


def test_corner_to_arc_is_rejected_where_the_arc_comes_too_close_to_a_neighbour(tmp_path: Path) -> None:
    """A via of net X inside the corner clears the square corner by 0.275 mm; the arc passes 0.151 mm from it."""
    pcb = Pcb()
    _corner(pcb)
    pcb.via("X", (8.3, 4.7))
    board = _board(tmp_path, pcb)
    segments = list(board.segments)
    reason = _rejected(polish(board, "corner_to_arc", ["SIG"], radius=1.0), board, segments, "PCB-CLEARANCE")
    assert "via X" in reason


def test_two_45_degree_bends_become_one_arc(tmp_path: Path) -> None:
    pcb = Pcb()
    _parts(pcb)
    pcb.trace("SIG", [(5, 4), (8.5, 4, 0, W), (9, 4.5, 0, W), (9, 11.5, 0, W), (9.5, 12, 0, W), (12, 12, 0, W)])
    board = _board(tmp_path, pcb)
    plan = polish(board, "corner_to_arc", ["SIG"], radius=1.0)
    review = _accepted(plan, board)
    assert (review["before"]["corners"], review["after"]["corners"]) == (4, 0)
    assert review["after"]["length_mm"] == pytest.approx(15.0 - 2 * (2 - math.pi / 2), abs=1e-5)
    assert review["before"]["length_mm"] == pytest.approx(15.0 - 2 * (1 - math.sqrt(0.5)), abs=1e-5)


# ------------------------------------------------------------------------------- pad_entry


def _corner_entry(pcb: Pcb) -> None:
    _parts(pcb)
    pcb.trace("SIG", [(5, 4), (5, 9, 0, W), (9, 9, 0, W), (12, 12, 0, W)])   # into R2.1 across its corner


def test_pad_entry_enters_the_pad_along_its_axis(tmp_path: Path) -> None:
    pcb = Pcb()
    _corner_entry(pcb)
    board = _board(tmp_path, pcb)
    plan = polish(board, "pad_entry", ["SIG"])
    review = _accepted(plan, board)
    assert plan.edits[0]["new"] == [[5, 4], [5, 9], [8, 12], [11.345, 12], [12, 12]]
    assert (review["before"]["padentry"], review["after"]["padentry"]) == (1, 0)
    assert review["before"]["length_mm"] == review["after"]["length_mm"] == pytest.approx(5 + 4 + 3 * math.sqrt(2), abs=1e-5)
    _again(plan, "pad_entry", ["SIG"])


def test_pad_entry_is_rejected_where_the_new_tail_comes_too_close_to_a_neighbour(tmp_path: Path) -> None:
    pcb = Pcb()
    _corner_entry(pcb)
    pcb.via("X", (9.5, 12.55))   # 0.125 mm from the new tail along y = 12
    board = _board(tmp_path, pcb)
    segments = list(board.segments)
    reason = _rejected(polish(board, "pad_entry", ["SIG"]), board, segments, "PCB-CLEARANCE")
    assert "via X" in reason


# ----------------------------------------------------------------------------------- prune


def _branch(pcb: Pcb) -> None:
    _parts(pcb, (13, 4))
    pcb.trace("SIG", [(5, 4), (12, 4, 0, W)])
    pcb.trace("SIG", [(8, 4), (8, 7, 0, W)])   # a dead branch


def test_prune_removes_a_dead_branch_and_is_checked_again(tmp_path: Path) -> None:
    pcb = Pcb()
    _branch(pcb)
    board = _board(tmp_path, pcb)
    plan = polish(board, "prune", ["SIG"])
    review = _accepted(plan, board)
    assert plan.edits == [{"op": "remove", "net": "SIG", "layer": "Top", "points": [[8, 4], [8, 7]]}]
    assert (review["before"]["length_mm"], review["after"]["length_mm"]) == (10.0, 7.0)
    # a locked branch stays: prune itself reads the locks
    pcb.nets["SIG"][1] = pcb.nets["SIG"][1].replace("<Trace>", '<Trace Locked="Y">')
    locked = polish(_board(tmp_path, pcb), "prune", ["SIG"])
    assert locked.review["reason"] == "nothing to propose" and not locked.edits


def test_prune_of_a_via_is_rejected_its_drill_hole_is_outside_the_edit_scope(tmp_path: Path) -> None:
    """evidence.untouched_digest keeps holes immutable, so removing even an isolated via changes the
    untouched copper. (A removal cannot come closer to a neighbour or cut an island.)"""
    pcb = Pcb()
    _branch(pcb)
    pcb.via("SIG", (15, 15))                    # a via that joins nothing
    board = _board(tmp_path, pcb)
    segments = list(board.segments)
    plan = polish(board, "prune", ["SIG"])
    assert {"op": "remove", "net": "SIG", "vias": [[15, 15]]} in plan.review["proposed"]
    assert "outside the allowed edit scope" in _rejected(plan, board, segments, "SCOPE")
    assert (plan.review["before"]["vias"], plan.review["after"]["vias"]) == (1, 0)


# ------------------------------------------------------------------------ width_transition


def test_width_transition_moves_the_step_to_a_node(tmp_path: Path) -> None:
    pcb = Pcb()
    _parts(pcb, (13, 4))
    pcb.trace("SIG", [(5, 4), (10, 4, 0, W), (12, 4, 0, 0.5)])   # the step at (10, 4), mid-run
    board = _board(tmp_path, pcb)
    plan = polish(board, "width_transition", ["SIG"])
    review = _accepted(plan, board)
    assert (review["before"]["width_steps"], review["after"]["width_steps"]) == (1, 0)
    assert review["before"]["length_mm"] == review["after"]["length_mm"] == 7.0
    assert [(s.a, s.b, s.width) for s in plan.after.board.segments] == [((5, 4), (12, 4), W)]
    assert review["unsupported"].startswith("taper not expressible")
    _again(plan, "width_transition", ["SIG"])


def test_width_transition_is_rejected_where_the_wider_copper_meets_a_neighbour(tmp_path: Path) -> None:
    pcb = Pcb()
    _parts(pcb, (13, 4))
    pcb.trace("SIG", [(5, 4), (7, 4, 0, W), (12, 4, 0, 0.5)])   # the short narrow piece would widen
    pcb.via("X", (6, 4.65))                                      # 0.225 mm now, 0.1 mm at 0.5 mm wide
    board = _board(tmp_path, pcb)
    segments = list(board.segments)
    reason = _rejected(polish(board, "width_transition", ["SIG"]), board, segments, "PCB-CLEARANCE")
    assert "via X" in reason


# ------------------------------------------------------------------------------ scope, locks


def test_a_locked_trace_and_copper_outside_the_scope_are_never_touched(tmp_path: Path) -> None:
    pcb = Pcb()
    _parts(pcb, (13, 4))
    zigzag = [(7, 4, 0, W), (7, 4.2, 0, W), (9, 4.2, 0, W), (9, 4, 0, W), (12, 4, 0, W)]
    pcb.trace("SIG", [(5, 4), *zigzag])
    pcb.comp("R3", "Chip", (4, 14), {1: "C", 2: "T"}, silk=None)
    pcb.comp("R4", "Chip", (13, 14), {1: "T", 2: "D"}, silk=None)
    pcb.trace("T", [(5, 14), *((x, y + 10, k, w) for x, y, k, w in zigzag)])
    pcb.nets["SIG"][0] = pcb.nets["SIG"][0].replace("<Trace>", '<Trace Locked="Y">')
    board = _board(tmp_path, pcb)
    assert straighten(board, ["SIG"]) == []
    assert straighten(board, ["T"], (0, 0, 20, 12)) == []          # T lies outside the box
    plan = polish(board, "straighten", ["SIG", "T"])
    _accepted(plan, board)
    assert [e["net"] for e in plan.edits] == ["T"]
    assert [s for s in plan.after.board.segments if s.net == "SIG"] == [s for s in board.segments if s.net == "SIG"]


# ------------------------------------------------------------------------ native KiCad control


def _image() -> str | None:
    if shutil.which("kicad-cli"):
        return None
    if not shutil.which("docker"):
        return "neither kicad-cli nor docker installed"
    probe = subprocess.run(["docker", "image", "inspect", native_drc.IMAGE], capture_output=True)
    return None if probe.returncode == 0 else f"docker image {native_drc.IMAGE} not present"


@pytest.mark.skipif(bool(reason := _image()), reason=reason or "")
def test_native_kicad_drc_is_clean_before_and_after_the_arc_polish(tmp_path: Path) -> None:
    """Mirrors the audit control: arcs shorten the copper, KiCad's DRC under the same author rules finds
    no error and no open on either board."""
    from makepcb.controls import kicad_pcb, kicad_rules

    pcb = Pcb()
    _corner(pcb)
    board = _board(tmp_path, pcb)
    plan = polish(board, "corner_to_arc", ["SIG"], radius=1.0)
    review = _accepted(plan, board)
    author = tmp_path / "author"
    author.mkdir()
    project = author / "board.kicad_pro"
    project.write_text('{"meta": {"filename": "board.kicad_pro", "version": 3}}')
    (author / "board.kicad_dru").write_text(kicad_rules(board))
    results = {}
    for name, snapshot in (("before", plan.before), ("after", plan.after)):
        (tmp_path / name).mkdir()
        candidate = tmp_path / name / "board.kicad_pcb"
        candidate.write_text(kicad_pcb(snapshot.board))
        results[name] = native_drc.run(candidate, project)
    assert "(arc " in (tmp_path / "after" / "board.kicad_pcb").read_text()
    for name, gate in results.items():
        assert gate.status == "PASS", (name, [f.line() for f in gate.findings])
        assert gate.numbers["violations"] == {} and gate.numbers["unconnected"] == {}
    assert review["after"]["length_mm"] < review["before"]["length_mm"]
    # not vacuous: the arc the polish refused beside the via of net X fails KiCad's clearance as well
    pcb.via("X", (8.3, 4.7))
    (tmp_path / "near").mkdir()
    near = _board(tmp_path / "near", pcb)
    refused = polish(near, "corner_to_arc", ["SIG"], radius=1.0)
    assert refused.review["rejected"]
    candidate = tmp_path / "near" / "board.kicad_pcb"
    candidate.write_text(kicad_pcb(apply(near, refused.review["proposed"])))
    assert native_drc.run(candidate, project).numbers["violations"] == {"clearance": 1}
