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
from makepcb.easyeda_editor import _bare_pours, _open_pads
from makepcb.geom import CUT, Shape, box_of, keyholed, merged, opened, polygon_area, signed_area
from makepcb.kicad_board import read_board
from makepcb.kicad_easyeda import (KEY, TWIN, Copies, Mended, _pack, _records, _text, as_on_sheets, bridges, contents, convert, main,
                                   read_source, touching)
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


def square(x: float, y: float, side: float) -> list[tuple[float, float]]:
    return [(x, y), (x + side, y), (x + side, y + side), (x, y + side)]


def test_outline_of_shapes_that_overlap():
    outline, = merged([[square(0, 0, 2)], [square(1, 1, 2)]])
    assert signed_area(outline) == pytest.approx(7) and box_of(outline) == (0, 0, 3, 3)
    around, hole = sorted(merged([[square(0, 0, 4), square(1, 1, 2)]]), key=signed_area, reverse=True)
    assert (signed_area(around), signed_area(hole)) == pytest.approx((16, -4))
    ring = keyholed(around, [hole])  # EasyEDA takes the hole for copper unless the cut into it has a width
    assert polygon_area(ring) == pytest.approx(12 - CUT) and len({*ring}) == len(ring)
    pair = keyholed(square(0, 0, 9), [square(1, 1, 2), square(5, 1, 2)])  # two in a row, corners at one height
    assert polygon_area(pair) == pytest.approx(81 - 8, abs=5 * CUT) and len({*pair}) == len(pair)
    slit = [(4, 3), (4, 4), (0, 4), (0, 0), (4, 0), (4, 3), (3, 3), (3, 1), (1, 1), (1, 3), (3, 3)]  # as KiCad keeps it
    assert polygon_area(opened(slit)) == pytest.approx(12 - CUT) and opened(square(0, 0, 2)) == square(0, 0, 2)


PAD = '(pad "9" smd custom (at 0 0) (size 0.2 0.2) (layers "F.Cu") (options (anchor rect)) (primitives {}) (uuid "0"))'


def test_figures_kicad_has_and_the_importer_misreads(tmp_path):
    """A pad of two areas, one with a pen; a zone with a hole; a circle written as an arc; a hole in the mask alone."""
    pad = PAD.format('(gr_poly (pts (xy 0 0) (xy 2 0) (xy 2 1) (xy 0 1)) (width 0) (fill yes)) '
                     '(gr_poly (pts (xy 1 0) (xy 3 0) (xy 3 1) (xy 1 1)) (width 0.2) (fill yes))')
    part = f'(footprint "mini:P" (layer "F.Cu") (uuid "1") (at 50 50) (property "Reference" "P1") {pad} ' \
        '(pad "" np_thru_hole circle (at 9 9) (size 3 3) (drill 2) (layers "*.Mask") (uuid "2")))'
    circle = '(gr_poly (pts (arc (start 60 50) (mid 62 50) (end 60 50))) (stroke (width 0) (type solid)) (fill yes) ' \
        '(layer "F.Cu") (net "GND") (uuid "3"))'
    zone = '(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "4") (polygon (pts (xy 70 50) (xy 74 50) (xy 74 54) (xy 70 54))) ' \
        '(polygon (pts (xy 71 51) (xy 73 51) (xy 73 53) (xy 71 53))))'
    board = changed_board(tmp_path, (' (zone (net 1)', f" {part}\n {circle}\n {zone}\n (zone (net 1)"))
    b = read_board(board)
    mine, = (p for p in b.pads if p.owner == "P1")
    assert mine.shape.box == pytest.approx((49.9, -51.1, 53.1, -49.9), abs=.01)
    assert polygon_area(mine.shape.points) == pytest.approx(.9 * 1 + .02 + 2.2 * 1.2, abs=.02)
    disc = next(p for p in b.pads if p.copper and p.net == "GND")
    assert disc.shape.box == pytest.approx((60, -51, 62, -49), abs=.01)
    assert polygon_area(b.pours[0].outline) == pytest.approx(12, abs=2 * CUT) and b.stats["holed"] == {"pours"}
    assert (2.0, "P1") in {(size, owner) for _, size, owner in b.holes}
    hole = Copies.bare_hole('(pad "" np_thru_hole circle (at 9 9) (size 3 3) (drill 2) (layers "*.Mask") (uuid "2"))')
    assert '(size 2 2) (solder_mask_margin 0.5)' in hole and '(layers "*.Cu" "*.Mask")' in hole


