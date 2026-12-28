"""The route planner may leave a job unfinished, not damage existing copper or change policy."""

import asyncio
import hashlib
import json
import math
import sys
from xml.etree import ElementTree as ET

import pytest

from makepcb import apply, diptrace, router
from easyeda_conv.board_reader import read_board
from makepcb.iteration import Plan, Snapshot
from makepcb.route_guard import guarded_route
from makepcb.synthetic import Pcb


BOX = (0, 0, 20, 20)


def _board(net="SIG"):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: net}, silk=None)
    pcb.comp("R2", "Chip", (16, 8), {1: net, 2: "B"}, silk=None)
    return pcb


def test_a_supply_with_no_way_at_its_width_is_left_open_and_a_thin_one_is_refused(tmp_path):
    pcb = _board("VBUS")
    # The full width cannot pass. A net at the house default has no narrower try: PCB-WIDTH fails any
    # narrower segment of it, so the router leaves it open and the rest of the plan stands.
    for i, (lo, hi) in enumerate([(0, 7.8), (8.2, 20)]):
        pcb.shapes.append(f'<Shape Id="{i}" Type="Rectangle" AllLayers="Y" Layer="Route Keepout">'
                          f'<Points><Point X="9" Y="{lo}"/><Point X="11" Y="{hi}"/></Points></Shape>')
    source = pcb.write(tmp_path)
    out = tmp_path / "proposal.json"
    router.main([str(source), "--out", str(out), "--candidate", str(tmp_path / "candidate.dipxml"),
                 "--box", "0,0,20,20"])
    doc = json.loads(out.read_text())
    assert doc["edits"] == [] and not doc["review"]["rejected"] and doc["review"]["left"] == ["VBUS"]
    # The guard itself still turns down a thin supply, whoever lays it.
    board = read_board(source)
    a, b = (p for p in board.pads if p.net == "VBUS")
    edits = [{"op": "add", "net": "VBUS", "width": 0.25, "via": {"pad": 0.6, "drill": 0.3},
              "points": [list(a.at), list(b.at)], "layers": [board.layer_name(min(a.layers))], "vias": []}]
    before = Snapshot(board, None)
    plan = guarded_route(before, Snapshot(router.apply(board, edits), None), edits, BOX, ["VBUS"], [], 0.25)
    assert plan.rejected and plan.review["issues"][0]["gate"] == "PCB-WIDTH"
    assert plan.review["attempted_copper"]["VBUS"]["supply_required_mm"] == 0.5


def test_a_supply_takes_a_short_neck_into_a_narrow_pin_and_keeps_its_width_beyond(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10.25), {1: "A", 2: "VBUS"}, silk=None)
    pcb.comp("U1", "Qfn", (10, 10), {1: "VBUS", 2: "X"}, silk=None)
    board = read_board(pcb.write(tmp_path))
    plan, _nets, left = router.plan_route(board, BOX, nets=["VBUS"])
    assert not plan.rejected and left == []
    widths = sorted({edit["width"] for edit in plan.edits})
    assert widths == [0.25, 0.5]
    pin = next(p for p in board.pads if (p.owner, p.number) == ("U1", "1"))
    for edit in plan.edits:
        if edit["width"] < 0.5:        # the neck stands on the pin and stays within the gate's 1 mm of it
            assert all(math.dist(point, pin.at) <= 1.0 for point in edit["points"])


def test_route_refills_other_nets_and_preserves_existing_pad_pairs(tmp_path):
    # A perfectly clean SIG trace closes one open and creates one new open,
    # completely outside the route's net list and partly outside the box.
    pcb = _board()
    pcb.comp("R3", "Chip", (10, 4), {1: "GND", 2: "C"}, silk=None)
    pcb.comp("R4", "Chip", (10, 14), {1: "GND", 2: "D"}, silk=None)
    pcb.pour(0, box=(7, 2, 13, 16), spoke="Direct")
    board = read_board(pcb.write(tmp_path))
    plan, nets, left = router.plan_route(board, (0, 0, 20, 10), nets=["SIG"])
    assert nets == left == ["SIG"] and plan.before is plan.after
    assert not plan.edits and plan.rejected
    assert plan.review["before"]["PCB-UNROUTED"] == plan.review["attempted"]["PCB-UNROUTED"]
    issue, = plan.review["issues"]
    assert issue["gate"] == "PCB-UNROUTED" and issue["objects"] == ["GND", "R3.1", "R4.1"]
    assert issue["at_mm"] == [9, 14]
    with pytest.raises(ValueError, match="rejected"):
        diptrace.candidate(plan, tmp_path / "bad.dipxml")


def test_partial_progress_despite_existing_open_and_not_run(tmp_path):
    pcb = _board()
    pcb.comp("R3", "Chip", (14, 16), {1: "SIG", 2: "C"}, silk=None)
    rules = tmp_path / "rules.json"
    rules.write_text('{"fab":"none","joined_inside":["UNKNOWN"]}')
    board = read_board(pcb.write(tmp_path))
    plan, _, left = router.plan_route(board, (0, 0, 20, 10), rules=rules)
    assert left == [] and plan.edits and not plan.rejected
    assert plan.review["attempted"]["PCB-FABLIMITS"]["status"] == "NOT_RUN"
    assert {f.measured for f in plan.before.connectivity.findings if f.where == "board"} == {3}
    assert {f.measured for f in plan.after.connectivity.findings if f.where == "board"} == {2}
    assert plan.review["box_mm"] == [0, 0, 20, 10]


