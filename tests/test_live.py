import asyncio
import json
import math
from types import SimpleNamespace

import pytest

from makepcb import live, routing


def trace(net="VBUS", layer="F.Cu", width=0.1):
    return {"net_name": net, "layer": layer, "type": "track", "width_mm": width,
            "start": {"x_mm": 0, "y_mm": 0}, "end": {"x_mm": 2, "y_mm": 1}}


def test_routing_gates_measure_real_arcs():
    item = trace("USB_D+")
    item.update(type="arc", end={"x_mm": 2, "y_mm": 0}, mid={"x_mm": 1, "y_mm": 1})
    angles, width, pairs = routing.check({"tracks": [item, trace()]}, {"USB_D-"})
    assert (angles.status, width.status, pairs.status) == ("REMARK", "FAIL", "FAIL")
    assert pairs.numbers["lengths_mm"]["USB_D+ / USB_D-"] == [round(math.pi, 3), 0]


def test_scalar_current_changes_width_verdict(tmp_path):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"nets": {"MOTOR": 3.0}}))
    results = routing.check({"tracks": [trace("MOTOR", width=0.5)]}, {"MOTOR"}, rules)
    assert results[1].findings[0].limit > 0.5


class Session:
    def __init__(self, replies):
        self.replies = replies
        self.called = []

    async def list_tools(self, cursor=None):
        return SimpleNamespace(nextCursor=None, tools=[SimpleNamespace(name=n) for n in self.replies])

    async def call_tool(self, name, arguments, **kwargs):
        self.called.append((name, arguments))
        return SimpleNamespace(isError=False, structuredContent=None,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.replies[name]))])


def test_altium_truncated_violations_and_mils():
    session = Session({"pcb_run_drc": {"violation_count": 101, "violations": [
        {"description": "clearance", "x_mils": 100, "y_mils": 20}]}})
    result, = asyncio.run(live.check_session(session))
    assert result.status == "FAIL" and result.numbers["reported_violations"] == 101
    assert next(f.at for f in result.findings if f.at) == pytest.approx((2.54, 0.508))


def test_easyeda_native_failure_and_partial_connectivity():
    session = Session({"pcb_read": {"units": "mm", "components": [], "tracks": ["VBUS L1 0,0→2,1 w0.1"],
                                    "routing": {"tracks": 1}},
                       "pcb_drc": {"drc": {"error": "editor timed out"},
                                   "connectivity": {"shorts": [], "unroutedConnections": 1}}})
    gates = asyncio.run(live.check_session(session))
    assert {g.id: g.status for g in gates} == {
        "PCB-ANGLES": "REMARK", "ROUTE-MIN-WIDTH": "FAIL", "PCB-DIFFPAIR": "PASS",
        "EASYEDA-DRC": "NOT_RUN", "EASYEDA-CONNECTIVITY": "FAIL"}
    assert session.called == [("pcb_read", {"tracks": True, "pads": True}), ("pcb_drc", {})]


def test_kicad_read_only_server():
    session = Session({"list_tracks": {"tracks": []}, "list_nets": {"nets": []}})
    results = asyncio.run(live.check_session(session))
    assert results[-1].status == "NOT_RUN"


def test_ambiguous_or_inconsistent_results_do_not_pass():
    with pytest.raises(ValueError):
        asyncio.run(live.check_session(Session({"list_tracks": {}, "list_nets": {}, "pcb_run_drc": {}})))
    with pytest.raises(ValueError):
        asyncio.run(live.check_session(Session({"pcb_run_drc": {"violation_count": 0, "violations": [1]}})))


def test_schematic_reference_checks_across_formats_and_sheets(tmp_path):
    import struct
    from makepcb import altium, run_gates

    def row(text):
        value = text.encode() + b"\0"
        return struct.pack("<I", len(value)) + value

    data = b"".join(map(row, ["|HEADER=Protel for Windows", "|RECORD=1|LibReference=R",
                              "|RECORD=34|OwnerIndex=0|Text=R1", "|RECORD=1|LIBREFERENCE=R",
                              "|RECORD=34|OWNERINDEX=2|TEXT=R1"]))
    assert [f.objects for f in altium.components(data).findings] == [("R1", "R")]
    with pytest.raises(ValueError, match="length"):
        altium.components(data[:-1])
    shape = "LIB~x#@$P~pin#@$" + "~".join(["T", "P", *([""]*10), "R1"])
    sheet = {"head": {"docType": "1"}, "shape": [shape]}
    path = tmp_path / "project.json"
    path.write_text(json.dumps({"schematics": [{"dataStr": sheet}, {"dataStr": json.dumps(sheet)}]}))
    gates = run_gates(path)
    assert gates[0].status == "FAIL" and gates[0].findings[0].objects == ("R1",)
    assert gates[-1].status == "NOT_RUN"


def test_unconfirmed_altium_drc_stays_not_run():
    session = Session({"pcb_run_drc": {"violation_count": 0, "violations": [], "drc_confirmed": False}})
    gate, = asyncio.run(live.check_session(session))
    assert gate.status == "NOT_RUN"


def test_nested_stdio_active_board(tmp_path):
    import sys
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client
    cad = tmp_path / "cad.py"
    cad.write_text(
        'from mcp.server.fastmcp import FastMCP\nserver = FastMCP("CAD")\n'
        '@server.tool()\ndef pcb_run_drc() -> dict:\n'
        '    return {"violation_count": 1, "violations": [{"description":"short"}]}\n'
        'server.run(transport="stdio")\n')

    async def run():
        params = mcp.StdioServerParameters(command=sys.executable, args=[
            "-c", "from makepcb.mcp_server import main; main()", "--profile", "altium",
            "--cad-stdio", sys.executable, str(cad)])
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as session:
            await session.initialize()
            result = await session.call_tool("check_active_board", {})
            assert not result.isError
            report = json.loads(result.content[0].text)
            assert report["verdict"] == "FAIL"
            assert report["gates"][0]["findings"][0]["message"] == "short"
    asyncio.run(run())
