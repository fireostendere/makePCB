import asyncio
import json
import sys
from pathlib import Path

import pytest

from makepcb import main, run_gates

DESIGN = {"schema": "makepcb.netlist.v1", "components": ["J1", "R1"],
          "nets": [{"name": "A", "pins": [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "2"}]}]}


@pytest.mark.parametrize("content", [
    json.dumps(DESIGN),
    "[\nJ1\nHDR\n\n]\n[\nR1\n0603\n10k\n]\n(\nRENAMED\nJ1-1\nR1-2\n)",
    "*PADS-PCB*\n*PART*\nJ1 HDR\nR1 0603\n*NET*\n*SIGNAL* RENAMED\nJ1.1 R1.2\n*END*",
    '<export><components><comp ref="J1"/><comp ref="R1"/></components><nets><net name="RENAMED">'
    '<node ref="J1" pin="1"/><node ref="R1" pin="2"/></net></nets></export>',
])
def test_cross_format_parity_and_coverage(tmp_path, content):
    path, ref = tmp_path / "board.net", tmp_path / "ref.json"
    path.write_text(content)
    ref.write_text(json.dumps(DESIGN))
    gates = run_gates(path, schematic=ref)
    assert [(g.id, g.status) for g in gates] == [
        ("NET-INTEGRITY", "PASS"), ("NET-PARITY", "PASS"), ("CAD-NATIVE", "NOT_RUN")]
    assert main([str(path), "--json"]) == 1
    assert main([str(path), "--offline", "--json"]) == 0


def test_conflicting_pin_and_reference_mismatch_block_offline(tmp_path):
    ref, path = tmp_path / "ref.json", tmp_path / "bad.net"
    ref.write_text(json.dumps(DESIGN))
    path.write_text("[\nJ1\n]\n(\nA\nJ1-1\n)\n(\nB\nJ1-1\n)")
    assert [g.status for g in run_gates(path, schematic=ref)] == ["FAIL", "FAIL", "NOT_RUN"]
    assert main([str(path), "--offline"]) == 1


@pytest.mark.parametrize("content", ["[\nR1", "*PADS-PCB*\n*PART*\nR1 0603", '{"schema":"other"}'])
def test_invalid_exports_are_input_errors(tmp_path, content):
    path = tmp_path / "design.net"
    path.write_text(content)
    assert main([str(path)]) == 2


def test_adapter_entry_point(monkeypatch, tmp_path):
    from makepcb import GateResult
    from makepcb import run

    class Plugin:
        def load(self):
            return lambda path, **opts: [GateResult("CAD-CHECK", path.name).close()]

    monkeypatch.setattr(run, "entry_points",
                        lambda *, group, name: [Plugin()] if (group, name) ==
                        ("makepcb.adapters", "example") else [])
    assert run_gates(tmp_path / "a.eda", adapter="example")[0].id == "CAD-CHECK"


def test_mcp_client_checks_and_plans(tmp_path):
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    async def call():
        params = mcp.StdioServerParameters(command=sys.executable, args=[
            "-c", "from makepcb.mcp_server import main; main()"])
        path = tmp_path / "design.json"
        path.write_text(json.dumps(DESIGN))
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as client:
            await client.initialize()
            assert {t.name for t in (await client.list_tools()).tools} == {
                "check_design", "check_netlist", "check_routing", "inspect_impact",
                "plan_cleanup", "plan_route", "plan_schematic",
                "spice_evidence", "spice_run", "spice_scenarios",
                "observe_route", "enumerate_actions", "simulate_action", "verify_candidate", "apply_verified"}
            for name, args in [("check_design", {"path": str(path)}), ("check_netlist", {"design": DESIGN})]:
                result = await client.call_tool(name, {**args, "offline": True})
                assert not result.isError
                assert json.loads(result.content[0].text)["verdict"] == "PASS"
            from makepcb.synthetic import Pcb, Sch
            sch = Sch()
            sch.part("R1", "TwoPin", (0, 0), [None, "SIG"])
            sch.part("R2", "TwoPin", (20, 0), ["SIG", None])
            design = sch.write(tmp_path)
            result = await client.call_tool("plan_schematic", {"path": str(design)})
            assert not result.isError
            preview = json.loads(result.content[0].text)
            assert preview["acceptance"] is False and preview["requests"][0]["net"] == "SIG"
            assert design.read_bytes() == sch.xml()
            pcb = Pcb()
            pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
            pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)
            board = pcb.write(tmp_path)
            original = board.read_bytes()
            args = {"path": str(board), "box": "0.5,0.5,19.5,19.5"}
            result = await client.call_tool("plan_route", args)
            assert not result.isError
            preview = json.loads(result.content[0].text)
            assert preview["acceptance"] is False and preview["nets"] == ["SIG"] and preview["left"] == []
            assert preview["plan"]["edits"][0]["op"] == "add"
            assert preview["before"]["PCB-UNROUTED"] == ["FAIL", 1]
            assert preview["after"]["PCB-UNROUTED"] == ["PASS", 0]
            result = await client.call_tool("plan_route", {**args, "local_only": True, "local_budget": 3})
            assert not result.isError
            bounded = json.loads(result.content[0].text)
            assert bounded["left"] == ["SIG"] and bounded["plan"]["edits"] == []
            assert any("expanded=6" in line for line in bounded["diagnostics"])
            assert board.read_bytes() == original
            result = await client.call_tool("inspect_impact", {
                "before": str(board), "after": str(board), "parity": True})
            assert not result.isError
            impact = json.loads(result.content[0].text)
            assert impact["mode"] == "unchanged" and impact["connectivity"]["full_parity"] == "PASS"
            result = await client.call_tool("plan_cleanup", args)
            assert not result.isError
            assert json.loads(result.content[0].text)["plan"]["edits"] == []
            result = await client.call_tool("plan_cleanup", {**args, "prune_nets": ["SIG"]})
            assert not result.isError
            assert json.loads(result.content[0].text)["plan"]["edits"] == []
    asyncio.run(call())


@pytest.mark.parametrize(("ext", "action"), [(".kicad_pcb", "drc"), (".kicad_sch", "erc")])
def test_native_kicad_violations_are_blocking(monkeypatch, tmp_path, ext, action):
    from subprocess import CompletedProcess
    from makepcb import kicad

    violation = {"items": [{"description": "J1.1"}], "description": "missing connection"}

    def run(args, **kwargs):
        assert args[2] == action and "--exit-code-violations" in args
        data = ({"violations": [], "unconnected_items": [violation], "schematic_parity": []}
                if action == "drc" else {"sheets": [{"path": "/", "violations": [violation]}]})
        Path(args[args.index("-o") + 1]).write_text(json.dumps(data))
        return CompletedProcess(args, 5, b"", b"")

    monkeypatch.setattr(kicad.subprocess, "run", run)
    gate, = kicad.native(tmp_path / ("example" + ext))
    assert gate.status == "FAIL" and gate.findings[0].objects == ("J1.1",)
