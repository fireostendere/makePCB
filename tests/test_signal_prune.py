"""Independent proofs of deletion scope, connectivity preservation and CAD replay."""

from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from makepcb import cleanup, prune
from easyeda_conv.board_reader import read_board
from makepcb.iteration import Snapshot
from makepcb.synthetic import Pcb


def _board(net: str = "SIG", *, via: bool = True, stub: bool = True) -> Pcb:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: net}, silk=None)
    pcb.comp("R2", "Chip", (13, 4), {1: net, 2: "B"}, silk=None)
    pcb.trace(net, [(5, 4), (12, 4, 0, 0.25)])
    if stub:
        pcb.trace(net, [(8, 4), (8, 7, 0, 0.25)])
    if via:
        pcb.via(net, (15, 15))
    return pcb


def test_exact_signal_scope_keeps_other_nets_and_the_source(tmp_path: Path) -> None:
    pcb = _board()
    pcb.via("B", (17, 15))
    pcb.pour(1, net="GND")
    source = pcb.write(tmp_path)
    data = source.read_bytes()
    board = read_board(source)
    plan = cleanup.plan_cleanup(board, prune_nets=["SIG"])
    assert source.read_bytes() == data
    assert plan.edits == [
        {"op": "remove", "net": "SIG", "vias": [[15, 15]]},
        {"op": "remove", "net": "SIG", "layer": "Top", "points": [[8, 4], [8, 7]]},
    ]
    assert [p.at for p in plan.after.board.pads if p.via] == [(17, 15)]
    assert not (plan.after.blockers - plan.before.blockers)
    assert plan.before.score > plan.after.score and prune._partition(plan.before) == prune._partition(plan.after)
    assert plan.after.layout.board.pours[0].fill is not None
    assert plan.after.workmanship["PCB-STUB"] == ("PASS", 0)


def test_whole_copper_must_fit_the_box_and_partial_freeze_is_honoured(tmp_path: Path) -> None:
    a = read_board(_board().write(tmp_path))
    assert not cleanup.plan_cleanup(a, prune_nets=["SIG"], box=(8, 4, 15, 15)).edits
    frozen = Pcb()
    frozen.trace("SIG", [(8, 5), (8, 6, 0, 0.25)])
    f = read_board(frozen.write(tmp_path, "frozen.dipxml"))
    assert cleanup.plan_cleanup(a, frozen=f, prune_nets=["SIG"]).edits == [
        {"op": "remove", "net": "SIG", "vias": [[15, 15]]}]
    assert not cleanup.plan_cleanup(a, frozen=a, prune_nets=["SIG"]).edits


@pytest.mark.parametrize("net", ["GND", "+3V3", "SYS_5V_PRE", "VBUS", "PGND", "5V_A", "AGND"])
def test_never_prune_a_named_supply_or_ground(tmp_path: Path, net: str) -> None:
    board = read_board(_board(net).write(tmp_path))
    assert not cleanup.plan_cleanup(board, prune_nets=[net]).edits


@pytest.mark.parametrize("rules", [
    {"nets": {"S*": 0.5}},
    {"impedance": {"nets": {"SI?": 50}}},
    {"protected_nets": ["SIG"]},
    {"route_guides": {"SIG": []}},
    {"land_patterns": {"R": {"parts": ["R1"], "pads": [{"numbers": "2", "thermal_vias": {"at": [[0, 0]]}}]}}},
])
def test_design_contract_protects_special_signals(tmp_path: Path, rules: dict) -> None:
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(rules))
    board = read_board(_board().write(tmp_path))
    assert not cleanup.plan_cleanup(board, rules=path, prune_nets=["SIG"]).edits


def test_pair_named_or_declared_and_plane_taps_are_protected(tmp_path: Path) -> None:
    pcb = _board("USB_DP")
    pcb.trace("USB_DM", [(1, 2), (10, 2, 0, 0.25)])
    assert not cleanup.plan_cleanup(read_board(pcb.write(tmp_path)), prune_nets=["USB_DP"]).edits
    pcb = _board()
    pcb.diff_pairs.append(("A", "SIG"))
    assert not cleanup.plan_cleanup(read_board(pcb.write(tmp_path)), prune_nets=["SIG"]).edits
    pcb = _board()
    pcb.pour(1, net="SIG", poured=False)
    assert not cleanup.plan_cleanup(read_board(pcb.write(tmp_path)), prune_nets=["SIG"]).edits


