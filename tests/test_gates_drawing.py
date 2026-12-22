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


def linked_drawing(second_entry_at=None):
    """An explicit child, a branched bus and an in-segment tap. Not an ERC fixture."""
    s = complete_schematic()
    if second_entry_at is not None:
        r9 = s.part("R9", "TwoPin", (20, 3), ["MID", None])
        s.wire("MID", [(14.92, 3.0), (14.92, second_entry_at)], ("Pin", r9, 0), ("Bus", 0, 1))
    block = s.part("B1", "Block", (12.54, 4), ["MID"], value="Child")
    child = s.part("HC1", "HConn", (0, 0), ["LOCAL"], sheet=1, value="X")
    s.wire("MID", [(10, 4), (10, 8)], ("Pin", block, 0), ("Bus", 0, 1))
    root = ET.fromstring(s.xml())
    sch = root.find("Schematic")
    sch.find("SheetSettings/Sheets").append(ET.fromstring("""
        <Sheet><Id>1</Id><Name>Child</Name><Type>Hierarchy Block</Type><BlockId>59</BlockId>
        <SheetWidth>297</SheetWidth><SheetHeight>210</SheetHeight></Sheet>"""))
    sch.find("Components")[block].set("BlockId", "59")
    pin = root.find("Library/Components/Component[@ComponentStyle='Block']/Part/Pins/Pin")
    pin.set("PadId", str(child))
    pin.find("PadNumber").text = "HC1"
    for wire in sch.findall("Nets/Net/Wires/Wire[@Connected2='Bus']"):
        wire.set("Bus2", "7")
    sch.append(ET.fromstring("""
        <Buses><Bus Id="7"><Name>DATA</Name><Nets>
          <Net NetId="1" ConnectionNumber="1"/><Net NetId="2" ConnectionNumber="2"/>
        </Nets><Wires>
          <Wire Id="0" Sheet="0" Connected1="Free" Connected2="Free">
           <Points><Point X="3" Y="8"/><Point X="21" Y="8"/></Points></Wire>
          <Wire Id="1" Sheet="0" Connected1="Free" Connected2="Bus Wire"
            Bus2="7" Object2="0" SubObject2="1">
           <Points><Point X="14" Y="14"/><Point X="14" Y="8"/></Points></Wire>
        </Wires></Bus></Buses>"""))
    sch.find("Shapes").append(ET.fromstring("""
        <Shape Type="Text" Sheet="0" BusId="7">
          <Points><Point X="16" Y="8"/></Points><TextLines><TextLine>DATA</TextLine></TextLines>
        </Shape>"""))
    return root


def test_linked_sheet_and_bus_tap_survive_documentary_additions(tmp_path, capsys):
    drawing = linked_drawing()
    original = tmp_path / "reference.xml"
    original.write_bytes(ET.tostring(drawing))
    drawing.find("Schematic/Shapes").append(ET.fromstring("""
        <Shape Type="Rectangle" Sheet="1"><Points>
          <Point X="-50" Y="-45"/><Point X="50" Y="45"/></Points></Shape>"""))
    candidate = tmp_path / "annotated.xml"
    candidate.write_bytes(ET.tostring(drawing))
    # No electrical flattening or waiver: the other gates are still independent.
    assert main([str(candidate), "--preserve-drawing", str(original),
                 "--schematic", str(original), "--offline", "--json"]) == 1
    gates = {r["id"]: r for r in json.loads(capsys.readouterr().out)["gates"]}
    assert gates["SCH-IDENTITY"]["status"] == gates["SCH-WIRE-FORM"]["status"] == "FAIL"
    assert gates["SCH-DRAWING"]["status"] == "PASS"
    metrics = gates["SCH-DRAWING"]["numbers"]["candidate"]
    assert metrics["blocks"] == metrics["hierarchy_links"] == metrics["bound_labels"] == 1
    assert metrics["bus_members"] == metrics["bus_wires"] == 2
    assert metrics["buses"] == metrics["bus_junctions"] == metrics["bus_taps"] == 1


