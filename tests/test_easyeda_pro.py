"""EasyEDA Pro projects read as boards. The project below is written here by hand, row by row."""

import base64
import gzip
import json
import math
import random
import re
import sqlite3
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from easyeda_conv.geom import Shape, distance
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
    assert all(s.arc and s.layer == 1 for s in arc) and len(arc) == 9  # within 0.01 mm of the arc
    assert sum(s.length for s in arc) == pytest.approx(100 * MIL * 3.14159265 / 2, rel=1e-3)
    assert b.stats["arc_segments_as_chords"] == 1 and b.stats["bottom_components"] == 1


def test_the_order_of_the_tracks_in_the_file_changes_nothing(tmp_path):
    """EasyEDA keeps the runs of a trace in any order and either way round. Here one trace of four runs with a jog,
    a branch, and two ways between the same pads, of which PCB-APPENDIX calls one spare."""
    from makepcb.board_gates import Layout, appendix, jogs, stub
    line = lambda x0, y0, x1, y1: ["LINE", "", 0, "SIG", 1, x0, y0, x1, y1, 10, 0]  # noqa: E731
    laid = [line(530, 510, 900, 510), line(900, 510, 910, 500), line(910, 500, 1200, 500), line(1200, 500, 1200, 700),
            line(1200, 700, 300, 700), line(300, 700, 300, 800), line(1200, 700, 1200, 900), line(1200, 900, 300, 900),
            line(300, 900, 300, 800)]
    rest = [r for r in board() if r[0] not in ("LINE", "ARC", "VIA")]
    seen = []
    for seed in range(6):
        rows, dice = list(laid), random.Random(seed)
        if seed:
            dice.shuffle(rows)
            rows = [r[:5] + r[7:9] + r[5:7] + r[9:] if dice.random() < 0.5 else r for r in rows]
        path = tmp_path / f"{seed}.epro"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("project.json", json.dumps({"pcbs": {"b1": "PCB1"}, "footprints": {}}))
            z.writestr("PCB/b1.epcb", text(rest + [[r[0], f"t{i}", *r[2:]] for i, r in enumerate(rows)]))
            z.writestr("FOOTPRINT/fp-r.efoo", text(R0603))
            z.writestr("FOOTPRINT/fp-j.efoo", text(HEADER))
        b = read_board(path)
        assert all(one.trace != two.trace or near(one.b, two.a) for one, two in zip(b.segments, b.segments[1:]))
        layout = Layout(b)
        seen.append([b.segments, *(gate(layout).findings for gate in (stub, appendix, jogs))])
    assert all(other == seen[0] for other in seen[1:])
    _, stubs, spare, bends = seen[0]
    assert not stubs and len(spare) == 1 and [f.message[:6] for f in bends] == ["zigzag"]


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
    assert len(gates) == 32 and {g.id for g in gates} >= {"PCB-UNROUTED", "PCB-CLEARANCE", "PCB-NETLIST"}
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
    from easyeda_conv.schematic_reader import read_schematic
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
    assert len(gates) == 46  # 14 for the sheets, 32 for the board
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
    below = next(s for s in b.segments if s.net == "SIG" and s.layer == 2)
    return [
        {"net": "SIG", "layer": "Top", "width": 0.3, "old": [list(a), list(corner), list(c)], "new": [list(a), list(c)]},
        {"op": "add", "net": "GND", "width": 0.25, "via": {"pad": 0.6, "drill": 0.3},
         "points": [[5.0, 5.0], [8.0, 5.0], [8.0, 9.0]], "layers": ["Top", "Bottom"]},
        {"op": "remove", "net": "SIG", "layer": "Bottom", "points": [list(below.a), list(below.b)]},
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
    if form == "archive":
        assert b"\n\n" not in zipfile.ZipFile(out).read("PCB/b1.epcb")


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
            elif t == "ARC":
                f = {"netName": r[3], "layerId": r[4], "startX": r[5], "startY": r[6], "endX": r[7], "endY": r[8], "angle": r[9],
                     "width": r[10], "arcType": "DOT"}
            elif t == "REGION":
                f = {"layerId": r[3], "width": r[4], "prohibitType": r[5], "path": r[6], "regionType": "PROHIBIT"}
            elif t == "CANVAS":
                out.append(({"type": t, "id": t}, {"originX": r[1], "originY": r[2]}))
            elif t == "POLY":
                f = {"netName": r[3], "layerId": r[4], "width": r[5], "path": r[6]}
            elif t == "POUR":
                f = {"netName": r[3], "layerId": r[4], "width": r[5], "name": r[6], "order": r[7], "path": r[8]}
            elif t == "POURED":
                out.append(({"type": t, "id": key(r[2])}, {"pourFill": []}))
            elif t == "NET":
                out.append(({"type": t, "id": key(r[1])}, {"differentialName": r[5], "isPositiveNet": bool(r[6])}))
            elif t == "RULE" and r[1] == "1":
                out.append(({"type": t, "id": json.dumps([t, "SAFE", r[2]])}, {"ruleState": "DEFAULT" if r[3] else "NORMAL", "ruleContext": {"safeSpacing": [{"content": r[4][1]}]}}))
            elif t == "RULE":
                out.append(({"type": t, "id": json.dumps([t, "TRACK", r[2]])}, {"ruleState": "DEFAULT" if r[3] else "NORMAL", "ruleContext": {"track": {"content": [{"stroMin": r[4][1]}]}}}))
        elif kind == "SYMBOL":
            if t == "PIN":
                f = {"partId": "S.1", "x": r[4], "y": -r[5], "length": r[6], "rotation": r[7]}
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


def whole_stream():
    rows = board()
    # a second rule set of each kind that is not the default: it must not take the default's place
    rows += [["RULE", "1", "wide", 0, ["mm", [[20.0]]]], ["RULE", "3", "wide", 0, ["mm", 30]]]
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
    return "".join(parts)


def test_the_archive_of_editor_3_reads_as_the_same_project(project, tmp_path):
    from easyeda_conv.schematic_reader import read_schematic
    path = tmp_path / "full.epro2"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("full.epru", whole_stream())
    old, new = read_board(project), read_board(tmp_path / "full.epro2#PCB1")
    facts = lambda b: sorted((p.owner, p.number, p.net or "", tuple(sorted(p.layers or ())), p.at, round(p.hole, 6)) for p in b.pads)  # noqa: E731
    assert facts(new) == facts(old) and new.outline == old.outline and len(new.pours) == 1
    assert new.segments == old.segments and any(s.arc for s in new.segments)
    assert new.clearances == old.clearances and new.sizes == old.sizes
    nets = lambda s: sorted((n.name, sorted((s.parts[p].refdes, s.parts[p].pins[i].number) for p, i in n.pins)) for n in s.nets)  # noqa: E731
    assert nets(read_schematic(tmp_path / "full.epro2#PCB1")) == nets(read_schematic(project))
    by_id = {g.id: g for g in run_gates(tmp_path / "full.epro2#PCB1")}
    assert by_id["PCB-NETLIST"].status == "PASS", by_id["PCB-NETLIST"].findings


def folder(path):
    """The same project as an .eprj3: a file for each page and each board, and Y up on the sheets and in the symbols."""
    docs = re.split(r'(?m)^(?=\{"type": "DOCHEAD"\})', whole_stream())[1:]

    def up(doc):
        found = []
        for line in doc.splitlines():
            start, _, fields = line.partition("||")
            f = json.loads(fields.rstrip("|"))
            if any(k in f for k in ("y", "startY")):
                f = {k: -v if k in ("y", "startY", "endY") else v for k, v in f.items()} | {"yAxisDirection": "up"}
            found.append(f"{start}||{json.dumps(f)}|")
        return "\n".join(found) + "\n"

    of = lambda *kinds: [d for d in docs if json.loads(d.splitlines()[0].partition("||")[2].rstrip("|"))["docType"] in kinds]  # noqa: E731
    files = {"demo.eprj3": json.dumps({"name": "demo", "format": "folder", "config": {"defaultSheet": ""}}),
             "sch/Main/Main.ecfg": of("SCH")[0],
             "sch/Main/Power.esch2": "".join([*map(up, of("SYMBOL")), *of("FOOTPRINT", "DEVICE"), *map(up, of("SCH_PAGE"))]),
             "pcb/PCB1.epcb2": "".join([*of("FOOTPRINT"), of("PCB")[0]])}
    for name, written in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(written)
    return path / "demo.eprj3"


def test_a_folder_of_files_reads_as_the_same_project(project, tmp_path, capsys):
    from makepcb.easyeda_apply import main
    from easyeda_conv.schematic_reader import read_schematic
    path = folder(tmp_path / "three")
    pins = lambda s: {(p.refdes, q.number): q.net for p in s.parts.values() for q in p.pins}  # noqa: E731
    here, there = read_schematic(project), read_schematic(path)
    assert pins(here) == pins(there) and any(pins(there).values())
    lands = lambda b: [(p.owner, p.number, p.net, p.at) for p in b.pads]  # noqa: E731
    here, there = read_board(project), read_board(path)
    assert lands(here) == lands(there) and here.segments == there.segments and there.outline
    by_id = {g.id: g for g in run_gates(path)}
    assert by_id["PCB-NETLIST"].status == "PASS", by_id["PCB-NETLIST"].findings
    page = tmp_path / "three" / "sch" / "Main" / "Power.esch2"
    page.write_text(page.read_text() + "\n")
    assert read_board(path).source_sha256 != there.source_sha256  # a change in any file of the folder is another revision
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"schema": "makepcb.edits.v1", "edits": edits_for(there), "source_sha256": there.source_sha256}))
    assert main([str(path), str(plan), "--out", str(tmp_path / "out.eprj3")]) == 2
    assert "only read here" in capsys.readouterr().err and not (tmp_path / "out.eprj3").exists()


