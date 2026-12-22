"""The KiCad -> EasyEDA Pro converter on a small project: a sheet used twice, two PWR_FLAGs, a hidden supply pin, a
keep-out inside a footprint. `importer.epro2` is what EasyEDA Pro 4.1.128's own importer made of the prepared copies,
`mini.xml` what KiCad 10 says of the nets, so neither program is needed here."""

import json
import re
import zipfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from makepcb import easyeda_pro, kicad_easyeda
from makepcb.board_reader import Pad
from makepcb.geom import Shape
from makepcb.kicad_board import read_board
from makepcb.kicad_easyeda import KEY, Copies, Mended, _pack, _records, _text, convert, main, read_source, touching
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
    source = read_source(BOARD, "", MINI)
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


def test_both_sides_of_a_part_agree(tools, tmp_path):
    """What the editor's DRC compares: an attribute one side lacks, or a stale Channel ID, is its "Netlist Error"."""
    out = tmp_path / "mini.epro2"
    convert(BOARD, out, "", kicad_cli="kicad-cli")
    with zipfile.ZipFile(out) as archive:
        records = _records(archive.read("mini.epru").decode())
    sides: dict[str, dict[str, dict[str, str]]] = {"PCB": {}, "SCH_PAGE": {}}
    kind, order, nth, numbered = "", 0, 0, {}
    for head, fields in records:
        if head["type"] == "DOCHEAD":
            kind, nth, own = fields["docType"], 0, {}
        elif head["type"] == "META" and kind == "SCH_PAGE":
            order = fields["zIndex"]
        elif head["type"] == "COMPONENT":
            nth += 1
            numbered[kind, order, head["id"]] = f"${order}ie{nth}"
        elif head["type"] == "ATTR" and kind in sides:
            own.setdefault(fields["parentId"], {})[fields["key"]] = fields["value"]
            if fields["key"] == "Designator" and fields["value"] and not fields["value"].startswith("#"):
                own[fields["parentId"]]["at"] = numbered.get((kind, order, fields["parentId"]), "")
                sides[kind][fields["value"]] = own[fields["parentId"]]
    board, sheets = sides["PCB"], sides["SCH_PAGE"]
    assert board["H1"]["Convert to PCB"] == "no" and board.keys() - sheets.keys() == {"H1"}  # no sheet has it
    for ref, mine in sheets.items():
        assert board[ref]["Channel ID"] == mine["at"]
        same = board[ref].keys() | mine.keys() - {"Symbol"}
        assert {k for k in same if board[ref].get(k) != mine.get(k)} <= {"Channel ID", "at", "Symbol"}, ref
    assert not any(str(f["key"]).startswith("ki_") for h, f in records if h["type"] == "ATTR")


def changed_board(tmp_path, *edits: tuple[str, str]) -> Path:
    text = BOARD.read_text()
    for old, new in edits:
        assert old in text
        text = text.replace(old, new, 1)
    for file in MINI.glob("*.kicad_*"):
        (tmp_path / file.name).write_bytes(file.read_bytes())
    (tmp_path / BOARD.name).write_text(text)
    return tmp_path / BOARD.name


def test_what_the_importer_would_lose_is_put_where_it_reads_it(tools, tmp_path):
    figure = '(stroke (width {}) (type solid)) (fill {}) (layer "{}") (uuid "0"))'
    r2 = '(footprint "mini:R" (layer "F.Cu") (uuid "' + re.search(r'"mini:R" \(layer "F.Cu"\) \(uuid "([^"]+)"\) \(at 120 110 90\)',
                                                               BOARD.read_text())[1] + '") (at 120 110 90)'
    board = changed_board(
        tmp_path, (r2, r2 + "(fp_line (start -1 0) (end 1 0) " + figure.format(.2, "no", "F.Cu")  # joins its two pads
                   + "(fp_line (start 0 0) (end 2 1) " + figure.format(.1, "no", "Edge.Cuts")),
        ('(drill 3) (layers "*.Cu" "*.Mask")', '(drill 3) (layers "*.Mask")'),
        ('(layers "F&B.Cu")', '(layers "F.Cu" "F.Mask" "Edge.Cuts")'))
    source = read_source(board, "", tmp_path)
    (layer, ring, nets), = source.joined
    assert (layer, nets, source.joiners) == (0, [A, "GND"], {"R2"}) and source.sent.stats["footprint_copper"] == []
    xs, ys = zip(*ring)
    assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx((119.9, -111.1, 120.1, -108.9))
    tree = parse(Copies(source).files["mini.kicad_pcb"])
    inside = {row[0] for part in tree if part[0] == "footprint" for row in part if isinstance(row, list)}
    assert not inside & {"fp_line", "zone"}
    edge = next(row for row in tree if row[0] == "gr_line")
    assert (edge[1], edge[2]) == (["start", 120.0, 110.0], ["end", 121.0, 108.0])  # turned with its part
    ban = next(row for row in tree if row[0] == "zone" and any(r[0] == "keepout" for r in row if isinstance(r, list)))
    assert next(r for r in ban if r[0] == "layers") == ["layers", "F.Cu"]
    hole = next(pad for part in tree if part[0] == "footprint" for pad in part if pad[0] == "pad" and pad[2] == "np_thru_hole")
    assert ["layers", "*.Cu", "*.Mask"] in hole


