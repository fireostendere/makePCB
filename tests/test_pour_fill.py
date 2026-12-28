"""Pour copper computed by makePCB (pour_fill.py) on synthetic boards, and the gates on it."""

from __future__ import annotations

import json
from pathlib import Path

from easyeda_conv.board_reader import Fill, read_board
from easyeda_conv.geom import Shape, distance, rectangle
from makepcb.pour_fill import refill
from makepcb.synthetic import Pcb, base_board

from makepcb import main, run_gates

CLEARANCE = 'Clearance="0.25"'


def computed(pcb: Pcb, folder: Path) -> list[Fill]:
    return [p.fill for p in refill(read_board(pcb.write(folder))).pours]


def pens(fill: Fill) -> list[Shape]:
    """The pen strokes the fill is drawn with: its hatch lines and its spokes."""
    lines = [Shape(((lo, fill.top - k * fill.pitch), (hi, fill.top - k * fill.pitch)), fill.half_line)
             for k, row in fill.rows.items() for lo, hi, _ in row]
    return lines + [spoke for spoke, _ in fill.spokes]


def islands(fill: Fill) -> set[int]:
    return {island for row in fill.rows.values() for *_, island in row}


def test_the_copper_keeps_its_clearance_from_other_nets(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.pours.clear()
    pcb.pour(0, attrs=CLEARANCE)
    top, = computed(pcb, tmp_path)
    board = read_board(tmp_path / "board.dipxml")
    others = [s.shape for s in board.segments if s.layer == 0 and s.net != "GND"]
    others += [p.shape for p in board.pads if p.on(0) and p.net != "GND"]
    gap = min(distance(pen, o) for pen in pens(top) for o in others)
    assert 0.25 <= gap < 0.26  # the copper comes as close as the clearance lets it
    assert top.pitch == 0.1 - 0.0034 and top.half_line == 0.05  # DipTrace's own hatch
    assert top.island_at((10.0, 15.0)) is not None and top.island_at((11.0, 10.0)) is None


def test_a_thermal_pad_joins_by_spokes_a_direct_one_under_the_copper(tmp_path: Path) -> None:
    for spoke, spokes, covered in (("4 spoke", True, False), ("Direct", False, True)):
        pcb = base_board(spoke=spoke)
        top, _ = computed(pcb, tmp_path)
        r2 = next(p for p in read_board(tmp_path / "board.dipxml").pads if p.label == "R2 pad 2")
        assert bool([s for s, _ in top.spokes if distance(s, r2.shape) <= 0.0]) == spokes
        assert (top.island_at(r2.at) is not None) == covered
        assert top.islands_of(r2.shape, 0.001)  # either way the pad joins the copper


def test_a_later_pour_keeps_clear_of_an_earlier_pours_outline(tmp_path: Path) -> None:
    """DipTrace keeps the whole outline of another net's pour that pours first, its copper or
    not: a lower Priority pours first."""
    for poured in (True, False):
        pcb = Pcb()
        pcb.via("GND", (15.0, 15.0))
        pcb.pour(0, net="+5V", poured=poured, box=(2.0, 2.0, 8.0, 8.0), attrs='Priority="0"')
        pcb.pour(0, net="GND", attrs=f'Priority="1" {CLEARANCE}')
        small, gnd = computed(pcb, tmp_path)
        area = Shape(((2.0, 2.0), (8.0, 2.0), (8.0, 8.0), (2.0, 8.0)), filled=True)
        assert min(distance(pen, area) for pen in pens(gnd)) >= 0.25
        assert (small is not None and small.island_at((5.0, 5.0)) is not None) == poured


def _halves(attrs: str, tmp_path: Path) -> Fill:
    """A GND pour cut in two by a SIG trace at x = 10, a GND via in the left half only."""
    pcb = Pcb()
    pcb.trace("SIG", [(10.0, 0.2), (10.0, 19.8, 0, 0.5)])
    pcb.via("GND", (5.0, 10.0))
    pcb.pour(0, attrs=f"{CLEARANCE} {attrs}")
    return computed(pcb, tmp_path)[0]


def test_an_island_no_copper_of_its_net_reaches_goes_when_the_pour_says_so(tmp_path: Path) -> None:
    both = _halves('IslandConnection="N"', tmp_path)
    assert len(islands(both)) == 2 and both.island_at((15.0, 10.0)) is not None
    left = _halves('IslandConnection="Y"', tmp_path)
    assert len(islands(left)) == 1 and left.island_at((15.0, 10.0)) is None
    assert left.island_at((5.0, 12.0)) is not None


def test_an_island_under_the_minimum_area_goes(tmp_path: Path) -> None:
    """MinimumArea is of the copper: the right half holds 9 x 19 mm of it, 171 mm2."""
    assert _halves('IslandRegion="Y" MinimumArea="170"', tmp_path).island_at((15.0, 10.0))
    assert _halves('IslandRegion="Y" MinimumArea="172"', tmp_path).island_at((15.0, 10.0)) is None


def test_no_copper_is_poured_into_a_keepout(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.via("GND", (15.0, 15.0))
    pcb.shapes.append('<Shape Id="1" Type="FillRect" Layer="Top Keepout"><Points>'
                      '<Point X="2" Y="2"/><Point X="6" Y="6"/></Points></Shape>')
    pcb.pour(0)
    pcb.pour(1)
    top, bottom = computed(pcb, tmp_path)
    keepout = rectangle((2.0, 2.0, 6.0, 6.0))
    assert min(distance(pen, keepout) for pen in pens(top)) >= 0.0
    assert top.island_at((4.0, 4.0)) is None and bottom.island_at((4.0, 4.0)) is not None


def _said(results: list, gate_id: str) -> object:
    return next(g for g in results if g.id == gate_id).numbers["pour_fill"]


def test_a_fill_saved_packed_is_read_like_the_plain_one(tmp_path: Path) -> None:
    """DipTrace 5 saves <CopperPourFillsZ> by default: base64 of a raw deflate stream."""
    import base64, re, zlib
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10.0, 10.0), {1: "GND", 2: "GND"})
    pcb.pour(0, fill=([(1.0, 1.0, 19.0, 19.0, 0)], [(10.0, 9.0, 10.0, 8.0, 0.3, 0)]), outlines=[([(1.0, 1.0), (19.0, 1.0), (19.0, 19.0)], 0)])
    plain = read_board(pcb.write(tmp_path)).pours[0].fill
    xml = pcb.xml().decode()
    body = re.search(r'<Fill Id="0"><L>(.*?)</L><P r="0">(.*?)</P><S>(.*?)</S></Fill>', xml)
    hatch, ring, spokes = (body.group(k).split() for k in (1, 2, 3))
    packed = (f"F 0\nL {len(hatch) // 5} {' '.join(hatch)}\nP 0 {len(ring) // 2} {' '.join(ring)}\n"
              f"S {len(spokes) // 6} {' '.join(spokes)}\n")
    squeeze = zlib.compressobj(wbits=-15)
    text = base64.b64encode(squeeze.compress(packed.encode()) + squeeze.flush()).decode()
    xml, n = re.subn(r"<CopperPourFills>.*?</CopperPourFills>", f"<CopperPourFillsZ>{text}</CopperPourFillsZ>", xml)
    assert n == 1
    path = tmp_path / "packed.dipxml"
    path.write_text(xml)
    assert plain is not None and plain.spokes and plain.outlines and read_board(path).pours[0].fill == plain
    assert _said(run_gates(path), "PCB-POUR") == "saved"
    path.write_text(xml.replace(text, "not base64 !"))
    assert read_board(path).pours[0].fill is None