def test_a_hole_in_a_copper_fill_is_no_copper(tmp_path):
    ring = lambda x, y, r: [x - r, y - r, "L", x + r, y - r, x + r, y + r, x - r, y + r, x - r, y - r]  # noqa: E731
    path = stream_file(tmp_path / "fill.epro2", stream("PCB", "b1", {"title": "PCB1"}, board()) + json.dumps(
        {"type": "FILL", "id": "f1"}) + "||" + json.dumps({"netName": "GND", "layerId": 1, "width": 0.2, "path": [
            ring(2000, 2000, 400), ["CIRCLE", 1800, 2000, 100, False], ring(2200, 2000, 100)[::-1][1:3] + ["L"] +
            [c for p in ((2100, 2100), (2300, 2100), (2300, 1900), (2100, 1900)) for c in p][2:], ring(2000, 2300, 50)]}) + "|\n")
    shape = next(p.shape for p in read_board(path).pads if p.copper)
    at = lambda x, y, r=0.0: Shape(((x * MIL, y * MIL),), r * MIL)  # noqa: E731
    assert not shape.contains(at(2200, 2000).points[0]) and distance(shape, at(2200, 2000, 20)) == pytest.approx(80 * MIL)
    assert shape.contains(at(2000, 2300).points[0])  # goes round as the outline does: EasyEDA fills it
    assert shape.contains(at(2000, 2000).points[0]) and distance(shape, at(2000, 1500, 20)) == pytest.approx(80 * MIL)


