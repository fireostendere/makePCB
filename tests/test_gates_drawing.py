"""Electrical equivalence is not evidence that the original drawing survived."""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from makepcb import handoff, main, run_gates
from makepcb.synthetic import base_board, complete_schematic, native_schematic_run


def checked(tmp_path, data, reference=None):
    approved = complete_schematic().write(tmp_path, "approved.dchxml")
    if reference is not None:
        approved.write_bytes(reference)
    after = tmp_path / "candidate.dchxml"
    after.write_bytes(data)
    return {g.id: g for g in run_gates(after, schematic=approved, preserve_drawing=approved)}


def test_real_export_delta_is_not_an_acceptance():
    file = Path(__file__).parent / "fixtures/attiny85-arduino-clone.dchxml"
    report = {g.id: g for g in run_gates(file, preserve_drawing=file)}
    guard = report["SCH-DRAWING"]
    assert guard.status == "PASS" and guard.blocks
    assert guard.numbers["original"] == guard.numbers["candidate"]
    assert guard.numbers["original"]["sheets"] == 5
    assert guard.numbers["original"]["free_ends"] == 3
    assert report["SCH-WIRE-FORM"].status == "FAIL"


def test_frames_labels_overview_and_renumbering_are_not_a_redraw(tmp_path, capsys):
    before = complete_schematic().write(tmp_path, "original.xml")
    root = ET.fromstring(before.read_bytes())
    sch = root.find("Schematic")
    sheets = sch.find("SheetSettings/Sheets")
    sheets[0].find("Id").text = "1"
    sheets.insert(0, ET.fromstring("<Sheet><Id>0</Id><Name>Overview</Name></Sheet>"))
    for element in sch.iter():
        if "Sheet" in element.attrib:
            element.set("Sheet", "1")
    sch.find("Shapes").extend(ET.fromstring("""
        <Shapes><Shape Type="Rectangle" Sheet="1"><Points>
          <Point X="-50" Y="-45"/><Point X="50" Y="45"/></Points></Shape>
        <Shape Type="Text" Sheet="0"><Points><Point X="0" Y="0"/></Points>
          <TextLines><TextLine>Overview</TextLine></TextLines></Shape></Shapes>"""))
    # Swap two local Ids while preserving every endpoint, including both reverse lists.
    parts = sch.find("Components")
    parts[0], parts[1] = parts[1], parts[0]
    for p in parts:
        p.set("Id", str(list(parts).index(p)))
    for el, attr in [("Nets/Net/Pins/Item", "Part"), ("Nets/Net/Wires/Wire", "Object1"),
                     ("Nets/Net/Wires/Wire", "Object2")]:
        for node in sch.findall(el):
            if attr.startswith("Object") and node.get("Connected" + attr[-1]) != "Pin":
                continue
            if node.get(attr) in ("0", "1"):
                node.set(attr, str(1 - int(node.get(attr))))
    file = tmp_path / "framed.xml"
    file.write_bytes(ET.tostring(root))
    args = [str(file), "--preserve-drawing", str(before), "--schematic", str(before),
            "--offline", "--json"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert not any(g["status"] == "FAIL" for g in report["gates"])
    assert report["gates"][0]["id"] == "SCH-DRAWING"
    assert report["gates"][0]["numbers"]["candidate"]["sheets"] == 2


def test_two_labels_instead_of_a_conductor_is_not_graphical_preservation(tmp_path):
    s = complete_schematic()
    s.nets["MID"]["wires"].clear()
    a = s.part("NP1", "Arrow", (10, 20), ["MID"], value="MID")
    b = s.part("NP2", "Arrow", (22, 20), ["MID"], value="MID")
    s.wire("MID", [(5.08, 0), (7.46, 0), (7.46, 20)], ("Pin", 0, 1), ("Pin", a, 0))
    s.wire("MID", [(14.92, 0), (14.92, 20), (19.46, 20)], ("Pin", 1, 0), ("Pin", b, 0))
    result = checked(tmp_path, s.xml())
    assert result["SCH-IDENTITY"].status == result["SCH-WIRE-FORM"].status == "PASS"
    guard = result["SCH-DRAWING"]
    assert guard.status == "FAIL"
    assert guard.numbers["candidate"]["segments"] > guard.numbers["original"]["segments"]
    assert any(f.objects == ("MID",) and "segments" in f.message for f in guard.findings)


def test_losing_a_symbol_stroke_even_inside_the_same_box_fails(tmp_path):
    original = complete_schematic().xml()
    arc = b'<Shape Type="Arc"><Points><Point X="-1" Y="0"/><Point X="0" Y="0.8"/><Point X="1" Y="0"/></Points></Shape>'
    with_arc = original.replace(b"</Shapes>", arc + b"</Shapes>", 1)
    result = checked(tmp_path, original, with_arc)
    assert result["SCH-IDENTITY"].status == "PASS"
    assert result["SCH-DRAWING"].status == "FAIL"
    assert {f.objects[0] for f in result["SCH-DRAWING"].findings} == {"R1", "R2", "C1"}


@pytest.mark.parametrize(("old","new","category"), [
    (b'Connected2="Wire"', b'Connected2="Free"', "junctions"),
    (b'<Wire Id="0"', b'<Wire Id="0" HiddenPower="Y"', "wires"),
    (b'<Pin X="-2.54"', b'<Pin X="-2.53"', "symbols"),
    (b'<Settings>', b'<Settings><PinNumbers Visible="N"/>', "settings"),
    (b'<Part Id="0" ComponentStyle', b'<Part Id="0" HorzFlip="Y" ComponentStyle', "symbols"),
])
def test_geometry_flags_or_joint_identity_change_blocks(tmp_path, old, new, category):
    before = complete_schematic().xml()
    result = checked(tmp_path, before.replace(old,new,1))
    assert result["SCH-IDENTITY"].status == "PASS"
    assert any(category in f.message for f in result["SCH-DRAWING"].findings)


@pytest.mark.parametrize(("old","new"), [
    (b'PartType="Normal"', b'PartType="Hierarchy Block"'),
    (b'PartType="Normal"', b'PartType="Hierarchy Connector"'),
    (b'Type="Rectangle"', b'Type="Picture"'),
    (b'<Nets>', b'<Buses><Bus/></Buses><Nets>'),
    (b'<Shapes>', b'<Shapes><Shape Type="Arc"/>'),
    (b'<Net Id="0"', b'<Net Enabled="N" Id="0"'),
    (b'<RefDes>R2', b'<RefDes>R1'),
])
def test_unsupported_or_ambiguous_noop_is_not_success(tmp_path, old, new):
    data = complete_schematic().xml().replace(old, new, 1)
    guard = checked(tmp_path, data, data)["SCH-DRAWING"]
    assert guard.status == "FAIL" and "cannot attest" in guard.findings[0].message


def test_repeated_generic_ports_are_resolved_by_position(tmp_path):
    s = complete_schematic()
    s.part("NETPORT", "Arrow", (50,20), ["MID"])
    s.part("NETPORT", "Arrow", (50,40), ["MID"])
    before = s.xml()
    assert checked(tmp_path, before, before)["SCH-DRAWING"].status == "PASS"
    assert checked(tmp_path, before.replace(b'Y="40"',b'Y="20"'), before)["SCH-DRAWING"].status == "FAIL"


def test_native_saved_copy_is_not_trusted_for_graphics(tmp_path):
    source = complete_schematic().write(tmp_path)
    native = native_schematic_run(tmp_path / "run", source)
    saved = native / "open-save.dchxml"
    saved.write_bytes(saved.read_bytes().replace(b'Type="Rectangle"',b'Type="FillRect"'))
    result = {g.id:g for g in run_gates(source, preserve_drawing=source, native=native)}
    assert result["SCH-NATIVE"].status == "PASS"
    assert result["SCH-DRAWING"].status == "FAIL"
    assert "open-save.dchxml" in result["SCH-DRAWING"].findings[0].message


def test_non_bus_joint_accepts_serializer_sentinel_not_an_unrelated_id(tmp_path):
    data = complete_schematic().xml()
    for bus, wanted in ((b"-1","PASS"), (b"0","PASS"), (b"49","FAIL")):
        result = checked(tmp_path, data.replace(b'Bus2="0"', b'Bus2="'+bus+b'"', 1))
        assert result["SCH-WIRE-FORM"].status == wanted


def test_binary_signature_and_non_schematic_are_input_errors(tmp_path, capsys):
    file = tmp_path / "design.bin"
    file.write_bytes(b"\x07DTSCHEM\xff")
    assert main([str(file)]) == 2
    assert "native DipTrace schematic; export as DipTrace XML" in capsys.readouterr().err
    assert main([str(base_board().write(tmp_path)), "--preserve-drawing", str(file)]) == 2
    # The extension alone is not the format.
    file = complete_schematic().write(tmp_path, "export.dch")
    assert main([str(file), "--preserve-drawing", str(file), "--offline"]) == 0


def test_locked_baseline_is_checked_by_handoff(tmp_path):
    original = complete_schematic().write(tmp_path, "original.xml")
    candidate = complete_schematic().write(tmp_path, "new.xml")
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    handoff_file = tmp_path / "PCB_BUILD.md"
    def record():
        current = hashlib.sha256(candidate.read_bytes()).hexdigest()
        handoff_file.write_text(
            "Gate stage: schematic\nInput schematic: new.xml\nOriginal drawing: original.xml\n"
            f"Original drawing SHA-256: `{digest}`\nInput schematic SHA-256: `{current}`\n"
            "| 1. Review | PENDING |\n")
    record()
    assert handoff.gate_report(tmp_path, offline=True)["status"] == "CONSISTENT"
    candidate.write_bytes(candidate.read_bytes().replace(b'Type="Rectangle"',b'Type="FillRect"'))
    record()
    result = handoff.gate_report(tmp_path, offline=True)
    assert result["status"] == "BLOCKED" and "SCH-DRAWING" in str(result["blocked"])
    original.write_bytes(candidate.read_bytes())
    assert "original drawing SHA stale" in str(handoff.gate_report(tmp_path, offline=True)["blocked"])
