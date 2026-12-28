"""Names on the silk: beside their own part, clear of everything, all at once (refdes.py)."""
import dataclasses
import json
import xml.etree.ElementTree as ET

from makepcb import refdes
from makepcb.board_gates import Layout, silk
from makepcb.board_gates import refdes as gate
from easyeda_conv.board_reader import read_board
from makepcb.cleanup import board_ink
from easyeda_conv.geom import distance, rectangle
from makepcb.synthetic import Pcb


def rows(tmp_path, pitch=3.0, n=5, pattern="Chip"):
    """A column of chips so near each other that a name fits between two of them only."""
    pcb = Pcb()
    for k in range(n):
        pcb.comp(f"R{k + 1}", pattern, (10, 4 + pitch * k), {1: "A", 2: "B"}, silk=None)
    path = pcb.write(tmp_path)
    tree = ET.parse(path)
    settings = tree.getroot().find("Board/Settings")
    if settings is None:
        settings = ET.SubElement(tree.getroot().find("Board"), "Settings")
    marks = settings.find("Markings")
    if marks is None:
        marks = ET.SubElement(settings, "Markings")
    if marks.find("FontSizeFloat") is None:
        ET.SubElement(marks, "FontSizeFloat").text = "3.3"
    for comp in tree.getroot().iterfind("Board/Components/Component"):
        if comp.find("RefDesMarking") is None:
            ET.SubElement(ET.SubElement(comp, "RefDesMarking"), "Silk", Show="Hide", Align="Position", Horz="Center", Vert="Center", X="0", Y="0", Angle="0")
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path


def test_every_name_gets_a_place_of_its_own(tmp_path, capsys):
    source, out = rows(tmp_path), tmp_path / "named.dipxml"
    assert refdes.main([str(source), str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["placed"] == 5
    board = read_board(out)
    assert not gate(board).findings and not silk(Layout(board)).findings
    texts = {t.owner: t.shape for t in board.texts if t.layer == "Top Silk"}
    pads = {r: [p.shape for p in board.pads if p.owner == r] for r in texts}
    for ref, text in texts.items():
        near = {r: min(distance(text, s) for s in shapes) for r, shapes in pads.items()}
        assert min(near, key=near.get) == ref


def test_a_name_stands_off_its_own_body(tmp_path):
    """The owner, 2026-12-23: on run-m42k names lay under the parts they name; the gate saw pads only."""
    out = tmp_path / "named.dipxml"
    assert refdes.main([str(rows(tmp_path, n=1, pattern="Socket")), str(out)]) == 0      # room enough inside its body, off its pins
    board = read_board(out)
    assert not gate(board).findings
    name = next(t for t in board.texts if t.owner == "R1" and t.layer == "Top Silk")
    inside = dataclasses.replace(name, shape=rectangle((9.0, 6.5, 11.0, 7.5)))           # the body: x 7..13, y 2.5..10, and half its line
    grazing = dataclasses.replace(name, shape=rectangle((9.0, 10.0, 11.0, 11.0)))       # only the empty margin of the text's box
    faults = [[f.message for f in gate(dataclasses.replace(board, texts=[t])).findings] for t in (inside, grazing)]
    assert faults == [["RefDes is under its own body"], []]


def test_the_places_of_crowded_names_are_kept_free_of_vias(tmp_path):
    source, out = rows(tmp_path), tmp_path / "named.dipxml"
    assert refdes.main([str(source), str(out)]) == 0
    board = read_board(out)                 # its names show, so the size of its letters is known
    assert len(board_ink(refdes.reserve(board, few=10**6))) == len(board_ink(board)) + 5
    assert len(board_ink(refdes.reserve(board, few=0))) == len(board_ink(board))


def test_a_name_without_a_place_is_listed(tmp_path):
    board = read_board(rows(tmp_path, n=1))
    wall = dataclasses.replace(board, holes=[*board.holes, ((10.0, 4.0), 24.0, "")])
    assert refdes.place(wall, 3.3) == ({}, ["R1"])