def test_the_gates_say_which_copper_they_judged(tmp_path: Path, capsys) -> None:
    pcb = Pcb()  # nothing of another net in the saved fill: it is fresh and read as saved
    pcb.comp("R1", "Chip", (10.0, 10.0), {1: "GND", 2: "GND"})
    pcb.pour(0, fill=([(1.0, 1.0, 19.0, 19.0, 0)], []))
    path = pcb.write(tmp_path)
    assert _said(run_gates(path), "PCB-POUR") == "saved"
    assert _said(run_gates(path, refill=True), "PCB-UNROUTED") == "computed: asked for"
    pcb.trace("SIG", [(2.0, 2.0), (2.0, 8.0, 0, 0.25)])  # laid after the fill was saved
    results = run_gates(pcb.write(tmp_path))
    assert _said(results, "PCB-STUB") == "computed: the saved fill is stale"
    stale = next(g for g in results if g.id == "PCB-POUR")  # the file still holds that fill
    assert stale.status == "FAIL" and stale.numbers["copper_in_stale_fill"] == 1
    main([str(path), "--refill", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert {g["numbers"].get("pour_fill") for g in report["gates"]} >= {"computed: asked for"}


def test_kicad_refills_its_zones_when_asked(monkeypatch, tmp_path: Path) -> None:
    from subprocess import CompletedProcess

    from makepcb import kicad

    seen: list[list[str]] = []

    def run(args, **kwargs):
        seen.append(args)
        Path(args[args.index("-o") + 1]).write_text(json.dumps(
            {"violations": [], "unconnected_items": [], "schematic_parity": []}))
        return CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(kicad.subprocess, "run", run)
    kicad.native(tmp_path / "board.kicad_pcb")
    kicad.native(tmp_path / "board.kicad_pcb", refill=True)
    assert ["--refill-zones" in args for args in seen] == [False, True]
