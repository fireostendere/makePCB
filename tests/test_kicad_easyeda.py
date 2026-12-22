"""The KiCad -> EasyEDA Pro converter on a small project: a sheet used twice, two PWR_FLAGs, a hidden supply pin, a
keep-out inside a footprint. `importer.epro2` is what EasyEDA Pro 4.1.128's own importer made of the prepared copies,
`mini.xml` what KiCad 10 says of the nets, so neither program is needed here."""

import json
import re
import zipfile
from collections import Counter
from pathlib import Path

import pytest

from makepcb import easyeda_pro, kicad_easyeda
from makepcb.kicad_board import read_board
from makepcb.kicad_easyeda import Copies, _records, _text, convert, main, read_source
from makepcb.native_readback import parse
from makepcb.xml_load import parse_xml

MINI = Path(__file__).parent / "fixtures" / "kicad_easyeda"
BOARD = MINI / "mini.kicad_pcb"
A, B = "/a/IN/1", "/b/IN/1"
NETS = {("R1", "1"): A, ("R1", "2"): "GND", ("R2", "1"): A, ("R2", "2"): "GND", ("R3", "1"): B, ("R3", "2"): "GND",
        ("U1", "1"): B, ("U1", "2"): "GND"}


def imported() -> str:
    with zipfile.ZipFile(MINI / "importer.epro2") as archive:
        return archive.read(next(n for n in archive.namelist() if n.endswith(".epru"))).decode()


@pytest.fixture
def tools(monkeypatch):
    """KiCad and EasyEDA replaced by what they said; the test may change EasyEDA's part."""
    said = {"stream": imported()}
    monkeypatch.setattr(kicad_easyeda, "netlist", lambda root, cli: parse_xml((MINI / "mini.xml").read_bytes()))
    monkeypatch.setattr(kicad_easyeda, "run_importer", lambda editor, copies, work: said["stream"])
    return said


def test_board_is_read_where_kicad_has_it():
    b = read_board(BOARD)
    pads = {(p.owner, p.number): p for p in b.pads if p.part}
    assert b.layer_names == {0: "F.Cu", 1: "B.Cu"} and len(pads) == 8  # the unplated hole has no pad
    assert pads["R2", "1"].at == pytest.approx((120, -109 - 2))  # turned by 90 degrees, Y up
    gate = pads["U1", "1"]  # its hole lies on the part, its land 0.4 below the hole
    assert gate.at == pytest.approx((110, -120)) and gate.hole == 0.8
    assert gate.shape.box == pytest.approx((109.2, -121.6, 110.8, -119.2))
    assert [len(ring) for ring in b.stats["cutouts"]] == [4, 48]
    assert sorted((size, owner) for _, size, owner in b.holes) == [(0.3, "via"), (0.8, "U1"), (0.8, "U1"), (3.0, "H1")]
    assert sum(s.length for s in b.segments if s.arc) == pytest.approx(3.1416, abs=1e-3)
    assert [(on, area.box) for on, area in b.keepouts] == [(None, (125, -107, 131, -101))]
    assert [(p.net, p.layer, p.clearance) for p in b.pours] == [("GND", 0, 0.3)]


def test_importer_is_given_flat_pages(tools):
    before = {p.name: p.read_bytes() for p in MINI.iterdir()}
    source = read_source(BOARD, "")
    files = Copies(source).files
    assert list(files) == ["mini.kicad_pcb", "mini.kicad_sch", "makepcb page 1.kicad_sch", "makepcb page 2.kicad_sch"]
    used = [re.findall(r'\(reference "(\w+)"\)', files[n]) for n in list(files)[1:]]
    assert used == [["R1", "U1"], ["R2"], ["R3"]]  # flags are named by '#' and are not words
    trees = [parse(files[n]) for n in list(files)[1:]]
    assert not any(row[0] in ("sheet", "hierarchical_label") or row[0] == "symbol" and "PWR_FLAG" in str(row)
                   for tree in trees for row in tree if isinstance(row, list))
    ports = [re.findall(r'\(global_label "([^"]+)"', files[n]) for n in list(files)[1:]]
    assert ports[0] == [*ports[1], *ports[2]] and len(set(ports[0])) == 2  # one name for both ends, another for each use
    board = parse(files["mini.kicad_pcb"])
    assert sum(row[0] == "zone" for row in board if isinstance(row, list)) == 2
    assert "{slash}" not in files["mini.kicad_pcb"]
    assert {p.name: p.read_bytes() for p in MINI.iterdir()} == before