@pytest.mark.parametrize(("old", "new", "category"), [
    (b'Connected2="Bus"', b'Connected2="Free"', "bus_taps"),
    (b'Connected2="Bus Wire"', b'Connected2="Free"', "bus_junctions"),
    (b'X="21" Y="8"', b'X="22" Y="8"', "bus_wires"),
    (b'ConnectionNumber="1"', b'ConnectionNumber="3"', "bus_members"),
    (b'<TextLine>DATA', b'<TextLine>Other', "bound_labels"),
    (b'<Name>X</Name><RefDesMarking', b'<Name>Z</Name><RefDesMarking', "hierarchy_links"),
])
def test_hierarchy_and_bus_deltas_are_not_decorations(tmp_path, old, new, category):
    source = ET.tostring(linked_drawing())
    assert source.count(old) == 1
    guard = checked(tmp_path, source.replace(old, new), source)["SCH-DRAWING"]
    assert guard.status == "FAIL" and any(category in f.message for f in guard.findings)


@pytest.mark.parametrize(("old", "new"), [
    (b'BlockId="59"', b'BlockId="1"'),  # page index is not the content link
    (b'PadId="6"', b'PadId="5"'),
    (b'Bus2="7"', b'Bus2="8"'),
    (b'Y="8"', b'Y="8.01"'),  # first tap no longer lies on the segment
    (b'ConnectionNumber="1"', b'ConnectionNumber="2"'),
    (b'NetId="1" ConnectionNumber=', b'NetId="29" ConnectionNumber='),
    (b'<Buses>', b'<BusConnectors><BusConnector/></BusConnectors><Buses>'),
    (b'ComponentStyle="Block" ComponentPart="0" Sheet="0"',
     b'ComponentStyle="Block" ComponentPart="0" Sheet="1"'),
])
def test_broken_links_reject_even_the_same_file(tmp_path, old, new):
    source = ET.tostring(linked_drawing())
    assert old in source
    broken = source.replace(old, new, 1)
    guard = checked(tmp_path, broken, broken)["SCH-DRAWING"]
    assert guard.status == "FAIL" and "cannot attest" in guard.findings[0].message


def test_unlisted_taps_are_preserved_but_not_electrically_accepted(tmp_path):
    source = ET.tostring(linked_drawing())
    unlisted = source.replace(b'<Net NetId="1" ConnectionNumber="1" />', b'')
    assert unlisted != source
    report = checked(tmp_path, unlisted, unlisted)
    guard, form = report["SCH-DRAWING"], report["SCH-WIRE-FORM"]
    assert guard.status == "PASS" and guard.numbers["original"]["unlisted_bus_taps"] == 1
    assert form.status == "FAIL"
    assert form.numbers["unlisted_bus_taps"] == form.numbers["unlisted_bus_nets"] == 1
    assert any("is the only entry of net 1 on bus 7" in f.message for f in form.findings)
    # Even an ostensibly beneficial change to the source discrepancy needs review.
    assert checked(tmp_path, source, unlisted)["SCH-DRAWING"].status == "FAIL"
    assert checked(tmp_path, unlisted, source)["SCH-DRAWING"].status == "FAIL"


def test_two_entries_of_a_net_on_the_bus_line_are_a_connection(tmp_path):
    def said(root):
        source = ET.tostring(root)
        return [f.message for f in checked(tmp_path, source, source)["SCH-WIRE-FORM"].findings]
    assert any("only entry of net 1 on bus 7" in m for m in said(linked_drawing()))
    joined = said(linked_drawing(second_entry_at=8.0))
    assert not [m for m in joined if "bus" in m or "reaches" in m], joined
    assert any("not on the line of bus 7" in m for m in said(linked_drawing(second_entry_at=7.0)))


@pytest.mark.parametrize("field", ["Nets", "Wires"])
def test_empty_bus_fails_both_checks(tmp_path, field):
    root = linked_drawing()
    root.find("Schematic/Buses/Bus/" + field).clear()
    raw = ET.tostring(root)
    report = checked(tmp_path, raw, raw)
    assert report["SCH-DRAWING"].status == report["SCH-WIRE-FORM"].status == "FAIL"
    assert any("empty bus" in f.message for f in report["SCH-WIRE-FORM"].findings)


