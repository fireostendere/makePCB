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
    rows += part("c3", 1, 300, 800, 0, "J1", "fp-j", {"1": "GND", "2": "SIG"})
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