def test_dont_modify_unknown_tuning_groups(tmp_path: Path) -> None:
    path = _board().write(tmp_path)
    tree = ET.parse(path)
    ET.SubElement(tree.find("Board"), "MainLengthRule", NetClass="3", Delta="0.05")
    tree.write(path)
    assert not cleanup.plan_cleanup(read_board(path), prune_nets=["SIG"]).edits


def test_locks_and_labels_not_preserved_by_board_model_still_protect_items(tmp_path: Path) -> None:
    path = _board().write(tmp_path)
    tree = ET.parse(path)
    via = tree.find("Board/Components/Component[@Type='Via']")
    ET.SubElement(via, "Name").text = "stitching via"
    tree.findall("Board/Nets/Net/Traces/Trace")[-1].set("Locked", "Y")
    tree.write(path)
    assert not cleanup.plan_cleanup(read_board(path), prune_nets=["SIG"]).edits


def test_ambiguous_via_and_a_real_fanout_stay(tmp_path: Path) -> None:
    pcb = _board()
    pcb.via("SIG", (15.0005, 15))
    pcb.via("SIG", (8, 7))
    pcb.trace("SIG", [(8, 7), (8, 8, 1, 0.25)])
    assert not cleanup.plan_cleanup(read_board(pcb.write(tmp_path)), prune_nets=["SIG"]).edits


def test_undeclared_or_stale_input_is_not_a_noop(tmp_path: Path) -> None:
    pcb = _board()
    path = pcb.write(tmp_path)
    old = read_board(path)
    with pytest.raises(ValueError, match="unknown or ambiguous"):
        cleanup.plan_cleanup(old, prune_nets=["S*"])
    pcb.via("SIG", (15, 16))
    pcb.write(tmp_path)
    with pytest.raises(ValueError, match="unchanged saved board"):
        cleanup.plan_cleanup(old, prune_nets=["SIG"])


def test_a_remote_pad_partition_change_vetoes_even_an_improving_local_trial(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Give this unrelated signal a known disconnection. An extra connection
    # would reduce the findings, but ordinary cleanup must preserve the exact
    # partition: it may not change which foreign pads were already joined.
    pcb = _board()
    pcb.comp("R3", "Chip", (4, 10), {1: "C", 2: "OTHER"}, silk=None)
    pcb.comp("R4", "Chip", (13, 10), {1: "OTHER", 2: "D"}, silk=None)
    b = read_board(pcb.write(tmp_path))
    apply = cleanup.apply
    extra = {"op": "add", "net": "OTHER", "width": 0.25, "layers": ["Top"],
             "points": [[5, 10], [12, 10]], "vias": []}
    edits = cleanup.plan_cleanup(b, prune_nets=["SIG"]).edits
    assert len(edits) == 2
    trial = Snapshot(apply(b, [*edits, extra]))
    assert trial.score < Snapshot(b).score and not (trial.blockers - Snapshot(b).blockers)
    monkeypatch.setattr(cleanup, "apply", lambda original, items: apply(original, [*items, extra]))
    plan = cleanup.plan_cleanup(b, prune_nets=["SIG"])
    assert plan.edits == [] and plan.before is plan.after


def test_cli_via_and_stub_round_trip_in_real_diptrace_mcp(tmp_path: Path) -> None:
    command = os.environ.get("MAKEPCB_TEST_DIPTRACE_MCP")
    if not command:
        pytest.skip("set MAKEPCB_TEST_DIPTRACE_MCP to a real diptrace-mcp executable")
    source = _board().write(tmp_path)
    before = source.read_bytes()
    out, revised = tmp_path / "prune.json", tmp_path / "new.dipxml"
    assert cleanup.main([str(source), "--prune-nets", "SIG", "--out", str(out),
                         "--candidate", str(revised), "--diptrace-stdio", command]) == 0
    assert source.read_bytes() == before and len(json.loads(out.read_text())["edits"]) == 2
    reread = read_board(revised)
    assert not any(p.via for p in reread.pads) and len(reread.segments) == 1
    assert prune._partition(Snapshot(read_board(source))) == prune._partition(Snapshot(reread))
    assert not cleanup.plan_cleanup(reread, prune_nets=["SIG"]).edits
