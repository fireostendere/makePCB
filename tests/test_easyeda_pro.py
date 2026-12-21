"""EasyEDA Pro projects read as boards. The project below is written here by hand, row by row."""

import base64
import gzip
import json
import sqlite3
import zipfile

import pytest

from makepcb.board_reader import read_board
from makepcb.geom import Shape, distance
from makepcb.run import run_gates

MIL = 0.0254
R0603 = [
    ["DOCTYPE", "FOOTPRINT", "1.8"],
    ["PAD", "e1", 0, "", 1, "1", -30, 0, 0, None, ["RECT", 32, 34, 0], [], 0, 0, 90, 1, 0, 2, 2, 0, 0, 0],
    ["PAD", "e2", 0, "", 1, "2", 30, 10, 0, None, ["RECT", 32, 34, 0], [], 0, 0, 90, 1, 0, 2, 2, 0, 0, 0],
    ["POLY", "e3", 0, "", 3, 6, [-50, 30, "L", 50, 30], 0],
    ["ATTR", "e4", 0, "", 3, None, None, "Footprint", "R0603", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
]
HEADER = [
    ["DOCTYPE", "FOOTPRINT", "1.8"],
    ["PAD", "e1", 0, "", 12, "1", 0, 0, 0, ["ROUND", 40, 40], ["ELLIPSE", 70, 70], [], 0, 0, 0, 1, 0, None, None, None, None, 0],
    ["PAD", "e2", 0, "", 12, "2", 100, 0, 0, ["SLOT", 60, 30], ["OVAL", 60, 100], [], 0, 0, 90, 1, 0, None, None, None, None, 0],
]


def board(footprint_attr=True, own=()):
    def part(cid, layer, x, y, rot, ref, fp, nets):
        rows = [["COMPONENT", cid, 0, layer, x, y, rot, {}, 0, None],
                ["ATTR", cid + "a", 0, cid, 3, x, y + 50, "Designator", ref, 0, 1, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
                ["ATTR", cid + "d", 0, cid, 3, None, None, "Device", "dev-" + fp, 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0]]
        if footprint_attr:
            rows.append(["ATTR", cid + "f", 0, cid, 3, None, None, "Footprint", fp, 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0])
        return rows + [["PAD_NET", cid, number, net, "x"] for number, net in nets.items()]

    rows = [list(r) for doc in own for r in doc]
    rows += [
        ["DOCTYPE", "PCB", "1.8"], ["HEAD", {"editorVersion": "2.2.47.7"}], ["CANVAS", 0, 0, "mm", 5, 5, 5, 5, 1, 1, 2, 0, 5],
        ["LAYER", 1, "TOP", "Top Layer", 3, "#f00", 1, "#700", 0.5], ["LAYER", 2, "BOTTOM", "Bottom Layer", 3, "#00f", 1, "#007", 0.5],
        ["LAYER", 15, "SIGNAL", "Inner1", 3, "#990", 1, "#440", 0.5], ["LAYER", 16, "SIGNAL", "Inner2", 0, "#080", 1, "#040", 0.5],
        ["LAYER", 11, "OUTLINE", "Board Outline Layer", 3, "#f0f", 1, "#707", 0.5],
        ["NET", "SIG", None, None, 1, None, 0, None], ["NET", "GND", None, None, 1, None, 0, None],
        ["RULE", "1", "clearance", 1, ["mm", [[6.0], [6.0, 6.0]]]], ["RULE", "3", "track", 1, ["mm", 5, 10, 100]],
        ["POLY", "e1", 0, "", 11, 10, ["R", 0, 1000, 2000, 1000, 0, 0], 0],
        ["VIA", "e2", 0, "SIG", "", 1000, 500, 12, 24, 0, None, None, 0, []],
        ["LINE", "e3", 0, "SIG", 1, 530, 510, 1000, 510, 10, 0], ["LINE", "e4", 0, "SIG", 1, 1000, 510, 1000, 500, 10, 0],
        ["LINE", "e5", 0, "SIG", 2, 1000, 500, 1500, 470, 10, 0], ["LINE", "e6", 0, "", 3, 0, 0, 100, 0, 6, 0],
        ["ARC", "e7", 0, "GND", 15, 100, 100, 200, 200, 90, 10, 0],
        ["POUR", "e8", 0, "GND", 2, 8, "POUR1", 1, [["R", 0, 1000, 2000, 1000, 0, 0]], ["SOLID", 8], 0, 0],
        ["POURED", "e9", "e8", 0, True, [[0, 100, "L", 200, 100, 200, 0, 0, 0, 0, 100]]],
        ["PAD", "e10", 0, "GND", 12, "1", 1800, 800, 0, ["ROUND", 36, 36], ["ELLIPSE", 60, 60], [], 0, 0, 0, 1, 0, None, None, None, None, 0, None, None, None, None, []],
    ]
    rows += part("c1", 1, 500, 500, 0, "R1", "fp-r", {"1": "GND", "2": "SIG"})
    rows += part("c2", 2, 1500, 500, 90, "R2", "fp-r", {"1": "SIG", "2": "GND"})
    rows += part("c3", 1, 300, 800, 0, "J1", "fp-j", {"1": "SIG", "2": "GND"})
    return rows


def text(rows):
    return "\n".join(json.dumps(r) for r in rows)


@pytest.fixture
def epro(tmp_path):
    path = tmp_path / "demo.epro"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("project.json", json.dumps({"pcbs": {"b1": "PCB1"}, "footprints": {"fp-r": {"title": "R0603"}}}))
        z.writestr("PCB/b1.epcb", text(board()))
        z.writestr("FOOTPRINT/fp-r.efoo", text(R0603))
        z.writestr("FOOTPRINT/fp-j.efoo", text(HEADER))
    return path


def pad(b, owner, number):
    return next(p for p in b.pads if p.owner == owner and p.number == number)


def near(a, b):
    return a == pytest.approx(b, abs=1e-6)


def test_the_board_comes_out_in_mm_with_parts_on_both_sides(epro):
    b = read_board(epro)
    assert b.layer_names == {0: "Top", 1: "Inner1", 2: "Bottom"}  # the inner layer the board does not use is left out
    assert sorted(b.parts) == [("J1", ""), ("R1", ""), ("R2", "")] and b.footprints["R2"] == ("R0603", True)
    assert near(pad(b, "R1", "2").at, (530 * MIL, 510 * MIL)) and pad(b, "R1", "2").layers == frozenset({0})
    # R2 is on the bottom, turned 90: its footprint is mirrored in Y first, so pad 1 (-30, 0) lands at (1500, 470)
    assert near(pad(b, "R2", "1").at, (1500 * MIL, 470 * MIL)) and pad(b, "R2", "1").layers == frozenset({2})
    assert near(pad(b, "R2", "2").at, (1510 * MIL, 530 * MIL)) and pad(b, "R2", "2").net == "GND"
    assert pad(b, "J1", "1").layers is None and pad(b, "J1", "1").hole == pytest.approx(40 * MIL)
    assert pad(b, "J1", "2").hole == pytest.approx(30 * MIL)  # a slot counts by its narrow side
    assert pad(b, "board", "1").net == "GND"
    via = next(p for p in b.pads if p.via)
    assert via.net == "SIG" and via.hole == pytest.approx(12 * MIL) and via.shape.radius == pytest.approx(12 * MIL)
    assert near(b.outline[0], (0.0, 1000 * MIL)) and len(b.outline) == 4
    assert b.clearances[None]["TraceToTrace"] == pytest.approx(6 * MIL) and b.sizes[None]["MinTrace"] == pytest.approx(5 * MIL)
    assert [(p.net, p.layer, p.poured, p.fill) for p in b.pours] == [("GND", 2, True, None)]
    assert any(layer == "Top Silk" and label.startswith("R1") for layer, _shape, label in b.strokes)
    assert any(t.owner == "R2" and t.text == "R2" for t in b.texts)


def test_traces_end_on_copper_of_their_net(epro):
    b = read_board(epro)
    sig = [s for s in b.segments if s.net == "SIG"]
    assert [(s.layer, round(s.width / MIL)) for s in sig] == [(0, 10), (0, 10), (2, 10)]
    assert len({s.trace for s in sig}) == 1  # three runs that meet end to end are one trace
    for point in (sig[0].a, sig[-1].b):  # the two free ends lie on R1 pad 2 and on R2's SIG pad on the other side
        assert any(p.net == "SIG" and p.part and distance(Shape((point,)), p.shape) < 0.3 for p in b.pads), point
    arc = [s for s in b.segments if s.net == "GND"]
    assert all(s.arc and s.layer == 1 for s in arc) and len(arc) == 6
    assert sum(s.length for s in arc) == pytest.approx(100 * MIL * 3.14159265 / 2, rel=1e-3)
    assert b.stats["arc_segments_as_chords"] == 1 and b.stats["bottom_components"] == 1


def test_the_editor_database_reads_the_same(tmp_path, epro):
    """A project database: packed documents, the footprint named by the device, one footprint changed on the board."""
    pack = lambda rows: "base64" + base64.b64encode(gzip.compress(text(rows).encode())).decode()  # noqa: E731
    wide = [["DOCTYPE", "FOOTPRINT", "1.8"], ["HEAD", {"uuid": "b1_c1", "title": "R0603"}],
            *[r for r in R0603 if r[0] == "PAD" and r[5] == "1"],
            ["PAD", "e2", 0, "", 1, "2", 30, 10, 0, None, ["RECT", 60, 34, 0], [], 0, 0, 90, 1, 0, 2, 2, 0, 0, 0]]
    path = tmp_path / "demo.eprj"
    db = sqlite3.connect(path)
    db.execute("create table documents (uuid, title, docType, dataStr)")
    db.execute("create table components (uuid, title, docType, dataStr)")
    db.execute("create table attributes (key, value, device_uuid)")
    db.execute("insert into documents values ('b1', 'PCB1', 3, ?)", (pack(board(footprint_attr=False, own=[wide])),))
    db.executemany("insert into components values (?, ?, 4, ?)", [("fp-r", "R0603", pack(R0603)), ("fp-j", "HDR", text(HEADER))])
    db.executemany("insert into attributes values ('Footprint', ?, ?)", [("fp-r", "dev-fp-r"), ("fp-j", "dev-fp-j")])
    db.commit()
    db.close()
    a, b = read_board(epro), read_board(path)
    assert [(p.owner, p.number, p.net, p.layers, p.at) for p in a.pads] == [(p.owner, p.number, p.net, p.layers, p.at) for p in b.pads]
    assert a.segments == b.segments and a.outline == b.outline
    box = lambda p: round((p.shape.box[2] - p.shape.box[0]) / MIL)  # noqa: E731
    assert box(pad(a, "R1", "2")) == 32 and box(pad(b, "R1", "2")) == 60 and box(pad(b, "R2", "2")) == 34


def test_every_board_gate_runs_on_it(epro):
    gates = run_gates(epro)
    assert len(gates) == 29 and {g.id for g in gates} >= {"PCB-UNROUTED", "PCB-CLEARANCE", "PCB-NETLIST"}
    assert all(g.status in ("PASS", "FAIL", "REMARK", "NOT_RUN") for g in gates)
    unrouted = next(g for g in gates if g.id == "PCB-UNROUTED")
    assert unrouted.status == "FAIL" and any("GND" in f.objects for f in unrouted.findings)  # GND is not routed here


def test_a_file_that_is_no_project_is_refused(tmp_path):
    path = tmp_path / "x.epro"
    path.write_bytes(b"not a project")
    with pytest.raises(ValueError, match="not an EasyEDA Pro project"):
        read_board(path)


# --- sheets -----------------------------------------------------------------------------------------------------

def symbol(kind, pins, section=""):
    rows = [["DOCTYPE", "SYMBOL", "1.1"], ["HEAD", {"symbolType": kind}], ["PART", section, {"BBOX": [-10, -10, 10, 10]}]]
    for i, (number, x, y, turn) in enumerate(pins):
        rows += [["PIN", f"p{i}", 1, None, x, y, 10, turn, None, 0, 0, 1],
                 ["ATTR", f"p{i}n", f"p{i}", "NAME", f"P{number}", False, True, 0, 0, 0, "st", 0],
                 ["ATTR", f"p{i}u", f"p{i}", "NUMBER", number, False, True, 0, 0, 0, "st", 0],
                 ["ATTR", f"p{i}t", f"p{i}", "Pin Type", "Passive", False, False, 0, 0, 0, "st", 0]]
    return rows


TWO_PIN = symbol(2, [("1", -20, 0, 0), ("2", 20, 0, 180)], "R.1")
BENT = symbol(2, [("1", 0, 0, 0), ("2", 20, 10, 180)], "J.1")  # not symmetric: a mirror or a wrong turn moves pin 2
FLAG = symbol(18, [("1", 0, 0, 90)])
PORT = symbol(19, [("1", 0, 0, 0)])


def sheet():
    def comp(cid, section, x, y, rot, mirror, sym, **attrs):
        rows = [["COMPONENT", cid, section, x, y, rot, mirror, {}, 0], ["ATTR", cid + "s", cid, "Symbol", sym, None, None, None]]
        return rows + [["ATTR", cid + k, cid, k.replace("_", " "), v, None, None, None] for k, v in attrs.items()]

    rows = [["DOCTYPE", "SCH", "1.1"], ["HEAD", {"version": "2"}]]
    rows += comp("s1", "R.1", 100, 100, 0, 0, "sym-r", Designator="R1", Device="dev-fp-r")   # pins at (80,100) and (120,100)
    rows += comp("s2", "R.1", 300, 100, 90, 0, "sym-r", Designator="R2", Device="dev-fp-r")  # pins at (300,80) and (300,120)
    # J1 is turned 90 and mirrored: pin 2 (20, 10) turns to (-10, 20), mirrors to (10, 20): it lands at (210, 320)
    rows += comp("s3", "J.1", 200, 300, 90, 1, "sym-j", Designator="J1", Device="dev-fp-j")
    rows += comp("s4", "", 80, 100, 0, 0, "sym-flag", Global_Net_Name="GND", Name="GND")      # a flag right on R1 pin 1
    rows += comp("s5", "", 300, 150, 0, 0, "sym-flag", Global_Net_Name="GND", Name="GND")
    rows += comp("s6", "", 200, 250, 0, 0, "sym-port", Name="SIG")
    rows += comp("s7", "", 0, 0, 0, 0, "sym-frame")
    rows += [
        ["WIRE", "w1", [[120, 100, 200, 100], [200, 100, 300, 100], [300, 100, 300, 80]], "st", 0],  # R1.2 to R2.1
        ["ATTR", "w1n", "w1", "NET", "SIG", 0, 0, 0, 0, 0, "st", 0],
        ["WIRE", "w2", [[300, 120, 300, 150]], "st", 0], ["ATTR", "w2n", "w2", "NET", "", 0, 0, 0, 0, 0, "st", 0],  # R2.2 to the flag
        ["WIRE", "w3", [[200, 250, 200, 300]], "st", 0],  # the port to J1 pin 1
        ["WIRE", "w4", [[210, 320, 250, 320], [250, 320, 250, 150], [250, 150, 300, 150]], "st", 0],  # J1 pin 2 to GND
        ["WIRE", "w5", [[150, 100, 150, 400]], "st", 0], ["ATTR", "w5n", "w5", "NET", "FAR", 0, 0, 0, 0, 0, "st", 0],  # ends on w1's middle
    ]
    return rows


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "full.epro"
    devices = {"dev-fp-r": {"attributes": {"Footprint": "fp-r", "Value": "10k"}}, "dev-fp-j": {"attributes": {"Footprint": "fp-j"}}}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("project.json", json.dumps({
            "schematics": {"sch1": {"name": "Main", "sheets": [{"name": "Power", "id": 1, "uuid": "u1"}]}},
            "pcbs": {"b1": "PCB1"}, "boards": {"main": {"schematic": "sch1", "pcb": "b1"}}, "devices": devices,
            "footprints": {"fp-r": {"title": "R0603"}, "fp-j": {"title": "HDR"}}}))
        z.writestr("PCB/b1.epcb", text(board()))
        z.writestr("FOOTPRINT/fp-r.efoo", text(R0603))
        z.writestr("FOOTPRINT/fp-j.efoo", text(HEADER))
        z.writestr("SHEET/sch1/1.esch", text(sheet()))
        for name, rows in (("sym-r", TWO_PIN), ("sym-j", BENT), ("sym-flag", FLAG), ("sym-port", PORT),
                           ("sym-frame", [["DOCTYPE", "SYMBOL", "1.1"], ["HEAD", {"symbolType": 20}]])):
            z.writestr(f"SYMBOL/{name}.esym", text(rows))
    return path


def test_nets_are_worked_out_from_where_pins_and_wires_lie(project):
    from makepcb.schematic_reader import read_schematic
    sch = read_schematic(project)
    assert [s.name for s in sch.sheets.values()] == ["Power"]
    nets = {net.name: sorted(f"{sch.parts[p].refdes}.{sch.parts[p].pins[i].number}" for p, i in net.pins
                             if not sch.parts[p].port) for net in sch.nets}
    # FAR's wire ends on the middle of SIG's wire: one net, and it keeps one of the two names
    assert sorted(nets.values()) == [["J1.1", "R1.2", "R2.1"], ["J1.2", "R1.1", "R2.2"]]
    assert {name for name, pins in nets.items() if "R1.1" in pins} == {"GND"}
    assert sch.supply_names == {"GND"} and sch.stats["parts_without_symbol"] == []
    parts = {p.refdes: p for p in sch.parts.values() if not p.port}
    assert parts["R1"].value == "10k" and parts["R1"].pattern == "fp-r" and sch.patterns["fp-r"] == ("R0603", {"1": "1", "2": "2"})
    assert parts["J1"].pins[1].tip == pytest.approx((210 * 0.254, 320 * 0.254))
    assert sum(p.port for p in sch.parts.values()) == 3  # two flags and a port; the sheet's frame is no part
    wire = next(w for net in sch.nets for w in net.wires if w.points[0] == pytest.approx((120 * 0.254, 100 * 0.254)))
    assert wire.ends[0].kind == "Pin" and sch.parts[str(wire.ends[0].obj)].refdes == "R1" and wire.ends[1].kind == "Wire"


def test_a_project_is_checked_whole_the_board_against_its_own_sheets(project):
    gates = {g.id: g for g in run_gates(project)}
    assert len(gates) == 43  # 14 for the sheets, 29 for the board
    netlist = gates["PCB-NETLIST"]
    assert netlist.status == "PASS", [f.message for f in netlist.findings]
    assert netlist.numbers["schematic_nets"] == netlist.numbers["board_nets"] == 2
    assert gates["SCH-WIRE-FORM"].status == "NOT_RUN" and "DipTrace" in gates["SCH-WIRE-FORM"].note


def test_a_changed_wire_shows_in_the_netlist_gate(project, tmp_path):
    moved = tmp_path / "moved.epro"
    with zipfile.ZipFile(project) as src, zipfile.ZipFile(moved, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.endswith(".esch"):  # J1 pin 2 now goes to SIG, not to GND
                data = data.replace(b"[250, 320, 250, 150], [250, 150, 300, 150]", b"[250, 320, 250, 250], [250, 250, 200, 250]")
            dst.writestr(item, data)
    netlist = next(g for g in run_gates(moved) if g.id == "PCB-NETLIST")
    assert netlist.status == "FAIL" and any("J1" in " ".join(f.objects) + f.message for f in netlist.findings)


def test_an_outline_drawn_in_pieces_is_one_ring(tmp_path, epro):
    out = tmp_path / "pieces.epro"
    pieces = [["POLY", "o1", 0, "", 11, 4, [0, 0, "L", 2000, 0, 2000, 1000], 0], ["POLY", "o2", 0, "", 11, 4, [0, 1000, "L", 0, 2], 0],
              ["POLY", "o3", 0, "", 11, 4, [2000, 1000, "ARC", 30, 0, 1000], 0], ["POLY", "o4", 0, "", 11, 4, ["CIRCLE", 500, 500, 50], 0]]
    with zipfile.ZipFile(epro) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.endswith(".epcb"):
                rows = [json.loads(line) for line in data.decode().splitlines()]
                data = text([r for r in rows if r[:2] != ["POLY", "e1"]] + pieces).encode()
            dst.writestr(item, data)
    b = read_board(out)
    xs, ys = zip(*b.outline)
    assert min(xs) == pytest.approx(0.0) and max(xs) == pytest.approx(2000 * MIL) and min(ys) == pytest.approx(0.0)
    assert max(ys) > 1000 * MIL and len(b.outline) > 5  # the arc bulges past its chord; the 2 mil gap at (0, 0) closes


def test_a_project_with_two_boards_asks_which(project, tmp_path):
    two = tmp_path / "two.epro"
    with zipfile.ZipFile(project) as src, zipfile.ZipFile(two, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "project.json":
                index = json.loads(data)
                index["pcbs"]["b2"] = "PCB2"
                index["schematics"]["sch2"] = {"name": "Other", "sheets": [{"name": "P1", "id": 1, "uuid": "u2"}]}
                index["boards"]["other"] = {"schematic": "sch2", "pcb": "b2"}
                data = json.dumps(index).encode()
            dst.writestr(item, data)
        dst.writestr("PCB/b2.epcb", text([r for r in board() if r[0] != "LINE"]))
        dst.writestr("SHEET/sch2/1.esch", text([r for r in sheet() if r[:2] != ["WIRE", "w1"]]))
    with pytest.raises(ValueError, match="holds 2 boards.*two.epro#PCB1"):
        run_gates(two)
    first = {g.id: g for g in run_gates(two, document="PCB1")}
    second = {g.id: g for g in run_gates(two.with_name("two.epro#pcb2"))}
    assert first["PCB-NETLIST"].status == "PASS"
    assert second["PCB-NETLIST"].status == "FAIL"  # its own sheet lacks the wire the board's nets still have


# --- edits written back -----------------------------------------------------------------------------------------

def edits_for(b):
    sig = [s for s in b.segments if s.net == "SIG" and s.layer == 0]
    a, corner, c = sig[0].a, sig[0].b, sig[1].b
    return [
        {"net": "SIG", "layer": "Top", "width": 0.3, "old": [list(a), list(corner), list(c)], "new": [list(a), list(c)]},
        {"op": "add", "net": "GND", "width": 0.25, "via": {"pad": 0.6, "drill": 0.3},
         "points": [[5.0, 5.0], [8.0, 5.0], [8.0, 9.0]], "layers": ["Top", "Bottom"]},
        {"op": "remove", "net": "SIG", "layer": "Bottom", "points": [list(s) for s in (b.segments[2].a, b.segments[2].b)]},
        {"op": "move", "ref": "R1", "dx": 1.0, "dy": 0.5, "rotate": 90.0, "about": [500 * MIL, 500 * MIL]},
    ]


@pytest.mark.parametrize("form", ["archive", "database"])
def test_edits_go_into_a_copy_that_reads_back_as_the_proposal(tmp_path, epro, form):
    from makepcb.cleanup import apply
    from makepcb.easyeda_apply import write_edits
    source = epro
    if form == "database":
        source = tmp_path / "demo.eprj"
        db = sqlite3.connect(source)
        db.execute("create table documents (uuid, title, docType, dataStr)")
        db.execute("create table components (uuid, title, docType, dataStr)")
        db.execute("create table attributes (key, value, device_uuid)")
        pack = "base64" + base64.b64encode(gzip.compress(text(board()).encode())).decode()
        db.execute("insert into documents values ('b1', 'PCB1', 3, ?)", (pack,))
        db.executemany("insert into components values (?, ?, 4, ?)", [("fp-r", "R0603", text(R0603)), ("fp-j", "HDR", text(HEADER))])
        db.commit()
        db.close()
    before = source.read_bytes()
    b = read_board(source)
    edits = edits_for(b)
    out = tmp_path / ("out" + source.suffix)
    write_edits(source, edits, out)
    assert source.read_bytes() == before
    got, want = read_board(out), apply(b, edits)
    key = lambda s: (s.net, s.layer, *sorted((tuple(round(v, 3) for v in s.a), tuple(round(v, 3) for v in s.b))), round(s.width, 3))  # noqa: E731
    assert sorted(map(key, got.segments)) == sorted(map(key, want.segments))
    assert sum(p.via for p in got.pads) == 2 and len(got.segments) == len(b.segments) - 1 + 2 - 1
    assert pad(got, "R1", "2").at == pytest.approx(pad(want, "R1", "2").at, abs=1e-3)
    assert pad(got, "R1", "2").at == pytest.approx((500 * MIL - 10 * MIL + 1.0, 500 * MIL + 30 * MIL + 0.5), abs=1e-3)
    assert got.outline == b.outline and len(got.pours) == 1  # what no edit names is still there


def test_an_edit_that_does_not_fit_leaves_no_file(tmp_path, epro):
    from makepcb.easyeda_apply import main, write_edits
    out = tmp_path / "out.epro"
    with pytest.raises(ValueError, match="no track from"):
        write_edits(epro, [{"op": "remove", "net": "SIG", "layer": "Top", "points": [[1.0, 1.0], [2.0, 2.0]]}], out)
    assert not out.exists()
    with pytest.raises(ValueError, match="never written"):
        write_edits(epro, edits_for(read_board(epro)), epro)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"schema": "makepcb.edits.v1", "source_sha256": "0" * 64, "edits": edits_for(read_board(epro))}))
    assert main([str(epro), str(plan), "--out", str(out)]) == 2 and not out.exists()  # made from another revision


# --- the archive of editor 3, and what else a board holds ------------------------------------------------------------

def stream(kind, uuid, meta, rows):
    """The rows above as editor 3 writes them: records with named fields, a sheet and a symbol with Y down."""
    out = [({"type": "DOCHEAD"}, {"docType": kind, "uuid": uuid}), ({"type": "META", "id": "META"}, meta)]
    for r in rows:
        t, f = r[0], None
        key = lambda *k: json.dumps([t, *k])  # noqa: E731, B023
        if kind in ("PCB", "FOOTPRINT"):
            if t == "LAYER":
                out.append(({"type": t, "id": key(r[1])}, {"layerType": r[2], "layerName": r[3], "use": bool(r[4] & 1)}))
            elif t == "COMPONENT":
                f = {"layerId": r[3], "x": r[4], "y": r[5], "angle": r[6], "attrs": {}}
            elif t == "ATTR":
                f = {"parentId": r[3], "layerId": r[4], "x": r[5], "y": r[6], "key": r[7], "value": r[8], "fontSize": 45, "strokeWidth": 6}
            elif t == "PAD":
                land = {"padType": "POLYGON", "path": r[10][1]} if r[10][0] == "POLY" else \
                    {"padType": r[10][0], "width": r[10][1], "height": r[10][2]}
                f = {"netName": r[3], "layerId": r[4], "num": r[5], "centerX": r[6], "centerY": r[7], "padAngle": r[8],
                     "hole": {"holeType": r[9][0], "width": r[9][1], "height": r[9][2]} if r[9] else None, "defaultPad": land}
            elif t == "PAD_NET":
                out.append(({"type": t, "id": key(r[1], r[2], "x")}, {"padNet": r[3]}))
            elif t == "VIA":
                f = {"netName": r[3], "centerX": r[5], "centerY": r[6], "holeDiameter": r[7], "viaDiameter": r[8]}
            elif t == "LINE":
                f = {"netName": r[3], "layerId": r[4], "startX": r[5], "startY": r[6], "endX": r[7], "endY": r[8], "width": r[9]}
            elif t == "POLY":
                f = {"netName": r[3], "layerId": r[4], "width": r[5], "path": r[6]}
            elif t == "POUR":
                f = {"netName": r[3], "layerId": r[4], "width": r[5], "name": r[6], "order": r[7], "path": r[8]}
            elif t == "POURED":
                out.append(({"type": t, "id": key(r[2])}, {"pourFill": []}))
            elif t == "NET":
                out.append(({"type": t, "id": key(r[1])}, {"differentialName": r[5], "isPositiveNet": bool(r[6])}))
            elif t == "RULE" and r[1] == "1":
                out.append(({"type": t, "id": json.dumps([t, "SAFE", r[2]])}, {"ruleContext": {"safeSpacing": [{"content": r[4][1]}]}}))
            elif t == "RULE":
                out.append(({"type": t, "id": json.dumps([t, "TRACK", r[2]])}, {"ruleContext": {"track": {"content": [{"stroMin": r[4][1]}]}}}))
        elif kind == "SYMBOL":
            if t == "PIN":
                f = {"partId": "S.1", "x": r[4], "y": -r[5], "length": r[6], "rotation": -r[7]}
            elif t == "ATTR":
                f = {"parentId": r[2], "key": {"NUMBER": "Pin Number", "NAME": "Pin Name"}.get(r[3], r[3]), "value": r[4]}
        elif t == "COMPONENT":
            f = {"partId": r[2] or "pid1", "x": r[3], "y": -r[4], "rotation": r[5], "isMirror": bool(r[6])}
        elif t == "ATTR":
            f = {"parentId": r[2], "key": r[3], "value": r[4]}
        elif t == "WIRE":
            out.append(({"type": t, "id": r[1]}, {}))
            out += [({"type": "LINE", "id": f"{r[1]}-{i}"}, {"lineGroup": r[1], "startX": a, "startY": -b, "endX": c, "endY": -d})
                    for i, (a, b, c, d) in enumerate(r[2])]
        if f is not None:
            out.append(({"type": t, "id": r[1]}, f))
    return "".join(f"{json.dumps(h)}||{json.dumps(f)}|\n" for h, f in out)


def test_the_archive_of_editor_3_reads_as_the_same_project(project, tmp_path):
    from makepcb.schematic_reader import read_schematic
    path = tmp_path / "full.epro2"
    rows = [r for r in board() if r[0] != "ARC"]  # no routed arc of that editor was seen: its fields are not guessed
    parts = [stream("BOARD", "pair1", {"title": "main"}, []), stream("SCH", "sch1", {"title": "Main", "board": "pair1"}, []),
             stream("PCB", "b1", {"title": "PCB1", "board": "pair1"}, rows),
             stream("PCB", "b2", {"title": "PCB1_1", "board": ""}, rows),  # a copy of the board tied to no schematic
             stream("SCH_PAGE", "u1", {"title": "Power", "schematic": "sch1", "zIndex": 1}, sheet()),
             stream("FOOTPRINT", "fp-r", {"title": "R0603"}, R0603), stream("FOOTPRINT", "fp-j", {"title": "HDR"}, HEADER),
             stream("DEVICE", "dev-fp-r", {"title": "R", "attributes": {"Footprint": "fp-r", "Value": "10k"}}, []),
             stream("DEVICE", "dev-fp-j", {"title": "J", "attributes": {"Footprint": "fp-j"}}, []),
             stream("SYMBOL", "sym-frame", {"title": "frame", "docType": 20}, [])]
    parts += [stream("SYMBOL", name, {"title": name, "docType": kind}, sym)
              for name, kind, sym in (("sym-r", 2, TWO_PIN), ("sym-j", 2, BENT), ("sym-flag", 18, FLAG), ("sym-port", 19, PORT))]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("full.epru", "".join(parts))
    old, new = read_board(project), read_board(tmp_path / "full.epro2#PCB1")
    facts = lambda b: sorted((p.owner, p.number, p.net or "", tuple(sorted(p.layers or ())), p.at, round(p.hole, 6)) for p in b.pads)  # noqa: E731
    assert facts(new) == facts(old) and new.outline == old.outline and len(new.pours) == 1
    assert [s for s in new.segments] == [s for s in old.segments if not s.arc]
    assert new.clearances == old.clearances and new.sizes == old.sizes
    nets = lambda s: sorted((n.name, sorted((s.parts[p].refdes, s.parts[p].pins[i].number) for p, i in n.pins)) for n in s.nets)  # noqa: E731
    assert nets(read_schematic(tmp_path / "full.epro2#PCB1")) == nets(read_schematic(project))
    by_id = {g.id: g for g in run_gates(tmp_path / "full.epro2#PCB1")}
    assert by_id["PCB-NETLIST"].status == "PASS", by_id["PCB-NETLIST"].findings


def test_copper_fills_and_declared_pairs_are_read(tmp_path):
    rows = board() + [["FILL", "e90", 0, "GND", 1, 0.2, 0, [["R", 1700, 300, 100, 50, 0, 0]], 0],
                      ["FILL", "e91", 0, "", 3, 0.2, 0, [["R", 0, 0, 10, 10, 0, 0]], 0],  # silk: no copper
                      ["REGION", "e92", 0, 1, 0.2, [5], [["R", 100, 900, 50, 50, 0, 0]], 0],
                      ["REGION", "e93", 0, 2, 0.2, [7], [["R", 100, 900, 50, 50, 0, 0]], 0],  # no pours here: tracks may pass
                      ["NET", "USB_P", None, None, 1, "USB", 1, None], ["NET", "USB_N", None, None, 1, "USB", 0, None]]
    path = tmp_path / "more.epro"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("project.json", json.dumps({"pcbs": {"b1": "PCB1"}}))
        z.writestr("PCB/b1.epcb", text(rows))
        z.writestr("FOOTPRINT/fp-r.efoo", text(R0603))
        z.writestr("FOOTPRINT/fp-j.efoo", text(HEADER))
    b = read_board(path)
    copper = [p for p in b.pads if p.copper]
    assert [(p.net, p.layers) for p in copper] == [("GND", frozenset({0}))] and b.stats["copper_shapes"] == 1
    assert copper[0].shape.filled and copper[0].shape.box == pytest.approx((1700 * MIL, 250 * MIL, 1800 * MIL, 300 * MIL))
    assert b.diff_pairs == [("USB_P", "USB_N", 0.0)]
    assert [(on, area.box) for on, area in b.keepouts] == [(frozenset({0}), pytest.approx((100 * MIL, 850 * MIL, 150 * MIL, 900 * MIL)))]


def test_the_database_of_editor_4_names_the_sheets_of_each_board(tmp_path):
    """An .eprj2: the same tables, plus the project's structure, which ties a board to its schematic."""
    from makepcb import easyeda_pro
    path = tmp_path / "v4.eprj2"
    db = sqlite3.connect(path)
    db.execute("create table documents (uuid, title, docType, dataStr)")
    db.execute("create table components (uuid, title, docType, dataStr)")
    db.execute("create table attributes (key, value, device_uuid)")
    db.execute("create table project_structures (ticket, structure)")
    db.executemany("insert into documents values (?, ?, ?, ?)", [
        ("b1", "pcb1", 3, text(board())), ("b2", "pcb2", 3, text(board())),
        ("u1", "main", 1, text(sheet())), ("u2", "other", 1, text([["DOCTYPE", "SCH", "1.1"]]))])
    db.execute("insert into project_structures values (1, ?)", (json.dumps({
        "schematics": {"s1": {"board": "pair1"}, "s2": {"board": "pair2"}},
        "sheets": {"u1": {"schematic_uuid": "s1", "zIndex": 1}, "u2": {"schematic_uuid": "s2", "zIndex": 1}},
        "pcbs": {"b1": {"board": "pair1"}, "b2": {"board": ""}}}),))
    db.commit()
    db.close()
    assert easyeda_pro.is_project(path)
    project = easyeda_pro.load(path)
    assert project.pairs == {"b1": "s1"} and easyeda_pro._sheets_of(project, "pcb1") == ["s1/0001-u1"]
