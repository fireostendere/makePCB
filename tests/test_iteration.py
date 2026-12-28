"""Planning makes edits, not an acceptance report."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from makepcb import board_gates as gates, cleanup, iteration, router
from easyeda_conv.board_reader import read_board
from makepcb.model import Finding
from makepcb.synthetic import Pcb


def test_cleanup_preview_reuses_the_two_copper_revisions(tmp_path, monkeypatch):
    board = read_board(Path(__file__).parent / "fixtures" / "attiny85-arduino-clone-pcb.dipxml")
    full = gates.run_board_gates(board, refill=True)
    protected = {"PCB-UNROUTED", "PCB-STUB", "PCB-VIAS", "PCB-CLEARANCE", "PCB-FABLIMITS",
                 "PCB-THERMAL", "PCB-DIFFPAIR", "PCB-REFPLANE", "PCB-VIAINPAD"}
    expected = Counter((g.id, f) for g in full if g.id in protected for f in g.findings)
    calls = Counter()

    def count(fn):
        def measured(*args, **kwargs):
            calls[fn.__name__] += 1
            return fn(*args, **kwargs)
        return measured

    monkeypatch.setattr(iteration, "refill", count(iteration.refill))
    for name in ("unrouted", "stub", "clearance", "fab_limits", "native", "sliver", "netlist"):
        monkeypatch.setattr(gates, name, count(getattr(gates, name)))
    plan = cleanup.plan_cleanup(board)
    assert plan.edits and plan.before.blockers == expected
    assert not (plan.after.blockers - expected)
    out = tmp_path / "edits.json"
    plan.write(out, "cleanup")
    preview = plan.preview()
    assert json.loads(out.read_text()) == preview["plan"]
    assert preview["after"]["PCB-ANGLES"][1] < preview["before"]["PCB-ANGLES"][1]
    assert not (set(gates.via_joint(plan.after.layout).findings) - set(gates.via_joint(plan.before.layout).findings))
    assert calls == {"refill": 2, "unrouted": 2, "stub": 2, "clearance": 2, "fab_limits": 2}


def test_cleanup_rejects_a_safe_but_neutral_simplification(tmp_path):
    # One redundant point, no change to either the copper checks or the score.
    pcb = Pcb()
    pcb.trace("C", [(1, 8), (2, 8, 0, 0.25), (5, 8, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    run, = cleanup.runs(board)[0]
    new = cleanup.clean_run(cleanup.FabSpace(board, {}), run, [])
    assert new == [(1, 8), (5, 8)]
    edits = [{"net": run.net, "layer": board.layer_name(run.layer), "width": run.width,
              "old": run.points, "new": new}]
    assert cleanup.verified(board, edits, None) == edits
    assert iteration.Snapshot(cleanup.apply(board, edits)).score == iteration.Snapshot(board).score
    assert cleanup.plan_cleanup(board).edits == []


def test_rollback_checks_the_smaller_plan_and_stops_at_its_budget(tmp_path, monkeypatch):
    board = read_board(Pcb().write(tmp_path))
    # 'A' must not match 'AA' by substring, and duplicate findings must not collapse.
    edits = [{"net": net, "old": [], "new": []} for net in ("A", "AA")]
    trials = []

    def apply(_board, proposal):
        trials.append([e["net"] for e in proposal])
        return replace(_board, stats={"proposed": trials[-1]})

    def blockers(snapshot):
        defect = ("PCB-VIAS", Finding("board", ("AA",), "disconnected"))
        return Counter({defect: 2 if "AA" in snapshot.board.stats.get("proposed", []) else 1})

    monkeypatch.setattr(cleanup, "apply", apply)
    monkeypatch.setattr(iteration.Snapshot, "blockers", property(blockers))
    assert cleanup.verified(board, edits, None, rounds=0) == []
    assert trials == [["A", "AA"]]
    trials.clear()
    assert cleanup.verified(board, edits, None, rounds=1) == edits[:1]
    assert trials == [["A", "AA"], ["A"]]


def test_route_cli_discovers_only_open_nets_and_reuses_final_connectivity(tmp_path, monkeypatch, capsys):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)
    board = pcb.write(tmp_path)
    rules = tmp_path / "rules.json"
    rules.write_text('{"joined_inside":["MISSING"]}')  # a rules finding, not a net
    original = router._in_pieces
    calls = []

    def pieces(*args):
        calls.append(args[2])
        return original(*args)

    monkeypatch.setattr(router, "_in_pieces", pieces)
    out = tmp_path / "route.json"
    assert router.main([str(board), "--out", str(out), "--box", "0,0,20,20", "--rules", str(rules)]) == 0
    assert calls == [["SIG"]]
    edit = json.loads(out.read_text())["edits"][0]
    assert (edit["net"], edit["width"]) == ("SIG", 0.25)  # the board's one signal width (PCB-WIDTH), above MinTrace
    # The rules warning still appears in both counts. It was never routed.
    line = next(line for line in capsys.readouterr().out.splitlines() if "PCB-UNROUTED" in line)
    assert line.split() == ["PCB-UNROUTED", "FAIL", "2", "->", "FAIL", "1"]

def test_pattern_library_sibling_and_missing_geometry(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    path = pcb.write(tmp_path)
    original = read_board(path)
    root = ET.parse(path).getroot()
    lib = root.find("Library")
    patterns = lib.find("Library")
    lib.remove(patterns)
    root.append(patterns)
    path.write_bytes(ET.tostring(root))
    assert len(original.pads) == 2 and read_board(path).pads == original.pads
    root.remove(patterns)
    path.write_bytes(ET.tostring(root))
    with pytest.raises(ValueError, match="component without pattern"):
        cleanup.plan_cleanup(read_board(path))


def test_undrilled_via_is_still_a_run_boundary(tmp_path):
    pcb = Pcb()
    pcb.trace("C", [(1, 8), (2, 8, 0, 0.25, "via"), (5, 8, 0, 0.25)])
    board = read_board(pcb.write(tmp_path))
    assert not board.pads[0].drilled
    assert len(cleanup.runs(board)[0]) == 2

def test_plane_copper_stays_in_model_but_is_not_a_trace_target(tmp_path):
    pcb = Pcb()
    pcb.layer_names = ["Top", "Inner", "Bottom"]
    pcb.trace("GND", [(1, 8), (2, 8, 1, 0.25), (5, 8, 1, 0.25)])
    path = pcb.write(tmp_path)
    xml = ET.parse(path)
    xml.findall("Board/CopperLayers/Lay")[1].set("Type", "Plane")
    xml.write(path)
    board = read_board(path)
    assert board.plane_layers == {1} and len(board.segments) == 2
    assert cleanup.clean(board) == [] and router.rip(board, (0, 0, 20, 20)) == []


def test_candidate_noop_stale_board_and_exclusive_output(tmp_path):
    from makepcb.diptrace import candidate

    path = Pcb().write(tmp_path)
    original = path.read_bytes()
    plan = cleanup.plan_cleanup(read_board(path))
    output = tmp_path / "candidate.dipxml"
    assert not plan.edits
    assert candidate(plan, output) == plan.before.board.source_sha256
    assert output.read_bytes() == original
    with pytest.raises(FileExistsError):
        candidate(plan, output)
    path.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="changed after planning"):
        candidate(plan, tmp_path / "stale.dipxml")
    assert not (tmp_path / "stale.dipxml").exists()


def test_unconfirmed_or_mismatched_candidate_is_not_published(tmp_path, monkeypatch):
    from makepcb import diptrace

    async def refused(*args):
        raise ValueError("rejected")

    async def mismatch(plan, *args):
        return plan.before.board.source_sha256  # old file rather than proposed geometry

    pcb = Pcb()
    pcb.trace("C", [(1, 8), (2, 8, 0, 0.25), (2, 10, 0, 0.25)])
    path = pcb.write(tmp_path)
    original = path.read_bytes()
    plan = cleanup.plan_cleanup(read_board(path))
    assert plan.edits
    out = tmp_path / "no.dipxml"
    for adapter, reason in [(refused, "rejected"), (mismatch, "readback")]:
        monkeypatch.setattr(diptrace, "_apply", adapter)
        with pytest.raises(ValueError, match=reason):
            diptrace.candidate(plan, out)
        assert not out.exists() and path.read_bytes() == original


def test_candidate_launch_limits_the_environment(tmp_path, monkeypatch):
    from makepcb.diptrace import private_environment

    for name in ("WORKSPACE", "ALLOWED_ROOTS", "STATE_DIR", "JAVA", "TOKEN"):
        monkeypatch.setenv("DIPTRACE_MCP_" + name, "external")
    monkeypatch.setenv("DIPTRACE_MCP_POLICY", "review")
    monkeypatch.setenv("DIPTRACE_MCP_MAX_DOCUMENT_BYTES", "65536")
    env = private_environment(tmp_path)
    assert env["DIPTRACE_MCP_POLICY"] == "review"
    assert env["DIPTRACE_MCP_MAX_DOCUMENT_BYTES"] == "65536"
    assert env["DIPTRACE_MCP_WORKSPACE"] == str(tmp_path)
    assert env["DIPTRACE_MCP_STATE_DIR"] == str(tmp_path / "state")
    assert "external" not in env.values()


@pytest.mark.parametrize("read_only", [False, True])
def test_diptrace_mcp_round_trip_on_real_export(tmp_path, read_only):
    import os
    import shutil

    command = os.environ.get("MAKEPCB_TEST_DIPTRACE_MCP")
    if not command:
        pytest.skip("set MAKEPCB_TEST_DIPTRACE_MCP to an absolute diptrace-mcp executable with geometry")
    path = tmp_path / "input.dipxml"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "attiny85-arduino-clone-pcb.dipxml", path)
    original = path.read_bytes()
    out = tmp_path / "edits.json"
    revised = tmp_path / "revised.dipxml"
    args = [str(path), "--out", str(out), "--candidate", str(revised), "--diptrace-stdio", command]
    if read_only:
        import subprocess
        import sys

        result = subprocess.run([sys.executable, "-m", "makepcb.cleanup", *args],
                                env={**os.environ, "DIPTRACE_MCP_POLICY": "read_only"},
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 2
        assert "read_only" in result.stderr and "SAFETY_GATE" in result.stderr
        assert json.loads(out.read_text())["edits"]  # the plan ran; CAD refused the write
        assert path.read_bytes() == original and not revised.exists()
        return
    assert cleanup.main(args) == 0 and path.read_bytes() == original
    assert json.loads(out.read_text())["edits"] and revised.read_bytes() != original
    assert cleanup.main(args) == 2  # a second call does not overwrite the candidate
    # The new waypoints on this export can let the next pass remove a zigzag.
    # A neutral follow-up is forbidden; an improving one must survive CAD readback.
    before = iteration.Snapshot(read_board(path))
    follow = cleanup.plan_cleanup(read_board(revised))
    assert follow.before.score < before.score
    assert not (follow.before.blockers - before.blockers)
    if follow.edits:
        from makepcb.diptrace import candidate

        saved = revised.read_bytes()
        second = tmp_path / "second.dipxml"
        assert follow.after.score < follow.before.score
        assert not (follow.after.blockers - follow.before.blockers)
        candidate(follow, second, [command])
        final = cleanup.plan_cleanup(read_board(second))
        assert final.before.workmanship == follow.after.workmanship
        assert final.before.blockers == follow.after.blockers
        assert final.edits == []  # fixed point on this fixture
        assert revised.read_bytes() == saved and path.read_bytes() == original