def test_a_circle_is_read_to_a_hundredth_of_a_millimetre():
    from easyeda_conv.easyeda_pro import _arc, _path
    from easyeda_conv.geom import polygon_area
    ring, _ = _path(["CIRCLE", 0, 0, 1000])  # a round board of 50 mm
    assert (1 - polygon_area(ring) / (3.14159265 * 1000 ** 2)) * 1000 * MIL / 2 < 0.01
    assert len(_arc((0, 0), (0, 20), 3.14159265, 0.01 / MIL)) == 13  # a small one by 15 degrees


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
    from easyeda_conv import easyeda_pro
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


# --- the saved history of editor 4 -----------------------------------------------------------------------------------

def test_the_history_cipher_is_aes_128_gcm():
    from easyeda_conv.easyeda_history import Gcm
    # test cases 1 and 2 of the GCM specification; the editor itself uses nonces of 16 bytes
    assert Gcm(bytes(16)).encrypt(bytes(12), b"").hex() == "58e2fccefa7e3061367f1d57a4e7455a"
    assert Gcm(bytes(16)).encrypt(bytes(12), bytes(16)).hex() == "0388dace60b6a392f328c2b971b2fe78ab6e47d42cec13bdf53a67b21257bddf"
    gcm = Gcm(bytes(range(16)))
    for size in (0, 1, 15, 16, 17, 1000):
        data = bytes(i % 251 for i in range(size))
        assert gcm.decrypt(bytes(range(16)), gcm.encrypt(bytes(range(16)), data)) == data
    closed = bytearray(gcm.encrypt(bytes(16), b"some records"))
    closed[3] ^= 1
    with pytest.raises(ValueError, match="damaged"):
        gcm.decrypt(bytes(16), bytes(closed))


