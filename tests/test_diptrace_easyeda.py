"""The DipTrace -> EasyEDA Pro converter on a public board, and what must stop it."""

import json
import re
import zipfile
from pathlib import Path

import pytest

from makepcb import diptrace_easyeda, easyeda_pro
from makepcb.diptrace_easyeda import _runs, _sweep, convert, main
from makepcb.easyeda_editor import _errors, _netlist

FIXTURES = Path(__file__).parent / "fixtures"
BOARD, SHEETS = FIXTURES / "attiny85-arduino-clone-pcb.dipxml", FIXTURES / "attiny85-arduino-clone.dchxml"
KEY = (r'(<PadStyle Name="PadT1" Type="Surface">\s*)<MainStack [^>]*/>',
       r'\1<MainStack Shape="Polygon" Width="0.4" Height="0.6"><Points><Point X="0.2" Y="0.3" /><Point X="-0.2" Y="0.3" />'
       r'<Point X="-0.2" Y="-0.3" /><Point X="0.1" Y="-0.3" /></Points></MainStack>')


def edited(tmp_path: Path, source: Path, *changes: tuple[str, str]) -> Path:
    text = source.read_text(encoding="utf-8")
    for pattern, new in changes:
        text, count = re.subn(pattern, new, text, count=1)
        assert count, pattern
    path = tmp_path / source.name
    path.write_text(text, encoding="utf-8")
    return path


def records(project: Path) -> list[tuple[str, str, dict]]:
    """(document's kind, record's type, fields) of every record in the archive."""
    found, kind = [], ""
    with zipfile.ZipFile(project) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".epru"))
        for line in archive.read(name).decode().splitlines():
            head, _, body = line.partition("||")
            fields = json.loads(body.rstrip("|"))
            if json.loads(head)["type"] == "DOCHEAD":
                kind = fields["docType"]
            found.append((kind, json.loads(head)["type"], fields))
    return found


def test_the_project_holds_the_sources_and_says_where_they_disagree(tmp_path):
    out = tmp_path / "attiny.epro2"
    report = convert(BOARD, SHEETS, out)
    assert report["compared"]["pads"] > 60 and report["compared"]["tracks"] > 100
    board = easyeda_pro.read_board(out)
    assert {o for o, *_ in ((p.owner,) for p in board.pads if p.part)} >= {"J1", "R3"}
    # this board is older than its sheets: both go over as they are
    assert "R3.2: TPS_PG on the sheet, +3V3 on the board" in report["source_sheets_and_board_differ"]
    # DipTrace wrote the socket's slots in inches: 0.021654 is 0.55 mm
    assert {round(p.hole, 2) for p in board.pads if p.owner == "J1" and p.hole} == {0.5, 0.55}


def test_silk_is_drawn_with_records_the_gerber_prints_and_expansions_come_in_fours(tmp_path):
    convert(BOARD, SHEETS, tmp_path / "a.epro2")
    rows = records(tmp_path / "a.epro2")
    assert not [f for _, kind, f in rows if kind == "LINE" and f.get("layerId") in (3, 4, 9, 10, 13)]
    names = "topSolderExpansion", "bottomSolderExpansion", "topPasteExpansion", "bottomPasteExpansion"
    kinds = [[f[n] is None for n in names] for doc, kind, f in rows if doc == "FOOTPRINT" and kind == "PAD"]
    assert kinds and all(len(set(k)) == 1 for k in kinds)


def test_a_polygon_land_is_written_and_read_in_its_footprints_frame(tmp_path):
    convert(edited(tmp_path, BOARD, KEY), SHEETS, tmp_path / "a.epro2")  # its pads are compared with the source's inside
    lands = [f for doc, kind, f in records(tmp_path / "a.epro2") if doc == "FOOTPRINT" and kind == "PAD"
             and f["defaultPad"]["padType"] == "POLYGON" and len(f["defaultPad"]["path"]) == 11]  # the four-cornered one
    assert lands
    for land in lands:
        x, y = land["defaultPad"]["path"][:2]
        assert abs(x - land["centerX"]) < 16 and abs(y - land["centerY"]) < 16
    assert any(abs(land["centerX"]) + abs(land["centerY"]) > 16 for land in lands)


@pytest.mark.parametrize("change, message", [
    ((r'Units="mm"', 'Units="inch"'), "inch"),
    ((r'<ViaStyle Id="0"', '<ViaStyle Id="0" Lay1="0" Lay2="7"'), "blind or buried"),
    ((r'(<Trace [^>]*>\s*<Points>\s*<Point )', r'\1Jumper="Y" '), "jumper"),
    ((r'(<BoardOutline)', r'<BoardOutline></BoardOutline>\1'), "one closed outline"),
    ((r'(<PadStyle Name="PadT1" Type="Surface">\s*<MainStack )', r'\1XOff="0.2" '), "off its hole"),
    ((r'(<PadStyle Name="PadT1" Type="Surface">\s*<MainStack )Shape="Rectangle"', r'\1Shape="Star"'), "is a Star"),
    ((r'<Name>USB_D\+</Name>', '<Name>usb_d-</Name>'), "only by capitals"),
])
def test_what_cannot_be_carried_over_stops_it(tmp_path, capsys, change, message):
    out = tmp_path / "a.epro2"
    assert main([str(edited(tmp_path, BOARD, change)), str(SHEETS), "--out", str(out)]) == 2
    assert message in capsys.readouterr().err
    assert not out.exists() and not list(tmp_path.glob(".*"))


def test_a_project_that_reads_back_wrong_is_not_kept(tmp_path, monkeypatch):
    out = tmp_path / "a.epro2"
    out.write_bytes(b"what was there")
    trace = diptrace_easyeda._Writer.trace
    seen = []
    monkeypatch.setattr(diptrace_easyeda._Writer, "trace",
                        lambda self, doc, element, net: seen.append(net) or len(seen) > 1 and trace(self, doc, element, net))
    with pytest.raises(ValueError, match="tracks: .* missing"):
        convert(BOARD, SHEETS, out)
    assert out.read_bytes() == b"what was there"


def test_an_eprj2_needs_the_editor(tmp_path):
    with pytest.raises(ValueError, match="--editor"):
        convert(BOARD, SHEETS, tmp_path / "a.eprj2")


def test_arcs_turn_through_their_middle_point():
    assert _sweep((1, 0), (0, 1), (-1, 0)) == pytest.approx(180)
    assert _sweep((1, 0), (0, -1), (-1, 0)) == pytest.approx(-180)
    assert _sweep((1, 0), (-1, 0), (0, -1)) == pytest.approx(270)
    assert _sweep((0, 0), (1, 0), (2, 0)) == 0
    assert _runs([], "") == []


def test_the_editors_answers_are_read():
    tree = [{"name": "Connection Error", "list": [{"name": "GND", "list": [{"errorType": "x"}, {"errorType": "x"}]}]}]
    assert _errors(tree) == {"Connection Error: GND: x": 2}
    assert _netlist({"components": {"1": {"props": {"Designator": "R1"}, "pinInfoMap": {
        "1": {"number": "1", "net": "GND"}, "2": {"number": "2", "net": ""}}}}}) == {"R1.1": "GND"}