def test_what_the_importer_moved_is_drawn_anew(tools, tmp_path):
    records = _records(tools["stream"])
    kind = ""
    for head, fields in records:
        kind = fields["docType"] if head["type"] == "DOCHEAD" else kind
        if kind == "PCB" and head["type"] == "LINE":
            fields["startX"] += 5
        elif kind == "PCB" and head["type"] in ("REGION", "POUR"):
            fields["path"][0][3] += 900
        elif kind == "FOOTPRINT" and head["type"] == "PAD" and (fields["padOffsetX"] or fields["padOffsetY"]):
            fields.update(padOffsetX=-fields["padOffsetX"], padOffsetY=-fields["padOffsetY"])  # a real error of the importer
    tools["stream"] = _text([r for r in records if not (r[0]["type"] == "FILL" and r[1]["layerId"] == 12)])
    report = convert(BOARD, tmp_path / "mini.epro2", "", kicad_cli="kicad-cli")
    anew = {line.split(":")[0].split(" drawn")[0].split(" x ")[-1] for line in report["changed"] if "drawn anew" in line}
    assert anew >= {"tracks", "keep-outs", "pours", "cut-outs", "pads"}
    drawn = [ident for _, records in easyeda_pro.load(tmp_path / "mini.epro2").records.values() for _, ident in records
             if ident.startswith("makepcb")]
    assert drawn and len(drawn) == len({*drawn})  # the editor keeps one of two records with one id


def test_parts_of_one_name_stay_apart(tools, tmp_path):
    """The importer takes footprints of one name, and parts of one designator, for the first of them."""
    text = BOARD.read_text()
    r3 = text[text.index('(footprint "mini:R"', text.index("(at 120 110 90)")):text.index('(footprint "mini:U"')]
    odd = re.sub(r'(\(pad "1".*?\(size )', r"\g<1>9", r3, count=1, flags=re.S).replace('"R3"', '"R1"')
    files = Copies(read_source(changed_board(tmp_path, (r3, r3 + odd)), "", tmp_path)).files
    parts = [row for row in parse(files["mini.kicad_pcb"]) if isinstance(row, list) and row[0] == "footprint"]
    assert [p[1] for p in parts] == ["mini:R", "mini:R", "mini:R", "mini:R_2", "mini:U", "mini:H"]
    refs = [next(r[2] for r in p if r[0] == "property" and r[1] == "Reference") for p in parts]
    assert refs[0] == "R1" and refs[3].startswith(KEY)
    under = '(footprint "x" (layer "B.Cu") (at 5 5 270) (pad "1" smd rect (at 1 -2 270) (size 1 2) (layers "B.Cu")))'
    over = '(footprint "x" (layer "F.Cu") (at 9 9 90) (pad "1" smd rect (at 1 2 90) (size 1 2) (layers "F.Cu")))'
    assert contents(parse(under)) == contents(parse(over))


def test_symbols_that_are_no_parts(tools, tmp_path):
    """A logo and an old supply have only their designator to tell that they are no parts; a flag for the rule check goes."""
    board = changed_board(tmp_path)
    symbol = '(symbol "x:{0}" (property "Reference" "#{0}") (symbol "{0}_1_1" {1})) '
    pin = '(pin {} line (at 0 0 0) (length 0) (name "V") (number "1"))'
    new = symbol.format("LOGO", "") + symbol.format("VCC", pin.format("power_in")) + symbol.format("FLG", pin.format("power_out"))
    sheet = board.with_suffix(".kicad_sch")
    sheet.write_text(sheet.read_text().replace("(lib_symbols", f"(lib_symbols {new}", 1))
    library = next(row for row in parse(Copies(read_source(board, "", tmp_path)).files["mini.kicad_sch"]) if row[0] == "lib_symbols")
    assert {s[1]: ["power"] in s for s in library[1:] if s[1].startswith("x:")} == {"x:LOGO": True, "x:VCC": True, "x:FLG": False}


def test_edge_check_switched_off_in_kicad(tools, tmp_path):
    board = changed_board(tmp_path)
    settings = board.with_suffix(".kicad_pro")
    settings.write_text(settings.read_text().replace('{"rules":', '{"rule_severities": {"copper_edge_clearance": "ignore"}, "rules":', 1))
    convert(board, tmp_path / "mini.epro2", "", kicad_cli="kicad-cli")
    with zipfile.ZipFile(tmp_path / "mini.epro2") as archive:
        rule = next(f["ruleContext"] for h, f in _records(archive.read("mini.epru").decode())
                    if h["type"] == "RULE" and json.loads(h["id"])[1] == "SAFE" and f["ruleState"] == "DEFAULT")
    edge = rule["safeSpacing"][0]["content"][11]
    assert edge[0] == 0 and round(edge[7] * 0.0254, 3) == 0.4  # a pour keeps its distance even so


def test_height_of_a_part_has_its_unit(tools, tmp_path):
    value = '(property "Value" "x"'
    copies = Copies(read_source(changed_board(tmp_path, (value, '(property "Height" "0.75" (at 0 0 0) (layer "F.Fab")) ' + value)), "", tmp_path))
    assert '"Height" "0.75mm"' in copies.files["mini.kicad_pcb"] and any("height" in k for k in copies.source.changed)