def test_one_piece_bridges_the_nets_of_an_antenna():
    """Two feeds and the arm they stand on: EasyEDA refuses two touching pieces of bridging copper."""
    line = lambda a, b: (0, Shape((a, b), radius=0.3))  # noqa: E731
    pads = [Pad("AE1", n, net, frozenset({0}), Shape(((x, 0.0),), radius=0.3), (x, 0.0))
            for n, net, x in (("1", "RF", 2.0), ("2", "GND", 0.0))]
    drawn = [line((0, 4), (20, 4)), line((0, 0), (0, 4)), line((2, 0), (2, 4)), line((20, 4), (20, 8))]
    board = replace(read_board(BOARD), pads=pads, stats={"footprint_copper": [("AE1", *d) for d in drawn]})
    areas, parts = touching(board)
    assert parts == {"AE1"} and [nets for _, _, nets in areas] == [["GND", "RF"], ["GND"], ["RF"], ["GND"]]


def test_teardrop_goes_over_as_poured():
    zone = '(zone (net 1) (attr (teardrop (type padvia))) (polygon (pts (xy 0 0) (xy 9 0) (xy 9 9))) ' \
        '(filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 8 1) (xy 8 8))))'
    assert "(polygon (pts (xy 1 1) (xy 8 1) (xy 8 8)))" in Copies.teardrop(zone)
    assert Copies.teardrop(pour := zone.replace("(teardrop (type padvia))", "")) == pour


def test_wire_to_nowhere_names_the_pad_too(tools, tmp_path, monkeypatch):
    """EasyEDA gives such a wire a net of its own, and a pad without it is a netlist error."""
    xml = parse_xml((MINI / "mini.xml").read_bytes())
    for net in xml.findall("nets/net"):
        for node in net.findall("node"):
            if node.get("ref") == "U1" and node.get("pin") == "1":
                net.remove(node)
    lone = kicad_easyeda.ET.SubElement(xml.find("nets"), "net", name="unconnected-(U1-A-Pad1)")
    kicad_easyeda.ET.SubElement(lone, "node", ref="U1", pin="1")
    monkeypatch.setattr(kicad_easyeda, "netlist", lambda root, cli: xml)
    source = read_source(BOARD, "", tmp_path)
    assert source.pins["U1", "1"] is None
    copies = Copies(source)
    mended = Mended(imported(), copies, "mini", tmp_path)
    pin = next(p for part in easyeda_pro.read_schematic(MINI / "importer.epro2").parts.values() if part.refdes == "U1"
               for p in part.pins if p.number == "1")
    assert mended.name_alone(pin) == "U1_1" == source.pins["U1", "1"]
    assert {p.net for p in source.sent.pads if (p.owner, p.number) == ("U1", "1")} == {"U1_1"}
    (_, board), = mended.of("PCB")
    assert "U1_1" in {f["padNet"] for h, f in board if h["type"] == "PAD_NET"}


def test_blind_via_keeps_its_layers(tmp_path):
    board = changed_board(tmp_path, ('(31 "B.Cu" signal)', '(1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)'),
                          ('(via (at 114 118) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")',
                           '(via blind (at 114 118) (size 0.6) (drill 0.3) (layers "F.Cu" "In2.Cu")'))
    assert [p.layers for p in read_board(board).pads if p.via] == [frozenset({0, 1, 2})]
    records = _records(imported())
    for head, fields in records:
        if head["type"] == "VIA":
            fields.update(viaType="BLIND", ruleName="low")
        elif head["type"] == "RULE" and json.loads(head["id"])[1] == "BLIND":
            fields["ruleContext"]["blinds"]["content"] = [{"name": "low", "staLayerId": 16, "endLayerId": 2, "viaSizeRule": ""}]
        elif head["type"] == "LAYER" and json.loads(head["id"])[1] in (15, 16):
            fields["use"] = True
    _pack(tmp_path / "blind.epro2", "blind", _text(records))
    assert [p.layers for p in easyeda_pro.read_board(tmp_path / "blind.epro2").pads if p.via] == [frozenset({2, 3})]


def test_designators_of_kicad_6_stand_in_the_root_sheet(tools, tmp_path):
    for file in MINI.glob("*.kicad_*"):
        (tmp_path / file.name).write_bytes(file.read_bytes())
    listed = []
    root = str(parse((MINI / "mini.kicad_sch").read_text())[4][1])
    for name in ("mini.kicad_sch", "half.kicad_sch"):
        text = (MINI / name).read_text()
        for symbol in (row for row in parse(text) if row[0] == "symbol"):
            ident = next(r[1] for r in symbol if r[0] == "uuid")
            for path in next(r for r in symbol if r[0] == "instances")[1][2:]:
                listed.append(f'(path "{path[1][len(root) + 1:]}/{ident}" (reference "{path[2][1]}") (unit 1))')
        text = re.sub(r'\(instances \(project "mini" (?:\(path "[^"]+" \(reference "[^"]+"\) \(unit 1\)\) ?)+\)\)', "", text)
        assert "(unit 1))" not in text
        (tmp_path / name).write_text(text)
    top = tmp_path / "mini.kicad_sch"
    top.write_text(top.read_text().rstrip().removesuffix(")") + f"(symbol_instances {' '.join(listed)}))")
    new, old = (Copies(read_source(folder / "mini.kicad_pcb", "", tmp_path)).files for folder in (tmp_path, MINI))
    used = [[re.findall(r'\(reference "([^"]+)"\)', files[n]) for n in list(files)[1:]] for files in (new, old)]
    assert used[0] == used[1] and used[0][1][0] == "R2" and used[0][2][0] == "R3" and KEY in new["mini.kicad_sch"]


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