def test_stale_rules_and_modified_saved_edits_are_refused(tmp_path):
    path = _board().write(tmp_path)
    out, dest = tmp_path / "plan.json", tmp_path / "out.dipxml"
    rules = tmp_path / "rules.json"
    rules.write_text('{"fab":{"trace_mm":0.2}}')
    original = rules.read_bytes()
    plan, _, _ = router.plan_route(read_board(path), BOX, rules=rules)
    assert plan.edits and plan.edits[0]["width"] == 0.25   # the signal width, above the fab's 0.2
    doc = plan.document()
    assert doc["rules_sha256"] == hashlib.sha256(original).hexdigest()
    out.write_text(json.dumps(doc))
    job = path, out, dest, tmp_path / "checkpoints"
    with pytest.raises(ValueError, match="--rules"):
        apply.apply_saved(*job)
    rules.write_text('{"fab":{"trace_mm":0.15}}')
    with pytest.raises(ValueError, match="rules changed"):
        apply.apply_saved(*job, rules=rules)
    with pytest.raises(ValueError, match="rules changed"):
        diptrace.candidate(plan, dest)
    rules.write_bytes(original)
    doc["edits"][0]["width"] = 0.15
    out.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="proposal changed"):
        apply.apply_saved(*job, rules=rules)
    with pytest.raises(ValueError, match="proposal changed"):
        plan.document()
    assert not dest.exists() and not job[3].exists()


def test_saved_noop_requires_the_original_rules_even_when_relocated(tmp_path):
    path = Pcb().write(tmp_path)
    out, dest = tmp_path / "plan.json", tmp_path / "out.dipxml"
    rules = tmp_path / "rules.json"
    rules.write_text('{"fab":"none"}')
    plan, _, _ = router.plan_route(read_board(path), BOX, rules=rules)
    out.write_text(json.dumps(plan.document()))
    moved = rules.rename(tmp_path / "moved.json")
    assert apply.main([str(path), "--plan", str(out), "--candidate", str(dest), "--rules", str(moved),
                       "--checkpoint", str(tmp_path / "state")]) == 0
    assert dest.read_bytes() == path.read_bytes()


def test_saved_proposal_survives_javascript_number_roundtrip(tmp_path):
    from makepcb.iteration import proposal_digest

    path = _board().write(tmp_path)
    plan, _, _ = router.plan_route(read_board(path), (-0., 0., 20., 20.))
    doc = json.loads(json.dumps(plan.document()), parse_float=lambda s: (
        int(float(s)) if float(s).is_integer() else float(s)))

    def digest():
        return proposal_digest(doc["source_sha256"], doc["routing_policy_sha256"], doc["rules_sha256"],
                               doc["edits"], doc["review"])

    assert digest() == doc["proposal_sha256"]
    doc["edits"][0]["points"][0][0] += .0001
    assert digest() != doc["proposal_sha256"]


def test_readback_rejects_per_net_policy_change_even_at_equal_clearance(tmp_path, monkeypatch):
    path = _board().write(tmp_path)
    root = ET.parse(path)
    root.find("Board/Nets/Net").set("NetClass", "1")
    root.write(path)
    board = read_board(path)
    before = Snapshot(board)
    plan = Plan(before, before, [{"net": "SIG"}])

    async def swapped_class(plan, work, output, command, timeout):
        xml = ET.parse(output)
        xml.find("Board/Nets/Net").set("NetClass", "2")
        xml.write(output)
        changed = read_board(output)
        assert changed.class_clearance == board.class_clearance and diptrace._copper(changed) == diptrace._copper(board)
        return changed.source_sha256

    monkeypatch.setattr(diptrace, "_apply", swapped_class)
    candidate = tmp_path / "bad.dipxml"
    with pytest.raises(ValueError, match="routing policy"):
        diptrace.candidate(plan, candidate)
    assert not candidate.exists()


def test_explicit_rules_fail_closed_on_invalid_json(tmp_path):
    path, rules = _board().write(tmp_path), tmp_path / "rules.json"
    out = tmp_path / "bad.json"
    for content in ("[{}]", '{"fab":'):
        rules.write_text(content)
        assert router.main([str(path), "--out", str(out), "--box", "0,0,20,20", "--rules", str(rules)]) != 0
        assert not out.exists()


def test_real_mcp_route_tool_reports_rejected_attempt_without_edits(tmp_path):
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    path = _board().write(tmp_path)

    async def check():
        params = mcp.StdioServerParameters(command=sys.executable,
                                           args=["-c", "from makepcb.mcp_server import main; main()"])
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as client:
            await client.initialize()
            result = await client.call_tool("plan_route", {"path": str(path), "box": "0,0,20,20", "width": 0.12})
            assert not result.isError
            payload = json.loads(result.content[0].text)
            assert payload["left"] == ["SIG"] and payload["acceptance"] is False
            assert payload["plan"]["edits"] == [] and payload["plan"]["review"]["rejected"]
            assert "PCB-FAB" in {issue["gate"] for issue in payload["plan"]["review"]["issues"]}
            assert "rejected PCB-FAB" in payload["diagnostics"][-1]

    asyncio.run(check())


def test_preview_applies_named_plane_rules_to_fresh_fill(tmp_path):
    pcb = Pcb()
    pcb.layer_names = ["Top", "L2", "L3", "Bottom"]
    pcb.diff_pairs = [("USB_P", "USB_N")]
    for net, y in (("USB_P", 10), ("USB_N", 10.5)):
        pcb.trace(net, [(3, y), (17, y, 0, .2)])
    pcb.pour(1, net="VBUS")
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text('{"reference_planes":{"L2":["GND"]}}')
    assert not any(g == "PCB-REFPLANE" for g, _ in Snapshot(board).blockers)
    assert any(g == "PCB-REFPLANE" for g, _ in Snapshot(board, rules).blockers)