def test_project_holds_kicads_nets(tools, tmp_path):
    out = tmp_path / "mini.epro2"
    report = convert(BOARD, out, "", kicad_cli="kicad-cli")
    assert report["compared"]["pins"] == 8 and report["compared"]["keep-outs"] == 2 and report["compared"]["cut-outs"] == 1
    assert report["source_sheets_and_board_differ"] == []
    sheets = easyeda_pro.read_schematic(out)
    assert {(p.refdes, q.number): q.net for p in sheets.parts.values() if not p.port for q in p.pins} == NETS
    assert [s.name for s in sheets.sheets.values()] == ["mini", "a", "b"]
    with zipfile.ZipFile(out) as archive:
        records = _records(archive.read("mini.epru").decode())
    kinds = [f["docType"] for h, f in records if h["type"] == "DOCHEAD"]
    assert (kinds.count("SCH"), kinds.count("BOARD"), kinds.count("SCH_PAGE"), kinds.count("PCB")) == (1, 1, 3, 1)
    rules = {json.loads(h["id"])[1]: f["ruleContext"] for h, f in records
             if h["type"] == "RULE" and f["ruleState"] == "DEFAULT"}
    spacing = rules["SAFE"]["safeSpacing"][0]["content"]
    assert [round(v * 0.0254, 3) for v in (spacing[0][0], spacing[7][0], spacing[8][0])] == [0.15, 0.3, 0.4]
    assert next(f["nets"] for h, f in records if h["type"] == "NET_CLASS") == ["GND"]
    unfitted = {f["parentId"] for h, f in records if h["type"] == "ATTR" and f["key"] == "Add into BOM" and f["value"] == "no"}
    marks = [f["value"] for h, f in records if h["type"] == "ATTR" and f["key"] == "Designator" and f["parentId"] in unfitted]
    assert set(marks) >= {"U1"}  # DNP in KiCad
    assert {f["value"] for h, f in records if h["type"] == "ATTR" and f["key"] == "File"} >= {"mini.kicad_sch", "half.kicad_sch"}
    assert not [f["value"] for h, f in records if h["type"] == "ATTR" and f["valueVisible"] and str(f["value"]).startswith("#")]


def test_importer_that_joins_or_moves_something_leaves_no_file(tools, tmp_path):
    out = tmp_path / "mini.epro2"
    out.write_bytes(b"the old one")
    good = _records(tools["stream"])
    moved = json.loads(json.dumps(good))
    next(f for h, f in moved if h["type"] == "VIA")["centerX"] += 10
    tools["stream"] = _text(moved)
    with pytest.raises(ValueError, match="vias: 1 missing"):
        convert(BOARD, out, "", kicad_cli="kicad-cli")
    r2 = next(p for p in easyeda_pro.read_schematic(MINI / "importer.epro2").parts.values() if p.refdes == "R2")
    (x0, y0), (x1, y1) = ((x / 0.254, -y / 0.254) for x, y in (pin.tip for pin in r2.pins))
    at = next(i for i, (h, f) in enumerate(good) if h["type"] == "LINE" and [f["startX"], f["startY"]] == pytest.approx([x0, y0]))
    good.insert(at, [dict(good[at][0], id="across"), dict(good[at][1], startX=x0, startY=y0, endX=x1, endY=y1)])
    tools["stream"] = _text(good)
    with pytest.raises(ValueError, match="drew these nets as one: /a/IN/1, GND"):
        convert(BOARD, out, "", kicad_cli="kicad-cli")
    assert out.read_bytes() == b"the old one" and [p.name for p in tmp_path.iterdir()] == ["mini.epro2"]


def test_corner_of_a_pad_is_a_percentage():
    points = easyeda_pro._pad_outline(["RECT", 40, 20, 50], Counter())
    flat = [x for x, y in points if y == pytest.approx(10)]  # the straight part of the long side
    assert (min(flat), max(flat)) == pytest.approx((-15, 15))


def test_command_says_what_is_missing(tmp_path, capsys):
    board = tmp_path / "alone.kicad_pcb"
    board.write_bytes(BOARD.read_bytes())
    assert main([str(board), "--out", str(tmp_path / "x.epro2"), "--editor", "none", "--kicad-cli", "none"]) == 2
    assert "no schematic beside the board" in capsys.readouterr().err and len(list(tmp_path.iterdir())) == 1
