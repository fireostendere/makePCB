"""Drawing is not sign-off. Keep electrical intent fixed even under bad CAD replies."""

import asyncio
import json
import os
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path

import pytest

from makepcb import run_gates, wire
from makepcb.run import blocking
from makepcb.synthetic import Sch, complete_schematic, contract

ATTINY = Path(__file__).parent / "fixtures" / "attiny85-arduino-clone.dchxml"


def _open_mid(tmp_path):
    design = complete_schematic()
    design.nets["MID"]["wires"].clear()
    return design.write(tmp_path)


def test_request_is_a_drawing_not_an_audit(tmp_path, monkeypatch):
    source = _open_mid(tmp_path)
    data = source.read_bytes()
    monkeypatch.setattr(wire.gates, "run_schematic_gates", lambda *_: pytest.fail("full audit"))
    monkeypatch.setattr(wire.gates, "native", lambda *_: pytest.fail("native acceptance"))
    plan = wire.plan_schematic(source)
    assert plan["acceptance"] is False and not plan["left_count"]
    seed, = plan["requests"]
    assert seed["net"] == "MID"
    assert seed["start"] == {"type": "Pin", "refdes": "R1", "pin": 1}
    assert seed["end"] == {"type": "Pin", "refdes": "R2", "pin": 0}
    assert [p["x"] for p in seed["points"]] == pytest.approx([5.08, 14.92])
    assert source.read_bytes() == data
    with pytest.raises(ValueError, match="unknown schematic nets"):
        wire.plan_schematic(source, ["MISSING"])
    assert wire.plan_schematic(source, ["GND"])["requests"] == []


def test_ambiguous_or_occupied_pins_stay_manual(tmp_path):
    sch = Sch()
    sch.part("R1", "TwoPin", (0, 0), ["NC", "PORT"])
    sch.part("R2", "TwoPin", (20, 0), ["NC", "OTHER_SHEET"])
    sch.part("NET1", "Arrow", (30, 0), ["PORT"])
    sch.part("R3", "TwoPin", (30, 10), ["OTHER_SHEET", "STALE"], sheet=1)
    sch.part("R4", "TwoPin", (40, 10), ["STALE", "FOREIGN"])
    sch.part("R5", "TwoPin", (60, 10), ["FOREIGN", "MULTI"])
    sch.part("R6", "TwoPin", (80, 10), ["MULTI", "MULTI"])
    sch.parts[0] = sch.parts[0].replace('NetId="0"', 'NetId="0" NotConnected="Y"')
    sch.nets["STALE"]["pins"].pop()
    sch.wire("BROKEN", [(45.08, 10), (50, 10)], ("Pin", 4, 1), ("Free",))
    plan = wire.plan_schematic(sch.write(tmp_path))
    assert not plan["requests"]
    assert {row["net"] for row in plan["left"]} == set(sch.nets)
    # The shipped multi-sheet export has contradictory membership, not permission
    # to change the netlist to match where the symbols happen to be.
    original = wire.plan_schematic(ATTINY)
    assert not original["requests"] and original["left_count"] > 0


def test_batch_budget_and_literal_mcp_names(tmp_path):
    sch = Sch()
    for i in range(wire.MAX_REQUESTS + wire.MAX_ISSUES + 1):
        sch.part(f"R{i}", "TwoPin", (0, i * 10), [None, f"xml-id:{i}"])
        sch.part(f"C{i}", "TwoPin", (20, i * 10), [f"xml-id:{i}", None])
    plan = wire.plan_schematic(sch.write(tmp_path))
    assert len(plan["requests"]) == wire.MAX_REQUESTS
    assert plan["requests"][0]["net"] == "name:xml-id:0"
    assert len(plan["left"]) == wire.MAX_ISSUES < plan["left_count"]


def test_noop_skips_cad_and_cannot_overwrite(tmp_path):
    path = complete_schematic().write(tmp_path)
    data = path.read_bytes()
    out, candidate = tmp_path / "plan.json", tmp_path / "new.dchxml"
    args = [str(path), "--out", str(out), "--candidate", str(candidate),
            "--diptrace-stdio", "this-command-must-not-run"]
    assert wire.main(args) == 0
    assert not json.loads(out.read_text())["requests"] and not candidate.exists()
    assert wire.main([str(path), "--out", str(path)]) == 2
    assert wire.main([str(path), "--out", str(out)]) == 2
    assert path.read_bytes() == data


def test_rejected_preview_never_commits_or_retries(tmp_path, monkeypatch):
    source = _open_mid(tmp_path)
    plan = wire.plan_schematic(source)
    calls = []

    async def call(_session, tool, **args):
        calls.append(tool)
        if tool == "plan_add_wire":
            return {"document": {"sha256": plan["source_sha256"]}, "result": {
                "accept_route": True, "selected": {"operation": {"kind": "add_wire", **args}}}}
        if tool == "preview_transaction":
            return {"written": False, "transaction": {"status": "rejected"}}
        return {"transaction": {"txid": "demo"}}

    monkeypatch.setattr(wire, "_call", call)
    with pytest.raises(ValueError, match="did not validate"):
        asyncio.run(wire._draw(None, source, plan, True))
    assert calls == ["plan_add_wire", "begin_transaction", "stage_operations", "preview_transaction"]


