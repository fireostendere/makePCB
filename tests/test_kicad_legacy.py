"""Sheets of KiCad 5 written anew for today's KiCad."""

from collections import Counter

import pytest

from makepcb import kicad_legacy
from makepcb.kicad_legacy import _key, _placed, overbars, upgraded
from makepcb.native_readback import parse

TOP = """EESchema Schematic File Version 4
EELAYER 30 0
EELAYER END
$Descr A4 11693 8268
encoding utf-8
Sheet 1 2
Title "Two parts"
$EndDescr
$Comp
L power:+3V3 #PWR01
U 1 1 5A000001
P 1000 1000
F 0 "#PWR01" H 1000 850 50  0001 C CNN
F 1 "+3.3V" H 1015 1173 50  0000 C CNN
F 2 "" H 1000 1000 50  0001 C CNN
F 3 "" H 1000 1000 50  0001 C CNN
\t1    1000 1000
\t1    0    0    -1  
$EndComp
$Sheet
S 3000 1000 500  400
U 5B000001
F0 "Half" 50
F1 "half.sch" 50
F2 "~RESET" I L 3000 1100 50 
$EndSheet
Wire Wire Line
\t1000 1000 2000 1000
Connection ~ 1500 1000
NoConn ~ 1700 1200
Text GLabel 2000 1000 2    50   Output ~ 0
OUT
Text Notes 100 200 0    50   ~ 0
two\\nlines
$EndSCHEMATC
"""
HALF = """EESchema Schematic File Version 4
EELAYER 30 0
EELAYER END
$Descr A4 11693 8268
$EndDescr
$Comp
L Device:R R?
U 1 1 5C000001
P 2000 2000
AR Path="/5C000001" Ref="R?"  Part="1" 
AR Path="/5B000001/5C000001" Ref="R7"  Part="1" 
F 0 "R7" H 2070 2046 50  0000 L CNN
F 1 "10k" H 2070 1955 50  0000 L CNN
F 2 "" V 1930 2000 50  0001 C CNN
F 3 "~" H 2000 2000 50  0001 C CNN
\t1    2000 2000
\t0    1    1    0   
$EndComp
$EndSCHEMATC
"""


def rows(tree, name):
    return [row for row in tree if isinstance(row, list) and row[0] == name]


def test_bars_over_letters():
    assert [overbars(t) for t in ("~RESET", "~CS~/D0", "A~B C", "~", "a~~b", "~{X}")] == \
        ["~{RESET}", "~{CS}/D0", "A~{B} C", "~", "a~b", "~{X}"]


def test_places_of_symbols():
    """The matrices KiCad 5 writes for the four turns and two mirrors."""
    assert [_placed(m) for m in ((1, 0, 0, -1), (0, -1, -1, 0), (-1, 0, 0, 1), (0, 1, 1, 0), (1, 0, 0, 1), (-1, 0, 0, -1))] == \
        ["0)", "90)", "180)", "270)", "0) (mirror x)", "180) (mirror x)"]  # the last one is a mirror in y
    with pytest.raises(ValueError, match="matrix"):
        _placed((2, 0, 0, 1))


def test_old_sheets_say_the_same_in_the_new_form(tmp_path, monkeypatch):
    symbol = '(symbol "old:{0}" (symbol "{0}_1_1" (pin {1} line (at 0 0 90) (length 0) (name "{2}") (number "1"))))'
    monkeypatch.setattr(kicad_legacy, "_symbols", lambda *_: {
        "power_+3v3": symbol.format("power_+3v3", "power_in", "+3V3"), "device_r": symbol.format("device_r", "passive", "")})
    (tmp_path / "top.sch").write_text(TOP)
    (tmp_path / "half.sch").write_text(HALF)
    new = tmp_path / "new"
    new.mkdir()
    lost: Counter[str] = Counter()
    top = parse(upgraded(tmp_path / "top.sch", "kicad-cli", new, lost).read_text())
    half = parse((new / "half.kicad_sch").read_text())
    assert not lost and _key("power:+3V3") == _key("power{colon}+3V3") == "power_+3v3"
    assert rows(top, "wire")[0][1] == ["pts", ["xy", 25.4, 25.4], ["xy", 50.8, 25.4]]
    assert rows(top, "junction")[0][1] == ["at", 38.1, 25.4] and rows(top, "no_connect")[0][1] == ["at", 43.18, 30.48]
    assert rows(top, "global_label")[0][1:4] == ["OUT", ["shape", "output"], ["at", 50.8, 25.4, 0.0]]
    assert rows(top, "text")[0][1] == "two\nlines"
    supply, = rows(top, "symbol")  # KiCad 5 named the net after the pin, whatever the symbol shows
    assert ["property", "Value", "+3V3"] == next(p for p in rows(supply, "property") if p[1] == "Value")[:3]
    box, = rows(top, "sheet")
    assert rows(box, "pin")[0][1:4] == ["~{RESET}", "input", ["at", 76.2, 27.94, 180.0]]
    r, = rows(half, "symbol")
    assert rows(r, "at")[0] == ["at", 50.8, 50.8, 270.0]
    path, = rows(rows(rows(r, "instances")[0], "project")[0], "path")  # only the sheet's one use counts
    assert path[1] == f"/{rows(top, 'uuid')[0][1]}/{rows(box, 'uuid')[0][1]}" and path[2:] == [["reference", "R7"], ["unit", 1.0]]
    # the name stood 70 mil to the right of the upright part and 46 above it: turned with the part
    name = next(p for p in rows(r, "property") if p[1] == "Reference")
    assert name[3][1:3] == pytest.approx([(2000 + 46) * .0254, (2000 + 70) * .0254])


def test_symbols_are_needed(tmp_path):
    (tmp_path / "top.sch").write_text(TOP)
    with pytest.raises(ValueError, match="top-cache.lib, which is not beside it"):
        upgraded(tmp_path / "top.sch", "kicad-cli", tmp_path, Counter())