def test_pins_and_wires_easyeda_would_join(tools):
    copies = Copies(read_source(BOARD, "", MINI))
    pin = '(pin {} line (at {} 0 0) (length 2.54) (name "N") (number "{}"))'
    library = '(lib_symbols (symbol "x:U" (symbol "U_1_1" ' + " ".join(
        (pin.format("no_connect", -5, 1), pin.format("no_connect", -5, 2), pin.format("passive", 5, 3), pin.format("passive", 9, 3))) + ")))"
    pins = [p for p in parse(copies.pins_apart(library))[1][2] if p[0] == "pin"]
    assert [p[3][1] for p in pins] == [-5, -4.8412, 5, 9]  # the second unused pin starts a little further in
    assert [p[-1][1] for p in pins] == ["1", "2", "3", f"3{TWIN}1"]
    wire = '(wire (pts (xy {} {}) (xy {} {})) (uuid "11363980-7324-5510-9276-14a68868827f"))'
    text = f'(kicad_sch (lib_symbols) {wire.format(0, 0, 10, 0)} {wire.format(4, 0, 4, 5)} {wire.format(8, 0, 8, 5)} (junction (at 8 0)))'
    tree = parse(copies.apart(text, parse(text), copies.source.pages[0]))
    assert [[p[1:] for p in row[1][1:]] for row in tree if row[0] == "wire"][:2] == [[[0, 0], [3.365, 0]], [[4.635, 0], [10, 0]]]
    names = [row[1] for row in tree if row[0] == "label"]
    assert len(names) == 2 and len({*names}) == 1


def test_board_takes_the_names_of_the_sheets():
    pad = lambda ref, number, net: Pad(ref, number, net, None, Shape(((0.0, 0.0),), radius=1), (0.0, 0.0))  # noqa: E731
    board = replace(read_board(BOARD), pads=[pad("D1", "1", "Net-(D1-Pad1)"), pad("R1", "1", "Net-(D1-Pad1)"), pad("R1", "2", "A"),
                                             pad("R2", "1", "B"), pad("R2", "2", "OLD"), pad("J1", "1", "Net-(J1-Pad1)")])
    pins = {("D1", "1"): "Net-(D1-K)", ("R1", "1"): "Net-(D1-K)", ("R1", "2"): "B", ("R2", "1"): "A", ("R2", "2"): "NEW",
            ("J1", "1"): None}
    assert as_on_sheets(pins, board) == {"Net-(D1-Pad1)": "Net-(D1-K)", "OLD": "NEW"}  # A and B changed places: a real difference
    assert pins["J1", "1"] == "Net-(J1-Pad1)"  # a pin the sheets leave open, with copper on the board


def test_short_track_where_the_pour_of_kicad_is_copper(tools):
    source = read_source(BOARD, "", MINI)
    pads = [Pad("U9", "1", "GND", frozenset({0}), Shape(tuple(square(x, 0, 1)), filled=True), (x + .5, .5)) for x in (0, 3, 9)]
    around = [(-1, -1), (4, -1), (4, 3), (1.8, 3), (1.8, 1.5), (-1, 1.5)]  # KiCad's copper goes to the second pad and up
    source.sent.pads, source.sent.stats["fills"] = pads, [("GND", 0, tuple(map(tuple, around)))]
    lone = ("U9", "1", (.5, .5)), ("U9", "1", (9.5, .5))
    track, = bridges(source, {0: 1, 1: 2}, [*lone], {})
    assert track.a == (.5, .5) and 3 < track.b[0] < 4 and (track.net, track.width) == ("GND", .25)  # the third has no way
    # all three open: the way leads to the editor's own copper instead, around the corner of KiCad's
    way = bridges(source, {0: 1, 1: 2}, [*lone, ("U9", "1", (3.5, .5))], {("GND", 1): [[square(2, 2, 1)]]})
    assert all(s.width >= min(t.width for t in source.sent.segments) for s in way)
    assert way[0].a == (.5, .5) and max(s.b[1] for s in way) > 2 and all(s.b[1] < 1.5 or s.b[0] > 1.8 for s in way)
    tree = [{"name": "Connection Error", "list": [{"errorType": "Connection Error", "obj1": {"suffix": "(GND): U1_29"},
                                                   "explanation": {"errData": {"position": {"x": 100, "y": -200}}}}]}]
    assert _open_pads(tree) == [("U1", "29", (pytest.approx(25.4), pytest.approx(-50.8)))]


def test_pours_the_editor_left_empty_are_named(tmp_path):
    """Right after the import no pour holds copper."""
    records = _records(imported())
    _pack(tmp_path / "bare.epro2", "bare", _text(records))
    bare = _bare_pours(tmp_path / "bare.epro2")
    assert len(bare) == sum(h["type"] == "POUR" for h, _ in records) and all(name.startswith("GND on layer") for name in bare)
    at, ident = next((i, h["id"]) for i, (h, _) in enumerate(records) if h["type"] == "POUR")
    records.insert(at + 1, [{"type": "POURED", "ticket": 1, "id": json.dumps(["POURED", ident])}, {"pourFill": [{"path": [[0, 0]]}]}])
    _pack(tmp_path / "full.epro2", "full", _text(records))
    assert len(_bare_pours(tmp_path / "full.epro2")) == len(bare) - 1