def test_readback_guards_against_unrelated_edits_and_stale_source(tmp_path):
    source = _open_mid(tmp_path)
    plan = wire.plan_schematic(source)
    plan["operations"] = plan["requests"]
    candidate = tmp_path / "candidate.dchxml"
    root = ET.fromstring(complete_schematic().xml())
    mid = next(n for n in root.findall("Schematic/Nets/Net") if n.findtext("Name") == "MID")
    mid.find("Wires/Wire").set("HiddenPower", "N")
    good = ET.tostring(root)

    def verify(data):
        candidate.write_bytes(data)
        wire._verify(source, candidate, plan, sha256(data).hexdigest())

    verify(good)
    with pytest.raises(ValueError, match="outside"):
        verify(good.replace(b"10k", b"1k"))
    with pytest.raises(ValueError, match="geometry"):
        verify(good.replace(b'X="5.08"', b'X="6.08"'))
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        verify(good)


def test_stdio_uses_private_workspace_and_state_but_keeps_policy(tmp_path, monkeypatch):
    stdio = pytest.importorskip("mcp.client.stdio")
    from contextlib import asynccontextmanager

    source = _open_mid(tmp_path)
    for key in ("WORKSPACE", "STATE_DIR", "ALLOWED_ROOTS"):
        monkeypatch.setenv("DIPTRACE_MCP_" + key, str(tmp_path / "external"))
    monkeypatch.setenv("DIPTRACE_MCP_POLICY", "read_only")
    captured = []

    @asynccontextmanager
    async def inspect(params):
        directory = Path(params.cwd)
        captured.append(directory)
        assert (directory / "drawing.dchxml").read_bytes() == source.read_bytes()
        assert params.env["DIPTRACE_MCP_WORKSPACE"] == str(directory)
        assert params.env["DIPTRACE_MCP_STATE_DIR"] == str(directory / "state")
        assert params.env["DIPTRACE_MCP_POLICY"] == "read_only"
        assert "DIPTRACE_MCP_ALLOWED_ROOTS" not in params.env
        raise ValueError("end of launch probe")
        yield

    monkeypatch.setattr(stdio, "stdio_client", inspect)
    with pytest.raises(ValueError, match="end of launch probe"):
        asyncio.run(wire._run(source, wire.plan_schematic(source), ["diptrace-mcp"], None))
    assert not captured[0].exists() and not (tmp_path / "external").exists()


@pytest.mark.skipif(not os.getenv("MAKEPCB_TEST_DIPTRACE_MCP"), reason="needs DipTrace MCP stdio")
def test_real_diptrace_mcp_restores_one_wire_and_defers_an_obstructed_route(tmp_path):
    tree = ET.parse(ATTINY)
    for net in tree.findall("Schematic/Nets/Net"):
        if net.findtext("Name") in ("TPS_PG", "CP2102_DTR"):
            net.find("Wires").clear()
    source = tmp_path / "open.dchxml"
    tree.write(source, encoding="utf-8", xml_declaration=True)
    data = source.read_bytes()
    out, candidate = tmp_path / "plan.json", tmp_path / "new.dchxml"
    assert wire.main([str(source), "--nets", "TPS_PG", "CP2102_DTR", "--out", str(out),
                      "--candidate", str(candidate), "--diptrace-stdio",
                      os.environ["MAKEPCB_TEST_DIPTRACE_MCP"]]) == 0
    plan = json.loads(out.read_text())
    assert plan["candidate_sha256"] == sha256(candidate.read_bytes()).hexdigest()
    assert plan["wires"] == {"before": 57, "after": 58}
    assert [op["net"] for op in plan["operations"]] == ["TPS_PG"]
    assert [row["net"] for row in plan["left"]] == ["CP2102_DTR"]
    assert not wire.plan_schematic(candidate, ["TPS_PG"])["requests"]
    assert source.read_bytes() == data


@pytest.mark.skipif(not os.getenv("MAKEPCB_TEST_DIPTRACE_MCP"), reason="needs DipTrace MCP stdio")
def test_real_diptrace_mcp_keeps_strict_signoff_separate(tmp_path):
    source = _open_mid(tmp_path)
    out, candidate = tmp_path / "plan.json", tmp_path / "wired.dchxml"
    assert wire.main([str(source), "--out", str(out), "--candidate", str(candidate),
                      "--diptrace-stdio", os.environ["MAKEPCB_TEST_DIPTRACE_MCP"]]) == 0
    assert not wire.plan_schematic(candidate)["requests"]
    assert {g.id for g in blocking(run_gates(candidate))} == {"SCH-NATIVE", "SCH-RULES"}
    assert [g.id for g in blocking(run_gates(candidate, rules=contract(tmp_path)))] == ["SCH-NATIVE"]