SAVES = [("aa" * 16, None, 0), ("bb" * 16, "aa" * 16, 2)]  # id, the save before it, how many more pieces it took


def history_project(path, first, *later):
    """An .eprj2 as editor 4 leaves it: `documents` as they were once, the saves in the history. `later` are the pieces
    of the second save, up to three."""
    from easyeda_conv.easyeda_history import Gcm
    db = sqlite3.connect(path)
    db.execute("create table documents (uuid, title, docType, dataStr)")
    db.execute("insert into documents values ('b1', 'PCB1', 3, ?)", (text([r for r in board() if r[0] != "LINE"]),))  # out of date
    db.execute("create table components (uuid, title, docType, dataStr)")
    db.execute("create table attributes (key, value, device_uuid)")
    db.execute("create table projects (uuid, branch_uuid)")
    db.execute("insert into projects values ('p', 'br-1')")
    db.execute("create table branches (uuid, history_uuid, node)")
    db.execute("create table history_data (id integer primary key, uuid unique, history_uuid, dataStr)")
    db.execute("create table project_history_br_1 (id integer primary key, uuid, parent, snapshot, key, num integer default 0)")
    db.executemany("insert into branches values (?, ?, ?)", [("start", None, 1), ("br-1", ("bb" if later else "aa") * 16, 0)])
    for (entry, parent, _), pieces in zip(SAVES, ([first], list(later))):
        if pieces:
            db.execute("insert into project_history_br_1 (uuid, parent, key, num) values (?, ?, ?, ?)",
                       (entry, parent, "0f" * 16, len(pieces) - 1))
        for n, piece in enumerate(pieces):
            data = base64.b64encode(Gcm(b"\x0f" * 16).encrypt(bytes.fromhex(entry), gzip.compress(piece.encode()))).decode()
            db.execute("insert into history_data (uuid, history_uuid, dataStr) values (?, ?, ?)",
                       (entry if n == 0 else f"{entry}-{n}", entry, data))
    db.commit()
    db.close()
    return path


def head(uuid, *rest):
    return "\n".join([f'{{"type":"DOCHEAD","ticket":900}}||{{"docType":"PCB","uuid":"{uuid}"}}|', *rest])


def test_a_project_saved_in_editor_4_is_read_from_its_history(project, tmp_path):
    from easyeda_conv.schematic_reader import read_schematic
    plain = history_project(tmp_path / "one.eprj2", whole_stream())
    old, new = read_board(project), read_board(tmp_path / "one.eprj2#PCB1")
    assert new.segments == old.segments and new.clearances == old.clearances and new.sizes == old.sizes
    assert len(read_schematic(tmp_path / "one.eprj2#PCB1").nets) == len(read_schematic(project).nets)
    assert plain.exists()
    later = history_project(
        tmp_path / "more.eprj2", whole_stream(),
        head("b1", '{"type":"LINE","ticket":901,"id":"e5"}||'),  # taken out; the editor writes no closing bar here
        head("b1", '{"type":"VIA","ticket":902,"id":"e2"}||{"netName":"SIG","centerX":900,"centerY":500,"holeDiameter":12,"viaDiameter":24}|'),
        head("b2", '{"type":"DELETE_DOC","ticket":903,"id":"DELETE_DOC"}||{"isDelete":true}'))
    b = read_board(later)  # one board is left: no name is needed
    assert len(b.segments) == len(old.segments) - 1 and not any(s.net == "SIG" and s.layer == 2 for s in b.segments)
    assert [p.at for p in b.pads if p.via] == [pytest.approx((900 * MIL, 500 * MIL))]


