"""The simulator takes the schematics of EasyEDA Pro and KiCad as it takes DipTrace's."""
from __future__ import annotations

import json
import os
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from makepcb.spice import backend, cli, evaluate
from makepcb.spice.graph import from_kicad, read, sha256

PRO = Path(__file__).parent / "fixtures" / "easyeda_conv.epro2"

# 5 V - R1 1k - MID - (on the sheet Load) R2 4k - GND; U1's pin 3 is connected to nothing, its pin 4 is in the library only
KICAD = """<export version="E"><components>
<comp ref="J1"><value>IN</value><libsource lib="Connector" part="Conn_2"/><sheetpath names="/" tstamps="/"/></comp>
<comp ref="R1"><value>1k</value><libsource lib="Device" part="R"/><sheetpath names="/" tstamps="/"/></comp>
<comp ref="R2"><value>4k</value><libsource lib="Device" part="R"/><sheetpath names="/Load/" tstamps="/1/"/></comp>
<comp ref="U1"><value>GATE</value><libsource lib="Logic" part="G"/><sheetpath names="/Load/Deep/" tstamps="/1/2/"/></comp>
</components><libparts>
<libpart lib="Device" part="R"><pins><pin num="1" name="" type="passive"/><pin num="2" name="" type="passive"/></pins></libpart>
<libpart lib="Logic" part="G"><pins><pin num="1"/><pin num="2"/><pin num="3"/><pin num="4"/></pins></libpart>
</libparts><nets>
<net code="3" name="GND"><node ref="J1" pin="2"/><node ref="R2" pin="2"/><node ref="U1" pin="2"/></net>
<net code="1" name="VIN"><node ref="J1" pin="1"/><node ref="R1" pin="1"/></net>
<net code="2" name="/Load/MID"><node ref="R1" pin="2"/><node ref="R2" pin="1"/><node ref="U1" pin="1"/></net>
<net code="4" name="unconnected-(U1-Pad3)"><node ref="U1" pin="3"/></net>
</nets></export>"""


def ran(folder, design, models, source, ground, probe, low, high):
    if backend.find() is None:
        if os.environ.get("MAKEPCB_SPICE_REQUIRED") == "1":
            pytest.fail("required lane: no bspice")
        pytest.skip("optional lane: no local bspice")
    (folder / "models.json").write_text(json.dumps({"schema": "makepcb.spice-models.v1", "reviewed_by": "written by hand", "instances": models}))
    (folder / "scenarios.json").write_text(json.dumps({"schema": evaluate.SCHEMA, "scenarios": [{
        "id": "on", "analysis": {"kind": "op"}, "ground": ground, "loads": [], "comparators": ["analytical", "ngspice"],
        "sources": [{"id": "BENCH", "volts_dc": 5.0, "series_ohm": 1000.0, "positive": source, "negative": ground}],
        "required": [{"probe": probe, "unit": "V", "measure": "dc", "min": low, "max": high}]}]}))
    code = cli.main(["run", str(design), "--scenarios", str(folder / "scenarios.json"), "--models", str(folder / "models.json"), "--out", str(folder / "out")])
    return code, json.loads((folder / "out" / "evidence.json").read_text())


def resistor(ohms, *nets):
    return {"model": "builtin:R", "params": {"r": ohms}, "origin": "the schematic's value",
            "terminals": [{"ordinal": i, "cad_pin_number": str(i), "pad": str(i), "net": net} for i, net in enumerate(nets, 1)]}


def test_a_kicad_netlist_gives_parts_by_sheet_pins_and_nets():
    graph = from_kicad(ET.fromstring(KICAD), "0" * 64, "board")
    assert not graph.problems and set(graph.instances) == {"/board/J1", "/board/R1", "/Load/R2", "/Load/Deep/U1"}
    assert graph.nets["/Load/MID"] == {("/board/R1", "2"), ("/Load/R2", "1"), ("/Load/Deep/U1", "1")}
    assert [(p.number, p.net) for p in graph.instances["/Load/Deep/U1"].pins] == [("1", "/Load/MID"), ("2", "GND"), ("3", None), ("4", None)]
    assert [p.number for p in graph.instances["/Load/R2"].pins] == ["1", "2"]
    twice = ET.fromstring(KICAD)
    twice.find("components").append(twice.find("components/comp"))
    assert from_kicad(twice, "", "board").problems == ["duplicate_instance:/board/J1"]


def test_a_kicad_schematic_is_measured(tmp_path, monkeypatch):
    from easyeda_conv import kicad_easyeda, kicad_program
    monkeypatch.setattr(kicad_program, "find", lambda: "kicad-cli")
    monkeypatch.setattr(kicad_easyeda, "netlist", lambda path, program: ET.fromstring(KICAD))
    (tmp_path / "board.kicad_sch").write_text("(kicad_sch)")
    code, evidence = ran(tmp_path, tmp_path / "board.kicad_sch", {
        "/board/R1": resistor(1000, "VIN", "/Load/MID"), "/Load/R2": resistor(4000, "/Load/MID", "GND"),
        "/board/J1": {"fitted": False}, "/Load/Deep/U1": {"fitted": False}}, "/board/J1.1", "/board/J1.2", "V(/board/R1.2)", 3.33, 3.34)
    assert code == 0 and evidence["ok"], evidence  # 5 V over 1k (the source's) + 1k + 4k


def test_an_easyeda_pro_project_is_measured(tmp_path):
    assert not read(PRO).problems
    net = "/a/IN/1"
    code, evidence = ran(tmp_path, PRO, {"/mini/R1": resistor(1000, net, "GND"), "/a/R2": resistor(2000, net, "GND"),
                                         "/mini/U1": {"fitted": False}, "/b/R3": {"fitted": False}}, "/mini/R1.1", "/mini/R1.2", "V(/a/R2.1)", 1.999, 2.001)
    assert code == 0 and evidence["ok"], evidence  # 5 V over 1k (the source's) and 1k beside 2k


def test_the_hash_of_a_kicad_design_covers_its_sheets(tmp_path):
    top, deep = tmp_path / "top.kicad_sch", tmp_path / "sheets" / "load.kicad_sch"
    deep.parent.mkdir()
    top.write_text('(kicad_sch (sheet (property "Sheetname" "Load") (property "Sheetfile" "sheets/load.kicad_sch")))')
    deep.write_text("(kicad_sch)")
    before = sha256(top)
    deep.write_text("(kicad_sch (version 1))")
    assert sha256(top) != before and sha256(PRO) == evaluate.sha256(PRO)
