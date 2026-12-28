"""Routing one line of an impedance-controlled pair must not weaken its policy."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from makepcb.router import Policy, impedance_policies, main, pair_geometry, plan_route, route
from makepcb.synthetic import Pcb

BOX = (0.5, 0.5, 19.5, 19.5)
IMP = {"height_mm": 0.21, "er": 4.4, "nets": {"USB_D?": 90}}


def _pair(tmp_path: Path, *, names=("USB_DP", "USB_DM"), declared=True, width=0.292, layer=0,
          gap=0.2, pitch=0.5, mate=True):
    p, n = names
    pcb = Pcb()
    pcb.diff_pairs = [names] if declared else []
    pcb.pair_gap = gap
    for owner, y in (("J1", 4), ("J2", 15)):
        pcb.comp(owner, "Pair", (10, y), {1: p, 2: n}, silk=None)
    if mate:
        x = 10 + pitch / 2
        pcb.trace(n, [(x, 4), (x, 15, layer, width)])
    source = pcb.write(tmp_path)
    # Two 0.30 mm leads on a 0.50 mm pitch leave exactly 0.20 mm pad clearance.
    source.write_bytes(source.read_bytes().replace(b'Width="0.6" Height="0.25"', b'Width="0.6" Height="0.30"')
                       .replace(b'X="-0.25" Y="0"', f'X="{-pitch/2}" Y="0"'.encode())
                       .replace(b'X="0.25" Y="0"', f'X="{pitch/2}" Y="0"'.encode()))
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"impedance": IMP}))
    return read_board(source), rules


@pytest.mark.parametrize("names,declared", [(("A", "B"), True), (("USB_DP", "USB_DM"), False),
                                             (("USBD+", "USBD-"), False)])
def test_pair_context_is_not_the_write_selection(tmp_path, names, declared):
    board, _ = _pair(tmp_path, names=names, declared=declared)
    rule = {**IMP, "nets": {names[1]: 90}}  # match only the other lane
    full, gaps = impedance_policies(board, list(names), rule, Policy(), .2, .1)
    assert gaps == {frozenset(names): .2}
    for net in names:
        partial, partial_gaps = impedance_policies(board, [net], rule, Policy(), .2, .1)
        assert partial == {net: full[net]}
        assert partial[net].width == partial[net].min_width == .292
        assert partial_gaps == gaps


def test_declared_pair_gap_is_not_replaced_by_board_floor(tmp_path):
    board, _ = _pair(tmp_path, gap=.34)
    policies, gaps = impedance_policies(board, ["USB_DP"], IMP, Policy(), .2, .1)
    assert gaps == {frozenset({"USB_DP", "USB_DM"}): .34}
    assert policies["USB_DP"].width == round(pair_geometry(90, .21, 4.4, .035, .34, .1)[0], 3)


def test_conflicting_mate_policy_is_refused_in_both_scopes(tmp_path):
    board, _ = _pair(tmp_path)
    bad = {**IMP, "nets": {"USB_DP": 90, "USB_DM": 100}}
    for nets in (["USB_DP"], ["USB_DM", "USB_DP"]):
        with pytest.raises(ValueError, match="conflicting impedance"):
            impedance_policies(board, nets, bad, Policy(), .2, .1)


@pytest.mark.parametrize("overrides", [{"er": float("inf")}, {"height_mm": 0}, {"nets": {"USB_D?": -1}},
                                       {"nets": {"USB_D?": float("nan")}}])
def test_invalid_impedance_is_not_a_fallback_to_signal_width(tmp_path, overrides):
    board, _ = _pair(tmp_path)
    with pytest.raises(ValueError, match="impedance"):
        impedance_policies(board, ["USB_DP"], {**IMP, **overrides}, Policy(), .2, .1)


def test_partial_route_preserves_width_and_never_writes_mate(tmp_path):
    board, rules = _pair(tmp_path)
    before = board.path.read_bytes()
    plan, nets, left = plan_route(board, BOX, nets=["USB_DP"], rules=rules)
    assert nets == ["USB_DP"] and left == [] and plan.edits
    assert {(e["net"], e["width"]) for e in plan.edits} == {("USB_DP", .292)}
    assert [s for s in plan.after.board.segments if s.net == "USB_DM"] == board.segments
    out = tmp_path / "route.json"
    assert main([str(board.path), "--nets", "USB_DP", "--box", "0,0,20,20", "--rules", str(rules),
                 "--out", str(out)]) == 0
    assert json.loads(out.read_text())["edits"] == plan.edits
    assert board.path.read_bytes() == before


@pytest.mark.parametrize("options", [{"width": .100}, {"mate": False}, {"layer": 1}, {"pitch": 1.0}])
def test_incompatible_frozen_mate_blocks_plan_and_cli(tmp_path, options, capsys):
    board, rules = _pair(tmp_path, **options)
    with pytest.raises(ValueError, match="USB_DM"):
        plan_route(board, BOX, nets=["USB_DP"], rules=rules)
    out = tmp_path / "edits.json"
    assert main([str(board.path), "--nets", "USB_DP", "--box", "0,0,20,20", "--rules", str(rules),
                 "--out", str(out)]) == 2
    assert "USB_DM" in capsys.readouterr().err
    assert not out.exists()


def test_per_net_override_cannot_downgrade_pair(tmp_path):
    board, rules = _pair(tmp_path)
    with pytest.raises(ValueError, match="impedance"):
        route(board, ["USB_DP"], BOX, rules=rules, policies={"USB_DP": Policy(width=.1)})
