"""Planning makes edits, not an acceptance report."""

import json
from collections import Counter
from pathlib import Path

from makepcb import board_gates as gates, cleanup, iteration, router
from makepcb.board_reader import read_board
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
    assert calls == {"refill": 2, "unrouted": 2, "stub": 2, "clearance": 2, "fab_limits": 2}


def test_rollback_checks_the_smaller_plan_and_stops_at_its_budget(tmp_path, monkeypatch):
    board = read_board(Pcb().write(tmp_path))
    # 'A' must not match 'AA' by substring, and duplicate findings must not collapse.
    edits = [{"net": net, "old": [], "new": []} for net in ("A", "AA")]
    trials = []

    def apply(_board, proposal):
        trials.append([e["net"] for e in proposal])
        return trials[-1]

    def blockers(snapshot):
        defect = ("PCB-VIAS", Finding("board", ("AA",), "disconnected"))
        return Counter({defect: 1 if snapshot.board is board or "AA" not in snapshot.board else 2})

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
    assert json.loads(out.read_text())["edits"][0]["net"] == "SIG"
    # The rules warning still appears in both counts. It was never routed.
    line = next(line for line in capsys.readouterr().out.splitlines() if "PCB-UNROUTED" in line)
    assert line.split() == ["PCB-UNROUTED", "FAIL", "2", "->", "FAIL", "1"]