def test_attached_zero_length_records_keep_both_points_but_do_not_count_as_segments(tmp_path):
    root = linked_drawing()
    sch = root.find("Schematic")
    # Exact repeated vertices are file evidence, not a rendered stroke.
    branch = sch.find("Buses/Bus/Wires/Wire[@Id='1']/Points")
    branch[0].set("Y", "8")
    branch[0].set("Dir", "1")
    short = sch.find("Nets/Net[@Id='1']/Wires/Wire[@Id='0']/Points")
    short[1].set("X", short[0].get("X"))
    raw = ET.tostring(root)
    report = checked(tmp_path, raw, raw)
    guard, form = report["SCH-DRAWING"], report["SCH-WIRE-FORM"]
    assert guard.status == "PASS" and form.status == "FAIL"
    for key in ("collapsed_wires", "collapsed_bus_wires"):
        assert guard.numbers["original"][key] == form.numbers[key] == 1
    assert any("collapsed or missing bus path" in f.message for f in form.findings)
    assert guard.numbers["original"]["segments"] == 9
    branch[0].set("Dir", "0")
    assert checked(tmp_path, ET.tostring(root), raw)["SCH-DRAWING"].status == "FAIL"
    branch[0].set("Dir", "1")
    sch.find("Buses/Bus/Wires/Wire[@Id='1']").set("Connected2", "Free")
    unanchored = ET.tostring(root)
    assert checked(tmp_path, unanchored, unanchored)["SCH-DRAWING"].status == "FAIL"


def paired_drawing():
    s = complete_schematic()
    s.part("R3", "TwoPin", (5, 20), ["DATA+", "DATA-"])
    root = ET.fromstring(s.xml())
    sch = root.find("Schematic")
    sch.append(ET.fromstring("""
        <NetClasses>
          <NetClass Id="0" Type="Normal" UpdateId="1"><Name>Default</Name></NetClass>
          <NetClass Id="1" Type="Differential Pair" UpdateId="3" Width="0.2">
            <Name>Balanced</Name></NetClass>
        </NetClasses>"""))
    for net in sch.findall("Nets/Net"):
        net.set("NetClass", "1" if net.findtext("Name").startswith("DATA") else "0")
    sch.append(ET.fromstring("""
        <DifferentialPairs><DifferentialPair Id="0" PosNet="3" NegNet="4"
            NetClass="1" CustomColor="Y" WireColor="128"><Name>DATA</Name>
        </DifferentialPair></DifferentialPairs>"""))
    return ET.tostring(root)


@pytest.mark.parametrize(("old", "new", "key"), [
    (b'PosNet="3" NegNet="4"', b'PosNet="4" NegNet="3"', "differential_pairs"),
    (b'WireColor="128"', b'WireColor="0"', "differential_pairs"),
    (b'Width="0.2"', b'Width="0.3"', "net_classes"),
    (b'NetClass="0"', b'NetClass="0" Global="Y"', "net_properties"),
])
def test_pair_polarity_class_and_global_properties_are_protected(tmp_path, old, new, key):
    source = paired_drawing()
    assert checked(tmp_path, source, source)["SCH-DRAWING"].status == "PASS"
    guard = checked(tmp_path, source.replace(old, new, 1), source)["SCH-DRAWING"]
    assert guard.status == "FAIL" and any(key in f.message for f in guard.findings)


@pytest.mark.parametrize(("old", "new"), [
    (b'PosNet="3"', b'PosNet="4"'),
    (b'NegNet="4"', b'NegNet="19"'),
    (b'NetClass Id="1"', b'NetClass Id="0"'),
    (b'NetClass="1"', b'NetClass="0"'),
])
def test_invalid_pair_declarations_block_even_on_noop(tmp_path, old, new):
    source = paired_drawing().replace(old, new, 1)
    guard = checked(tmp_path, source, source)["SCH-DRAWING"]
    assert guard.status == "FAIL" and "cannot attest" in guard.findings[0].message
