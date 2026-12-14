"""A redraw is not an ECO. Exercise the opt-in check through the public entry points."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from makepcb import GateResult, main, run_gates
from makepcb.synthetic import Sch, base_board, complete_schematic


def compare(tmp_path: Path, reference: bytes, candidate: bytes) -> GateResult:
    before, after = tmp_path / "before.xml", tmp_path / "after.xml"
    before.write_bytes(reference)
    after.write_bytes(candidate)
    return next(g for g in run_gates(after, schematic=before) if g.id == "SCH-IDENTITY")


def test_redraw_and_renumber_do_not_change_the_circuit(tmp_path: Path, capsys) -> None:
    before = complete_schematic().write(tmp_path, "original.xml")
    assert not any(g.id == "SCH-IDENTITY" for g in run_gates(before))
    redraw = complete_schematic(r2_at=(21, 0), r1_marks={"RefDes": (0, 4)})
    redraw.note("Overview", (-90, 60))
    redraw.line((-90, 55), (90, 55))
    after = redraw.write(tmp_path)
    after.write_bytes(redraw.xml().replace(b'Id="0" ComponentStyle="TwoPin" ComponentPart',
                                           b'Id="70" ComponentStyle="TwoPin" ComponentPart')
                      .replace(b'Part="0" Pin=', b'Part="70" Pin=')
                      .replace(b'Object1="0" SubObject1=', b'Object1="70" SubObject1=')
                      .replace(b'Net Id="1"', b'Net Id="44"').replace(b'NetId="1"', b'NetId="44"')
                      .replace(b'Pad Id="1"', b'Pad Id="51"').replace(b'PadId="1"', b'PadId="51"')
                      .replace(b'PWR1', b'PWR42').replace(b'Chip', b'NewStyle'))
    args = [str(after), "--schematic", str(before), "--offline", "--json"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    gate = next(g for g in report["gates"] if g["id"] == "SCH-IDENTITY")
    assert gate["status"] == "PASS" and gate["blocks"]
    counts = dict(parts=3, sections=3, pins=6, nets=3)
    for side, path in (("reference", before), ("candidate", after)):
        assert gate["numbers"][side] == dict(counts, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    after.write_bytes(after.read_bytes().replace(b'10k</Value>', b'1k</Value>'))
    assert main(args) == 1
    failed = [g for g in json.loads(capsys.readouterr().out)["gates"] if g["status"] == "FAIL"]
    assert [g["id"] for g in failed] == ["SCH-IDENTITY"]
    assert failed[0]["findings"][0]["message"] == "value: '10k' -> '1k'"


@pytest.mark.parametrize(("old", "new", "reason"), [
    (b"R_0603", b"R_0805", "footprint:"),
    (b"10k</Name>", b"X</Name>", "name:"),
    (b"Passive", b"Input", "kind:"),
    (b'PadId="1"', b'PadId="2"', "pad:"),
    (b"1</PadNumber>", b"3</PadNumber>", "number:"),
    (b"MID</Name>", b"LOW</Name>", "net:"),
    (b'<Pin NetId="1"/>', b'<Pin NetId="1" NotConnected="Y"/>', "NC:"),
    (b"R1</RefDes>", b"R2</RefDes>", "duplicate part identity"),
    (b'<Item Part="0" Pin="0"/>', b'', "pin and net records disagree"),
    (b'<Net Id="1">', b'<Net Id="0">', "duplicate net name or Id"),
    (b'NetId="1"', b'NetId="221"', "unknown net Id"),
    (b'ComponentStyle="TwoPin" ComponentPart', b'ComponentStyle="X" ComponentPart',
     "missing library symbol"),
])
def test_identify_the_difference(tmp_path: Path, old: bytes, new: bytes, reason: str) -> None:
    good = complete_schematic().xml()
    changed = good.replace(old, new, 1)
    for reference, candidate in ((good, changed), (changed, good)):
        result = compare(tmp_path, reference, candidate)
        assert result.status == "FAIL"
        assert any(reason in f.message for f in result.findings)


def test_pin_swap_with_valid_reverse_records_is_not_a_redraw(tmp_path: Path) -> None:
    s = Sch()
    s.part("U1", "TwoPin", (0, 0), ["A", "B"])
    s.part("U2", "TwoPin", (10, 0), ["A", "B"])
    t = Sch()
    t.part("U2", "TwoPin", (60, 0), ["B", "A"], sheet=1)
    t.part("U1", "TwoPin", (40, 0), ["A", "B"], sheet=1)
    result = compare(tmp_path, s.xml(), t.xml())
    assert [f.message for f in result.findings] == ["net: 'A' -> 'B'", "net: 'B' -> 'A'"]
    assert all(f.objects[0] == "U2" for f in result.findings)


def test_missing_or_ambiguous_evidence_never_passes_offline(tmp_path: Path, capsys) -> None:
    s = Sch()
    assert compare(tmp_path, s.xml(), s.xml()).status == "FAIL"
    s.part("H1", "Block", (0, 0), ["A"])
    assert "hierarchy" in str(compare(tmp_path, s.xml(), s.xml()).findings)
    path = complete_schematic().write(tmp_path)
    assert main([str(path), "--offline", "--schematic", str(base_board().write(tmp_path))]) == 2
    assert "not a DipTrace schematic" in capsys.readouterr().err


def test_multi_section_uses_the_shared_footprint_not_local_ids(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET
    from copy import deepcopy

    s = Sch()
    s.part("U1", "TwoPin", (0, 0), ["A", "B"])
    s.part("U1", "TwoPin", (10, 0), ["A", "B"], sheet=1)
    root = ET.fromstring(s.xml())
    symbol = root.find("Library/Components/Component")
    second = deepcopy(symbol.find("Part"))
    second.remove(second.find("Pattern"))
    symbol.append(second)
    root.findall("Schematic/Components/Part")[1].set("ComponentPart", "1")
    original = ET.tostring(root)
    result = compare(tmp_path, original, original)
    assert result.status == "PASS"
    assert result.numbers["candidate"]["parts"] == 1
    assert result.numbers["candidate"]["sections"] == 2
    second.find("Pins/Pin").set("PadId", "2")
    result = compare(tmp_path, original, ET.tostring(root))
    assert [(f.objects, f.message) for f in result.findings] == [
        (("U1", "section 1", "pin index 0"), "pad: '1' -> '2'")]


def test_consistent_extra_port_does_not_masquerade_as_a_new_component(tmp_path: Path) -> None:
    s = complete_schematic()
    original = s.xml()
    s.part("NP1", "Arrow", (60, 40), ["MID"], value="MID")
    assert compare(tmp_path, original, s.xml()).status == "PASS"
    s.part("R3", "TwoPin", (70, 40), ["MID", "GND"])
    result = compare(tmp_path, original, s.xml())
    assert any(f.objects[0] == "R3" and f.message == "added in candidate" for f in result.findings)


def test_native_port_memberships_are_not_physical_pins(tmp_path: Path) -> None:
    source = Path(__file__).parent / "fixtures" / "attiny85-arduino-clone.dchxml"
    original = source.read_bytes()
    untouched = compare(tmp_path, original, original)
    # The fixture also has six dangling part references, distinct from
    # valid port references. Do not silently accept those, even on no-op.
    assert untouched.status == "FAIL"
    assert {f.objects[0] for f in untouched.findings} == {
        f"part Id {i}" for i in range(63, 69)}
    tree = ET.fromstring(original)
    port = next(p for p in tree.findall("Schematic/Components/Part")
                if p.findtext("RefDes") == "NPI1")
    pid = port.attrib["Id"]
    first = tree.find(f"Schematic/Nets/Net/Pins/Item[@Part='{pid}']")
    assert first is not None
    first.set("Pin", "123")
    changed = compare(tmp_path, original, ET.tostring(tree))
    assert changed.status == "FAIL"
    assert [(f.objects[0], f.message) for f in changed.findings if f.objects[0] == "NPI1"] == [
        ("NPI1", "net port pin index is out of range")]


def test_port_listed_without_pin_net_id_does_not_change_physical_pin_parity(tmp_path: Path) -> None:
    sch = complete_schematic()
    sch.part("NP1", "Arrow", (60, 40), ["MID"], value="MID")
    original = sch.xml()
    tree = ET.fromstring(original)
    part = next(p for p in tree.findall("Schematic/Components/Part")
                if p.findtext("RefDes") == "NP1")
    part.find("Pins/Pin").set("NetId", "-1")
    assert compare(tmp_path, original, ET.tostring(tree)).status == "PASS"