def test_a_history_with_a_hole_is_refused(tmp_path):
    path = history_project(tmp_path / "hole.eprj2", whole_stream(), head("b1"))
    db = sqlite3.connect(path)
    db.execute("delete from history_data where uuid = ?", ("aa" * 16,))
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="history lacks the save"):
        read_board(tmp_path / "hole.eprj2#PCB1")


@pytest.mark.parametrize("form", ["history", "archive"])
def test_edits_go_into_a_stream_as_one_more_save(tmp_path, form):
    from easyeda_conv import easyeda_pro
    from makepcb.cleanup import apply
    from makepcb.easyeda_apply import _copper, _differ, write_edits
    if form == "history":
        source = history_project(tmp_path / "v4.eprj2", whole_stream(), head("b1"))
    else:
        source = tmp_path / "v3.epro2"
        with zipfile.ZipFile(source, "w") as z:
            z.writestr("v3.epru", whole_stream())
    before = source.read_bytes()
    named = source.with_name(source.name + "#PCB1")
    b = read_board(named)
    edits = edits_for(b) + [{"op": "move", "ref": "R2", "dx": 0.0, "dy": 1.0, "rotate": 90.0, "about": [1500 * MIL, 500 * MIL]}]
    out = tmp_path / ("out" + source.suffix)
    write_edits(named, edits, out)
    assert source.read_bytes() == before
    assert not any(map(_differ, _copper(read_board(out.with_name(out.name + "#PCB1"))), _copper(apply(b, edits))))
    untouched = lambda f: easyeda_pro.load(f).boards["b2"]  # noqa: E731
    assert untouched(out) == untouched(source)
    parts = {r[1]: r for r in easyeda_pro.load(out).boards["b1"] if r[0] in ("COMPONENT", "ATTR")}
    # as the editor turns them: a mark on the top with its part, one under the board the other way
    assert (parts["c1"][6], parts["c1a"][17], parts["c2"][6], parts["c2a"][17]) == (90, 90, 180, -90)
    if form == "history":  # nothing saved before is rewritten: the editor's version list goes on from it
        rows = lambda f: sqlite3.connect(f).execute("select uuid, dataStr from history_data order by id").fetchall()  # noqa: E731
        assert rows(out)[:-1] == rows(source)
        entry, parent = sqlite3.connect(out).execute("select uuid, parent from project_history_br_1 order by id desc").fetchone()
        assert parent == "bb" * 16 and sqlite3.connect(out).execute("select history_uuid from branches where uuid = 'br-1'").fetchone() == (entry,)
        again = tmp_path / "again.eprj2"  # and a copy can itself be edited
        write_edits(out.with_name(out.name + "#PCB1"), [{"op": "remove", "net": "GND", "vias": [[8.0, 5.0]]}], again)
        assert sum(p.via for p in read_board(again.with_name("again.eprj2#PCB1")).pads) == 1


def test_a_part_stands_on_its_footprints_origin(epro, tmp_path):
    moved = [R0603[0], ["CANVAS", 40, -15, "mm"], *R0603[1:]]
    path = tmp_path / "origin.epro"
    with zipfile.ZipFile(epro) as old, zipfile.ZipFile(path, "w") as z:
        for item in old.infolist():
            z.writestr(item, text(moved) if item.filename == "FOOTPRINT/fp-r.efoo" else old.read(item.filename))
    was, now = pad(read_board(epro), "R1", "1").at, pad(read_board(path), "R1", "1").at
    assert now == pytest.approx((was[0] - 40 * MIL, was[1] + 15 * MIL))


def test_a_part_the_project_keeps_off_the_board_is_not_missing_there(project, tmp_path):
    path = tmp_path / "off.epro"
    extra = [["COMPONENT", "s9", "R.1", 700, 700, 0, 0, {}, 0], ["ATTR", "s9s", "s9", "Symbol", "sym-r"],
             ["ATTR", "s9d", "s9", "Designator", "SW9"]]
    off, on = (["ATTR", "s9c", "s9", "Convert to PCB", word] for word in ("no", "yes"))
    twin = [[*r] for r in extra]  # a second part of the same designator that is meant for the board
    for r in twin:
        r[1] = r[1].replace("s9", "s8")
        r[2] = r[2].replace("s9", "s8")
    for marks, status in (([off], "PASS"), ([on], "FAIL"), ([off, *twin], "FAIL")):
        with zipfile.ZipFile(project) as old, zipfile.ZipFile(path, "w") as z:
            for item in old.infolist():
                z.writestr(item, text(sheet() + extra + marks) if item.filename.endswith(".esch") else old.read(item.filename))
        assert {g.id: g for g in run_gates(path)}["PCB-NETLIST"].status == status


def test_the_keep_outs_of_a_stream_are_read(tmp_path):
    ring = [["R", 100, 900, 50, 50, 0, 0]]
    rows = board() + [["REGION", "k1", 0, 1, 0.2, ["TRACK", "FILL"], ring], ["REGION", "k2", 0, 12, 0.2, [5], ring],
                      ["REGION", "k3", 0, 2, 0.2, ["COPPER"], ring]]  # pours alone are kept out: tracks may pass
    path = tmp_path / "keep.epro2"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("keep.epru", stream("PCB", "b1", {"title": "PCB1"}, rows))
    assert [on for on, _ in read_board(path).keepouts] == [frozenset({0}), None]


def test_a_refused_edit_leaves_the_source_and_the_file_at_out_alone(tmp_path):
    import os

    from makepcb.easyeda_apply import write_edits
    source, out, alias = history_project(tmp_path / "s.eprj2", whole_stream()), tmp_path / "out.eprj2", tmp_path / "alias.eprj2"
    named, before = tmp_path / "s.eprj2#PCB1", source.read_bytes()
    out.write_bytes(b"an earlier copy")
    os.link(source, alias)  # the source under another path, as a second mount or another letter case names it
    with pytest.raises(ValueError, match="no track from"):
        write_edits(named, [{"op": "remove", "net": "SIG", "layer": "Top", "points": [[1.0, 1.0], [2.0, 2.0]]}], out)
    with pytest.raises(ValueError, match="never written"):
        write_edits(named, edits_for(read_board(named)), alias)
    assert out.read_bytes() == b"an earlier copy" and source.read_bytes() == alias.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["alias.eprj2", "out.eprj2", "s.eprj2"]


def test_a_point_halfway_between_two_steps_is_written_too(tmp_path):
    from makepcb.easyeda_apply import _differ, write_edits
    ends = [184.675, -161.8261], [181.9685, -161.8261]
    source = stream_file(tmp_path / "half.epro2", stream("PCB", "b1", {"title": "PCB1"}, board() + [
        ["LINE", "e80", 0, "SIG", 1, *(v / MIL for p in ends for v in p), 10, 0]]))
    new = [[184.67499999999998, -161.8261], [183.0, -161.8261], [181.9685, -161.8261]]
    write_edits(source, [{"net": "SIG", "layer": "Top", "width": 0.254, "old": ends, "new": new}], tmp_path / "out.epro2")
    assert sum(s.net == "SIG" and s.a[0] > 180 for s in read_board(tmp_path / "out.epro2").segments) == 2
    track = lambda x, net="SIG": ((net, 0), ((x, 0.0), (0.25, 0.0), (5.0, 0.0)))  # noqa: E731
    assert not _differ([track(0.005)], [(track(0)[0], track(0.0049999)[1][::-1])]) and not _differ([track(1)] * 2, [track(1)] * 2)
    assert len(_differ([track(0.005)], [track(0.009)])) == len(_differ([track(1)], [track(1, "GND")])) == 2
    assert _differ([track(1)] * 2, [track(1)]) == [track(1)]


def stream_file(path, text):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("x.epru", text)
    return path


def test_a_log_is_read_whatever_order_and_names_it_has(project, tmp_path):
    from easyeda_conv import easyeda_pro
    from easyeda_conv.schematic_reader import read_schematic
    log = whole_stream() + "\n".join([
        head("b2", '{"type":"DELETE_DOC","ticket":901,"id":"DELETE_DOC"}||'),
        '{"type":"EDIT_HEAD","ticket":902}||{"editVersion":"4"}|', '{"type":"LINE","ticket":903,"id":"e5"}||',  # after a deleted board
        '{"type":"DOCHEAD","ticket":904}||{"docType":"SCH_PAGE","uuid":"u1"}|',
        '{"type":"WIRE","ticket":905,"id":"w1"}||', '{"type":"WIRE","ticket":906,"id":"w1"}||{}|',  # taken out and put back
        head("b1", '{"type":"NET","ticket":907,"id":"[\\"NET\\",\\"A||B\\"]"}||{"note":"one\u2028two"}|')])
    path = stream_file(tmp_path / "log.epro2", log)
    assert list(easyeda_pro.load(path).boards) == ["b1"]
    pins = lambda f: sorted((n.name, len(n.pins)) for n in read_schematic(f).nets)  # noqa: E731
    assert pins(path) == pins(project)
    plain = stream_file(tmp_path / "plain.epro2", whole_stream().replace('"ruleState": "DEFAULT", ', ""))
    assert read_board(tmp_path / "plain.epro2#PCB1").clearances and plain.exists()


@pytest.mark.parametrize("damage", ["update branches set history_uuid = null", "update projects set branch_uuid = 'start'",
                                    "update projects set branch_uuid = 'gone'", "drop table project_history_br_1",
                                    "update project_history_br_1 set key = null"])
def test_a_history_that_cannot_be_followed_is_never_replaced_by_the_old_tables(tmp_path, damage):
    db = sqlite3.connect(history_project(tmp_path / "odd.eprj2", whole_stream()))
    db.execute(damage)
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="history"):
        read_board(tmp_path / "odd.eprj2#PCB1")


def test_the_hole_of_a_blind_via_is_no_neighbour_of_copper_below_it(epro):
    from makepcb.board_gates import Layout, fab_limits
    from easyeda_conv.board_reader import Segment

    board = read_board(epro)
    via = replace(next(p for p in board.pads if p.via), at=(50.0, 50.0), shape=Shape(((50.0, 50.0),), 0.3), hole=0.3)
    track = Segment("GND", 3, 0.2, (45.0, 50.0), (55.0, 50.0), 1)
    for layers, found in ((None, 1), (frozenset({0, 3}), 1), (frozenset({0, 1}), 0)):
        gate = fab_limits(Layout(replace(board, layers=[0, 1, 2, 3], pads=[replace(via, layers=layers)], segments=[track], pours=[], holes=[], outline=())))
        assert [f.message for f in gate.findings].count("a trace is closer to a via hole than the fab allows") == found, layers


def test_the_distance_to_an_area_of_many_edges_is_that_of_the_nearest_pair():
    from easyeda_conv.geom import segment_distance

    dice = random.Random(1)
    for corners in (15, 16, 17, 80) * 10:
        ring, other = ([(x + dice.uniform(2, 5) * math.cos(2 * math.pi * i / n), y + dice.uniform(2, 5) * math.sin(2 * math.pi * i / n)) for i in range(n)]
                       for n, x, y in ((corners, 0, 0), (dice.choice((1, 2, 40)), dice.uniform(-12, 12), dice.uniform(-12, 12))))
        area, line = Shape(tuple(ring), filled=True), Shape(tuple(other), 0.1)
        plain = min(segment_distance(*one, *two) for one in area.edges() for two in line.edges())
        assert distance(area, line) == pytest.approx(0.0 if area.contains(line.points[0]) else max(0.0, plain - 0.1))


def test_a_project_of_easyeda_conv_is_checked_and_edited(tmp_path):
    """The file is what EasyEDA_conv makes of its own tests/fixtures/kicad_easyeda/mini.kicad_pcb. The copy written here lies in
    its tests as makepcb.epro2: make both anew when the form of either changes."""
    from makepcb import cleanup, easyeda_apply

    source, plan, copy = Path(__file__).parent / "fixtures" / "easyeda_conv.epro2", tmp_path / "plan.json", tmp_path / "copy.epro2"
    gates = {g.id: g.status for g in run_gates(source)}
    assert {gates[name] for name in ("SCH-NET", "PCB-NETLIST", "PCB-CLEARANCE", "PCB-FABLIMITS")} == {"PASS"}
    assert cleanup.main([str(source), "--out", str(plan)]) == 0 and len(json.loads(plan.read_text())["edits"]) == 3
    assert easyeda_apply.main([str(source), str(plan), "--out", str(copy)]) == 0
    before, after = read_board(source), read_board(copy)
    assert after.pads == before.pads and len(before.pads) == 9 and len(after.segments) == len(before.segments) + 1
