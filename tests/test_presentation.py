"""A presentation edit may move and frame the circuit, never change it. Both files come from disk."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

from makepcb.controls import _hierarchy
from makepcb.presentation import check_presentation
from makepcb.synthetic import base_schematic, complete_schematic

BODY = b'<Point X="-2.54" Y="-1"/><Point X="2.54" Y="1"/>'


def check(tmp_path: Path, original: bytes, edited: bytes, **options):
    (tmp_path / "original.dchxml").write_bytes(original)
    (tmp_path / "edited.dchxml").write_bytes(edited)
    return check_presentation(tmp_path / "original.dchxml", tmp_path / "edited.dchxml", **options)


def messages(gate) -> set[tuple[str, str]]:
    return {(f.objects[0], f.message) for f in gate.findings}


def frame(sch, n: int, x0: float, y0: float, x1: float, y1: float) -> None:
    sch.shapes.append(f'<Shape Id="{n}" Type="Rectangle" Sheet="0"><Points><Point X="{x0}" Y="{y0}"/>'
                      f'<Point X="{x1}" Y="{y1}"/></Points></Shape>')


def test_moved_parts_and_rerouted_wires_keep_identity(tmp_path: Path) -> None:
    moved = complete_schematic(r2_at=(21, 0), flag_angle=3.14159)
    result = check(tmp_path, complete_schematic().xml(), moved.xml())
    assert result.identity.status == "PASS" and result.identity.blocks
    assert not result.review.blocks and "not machine-provable" in result.review.note


def test_wire_replaced_by_two_net_labels_fails_unless_the_net_may_change_form(tmp_path: Path) -> None:
    labelled = complete_schematic()
    labelled.part("NP1", "Arrow", (5.08, 0), ["MID"], value="MID")
    labelled.part("NP2", "Arrow", (14.92, 0), ["MID"], value="MID")
    labelled.nets["MID"]["wires"].clear()
    original = complete_schematic().xml()
    for a, b in ((original, labelled.xml()), (labelled.xml(), original)):  # and labels back to a wire
        failed = check(tmp_path, a, b).identity
        assert failed.status == "FAIL"
        assert {f.objects[0] for f in failed.findings} == {"R1", "R2"}
        assert all("drawn wires reach" in f.message for f in failed.findings)
        assert check(tmp_path, a, b, form_may_change=["MID"]).identity.status == "PASS"


def test_pin_moved_to_another_net_fails(tmp_path: Path) -> None:
    swapped = base_schematic()
    swapped.part("C1", "TwoPin", (10, -15), ["+5V", "MID"], value="100n")
    swapped.wire("+5V", [(4.92, -15.0), (-10.0, -15.0), (-10.0, 0.0)], ("Pin", 4, 0), ("Wire", 0, 1))
    swapped.wire("GND", [(15.08, -15.0), (27.0, -15.0), (27.0, 0.0)], ("Pin", 4, 1), ("Wire", 0, 1))
    result = check(tmp_path, complete_schematic().xml(), swapped.xml()).identity
    assert result.status == "FAIL"
    assert ("C1", "net: 'GND' -> 'MID'") in messages(result)


def test_altered_symbol_graphics_fail(tmp_path: Path) -> None:
    original = complete_schematic().xml()
    assert original.count(BODY) == 1
    result = check(tmp_path, original, original.replace(BODY, BODY.replace(b'Y="1"', b'Y="1.5"'))).identity
    assert result.status == "FAIL"
    assert {f.objects[:2] for f in result.findings} == {
        ("symbol", ref) for ref in ("R1", "R2", "C1")}


def test_removed_part_fails(tmp_path: Path) -> None:
    result = check(tmp_path, complete_schematic().xml(), base_schematic().xml()).identity
    assert result.status == "FAIL"
    assert ("C1", "missing from candidate") in messages(result)


def test_block_whose_child_sheet_is_missing_fails(tmp_path: Path) -> None:
    linked = _hierarchy(True)
    assert check(tmp_path, linked, linked).identity.status == "PASS"
    result = check(tmp_path, linked, _hierarchy(False)).identity
    assert result.status == "FAIL"
    assert any(f.where == "edited" and "unknown sheet '1'" in f.message for f in result.findings)
    # a missing sheet fails even when the original has the same defect
    assert check(tmp_path, _hierarchy(False), _hierarchy(False)).identity.status == "FAIL"


def test_frames_groups_and_texts_are_review_remarks_not_failures(tmp_path: Path) -> None:
    framed = complete_schematic()
    frame(framed, 10, -7, -5, 27, 12)           # R1 and R2, titled
    framed.note("Divider", (0, 9))
    frame(framed, 11, 12, -3, 40, 3)            # R2 again, overlapping the first, no title
    frame(framed, 12, 60, 40, 80, 60)           # nothing inside
    framed.note("Decoupling", (8, -15))         # over C1
    result = check(tmp_path, complete_schematic().xml(), framed.xml())
    assert result.identity.status == "PASS"
    review = result.review
    assert review.status == "REMARK"
    found = messages(review)
    assert found >= {("rectangle #11", "frame or group has no title"),
                     ("rectangle #12", "frame or group encloses no part"),
                     ("rectangle #12", "frame or group has no title"),
                     ("R2", "part sits in two groups"),
                     ('note "Decoupling"', "description overlaps a part or wire")}
    assert not any(f.objects[0] in ("rectangle #10", 'note "Divider"') for f in review.findings)
    over = next(f for f in review.findings if f.objects[0] == 'note "Decoupling"')
    assert "C1" in over.objects
    first = review.numbers["frames"][0]
    assert first["parts"] == ["R1", "R2"] and first["texts"] == ["Divider"]


def test_reads_the_saved_files_not_the_object_in_memory(tmp_path: Path) -> None:
    sch = complete_schematic()
    original, edited = sch.write(tmp_path, "original.dchxml"), sch.write(tmp_path, "edited.dchxml")
    sch.part("R9", "TwoPin", (60, 40), ["MID", "GND"], value="1k")
    assert check_presentation(original, edited).identity.status == "PASS"
    sch.write(tmp_path, "edited.dchxml")
    result = check_presentation(original, edited).identity
    assert result.status == "FAIL" and ("R9", "added in candidate") in messages(result)
    root = ET.fromstring(edited.read_bytes())
    assert root.find("Schematic/Components/Part[RefDes='R9']") is not None


def test_the_cli_runs_both_presentation_gates_on_the_saved_file(tmp_path: Path, capsys) -> None:
    from makepcb.run import main

    (tmp_path / "original.dchxml").write_bytes(complete_schematic().xml())
    edited = tmp_path / "edited.dchxml"
    edited.write_bytes(complete_schematic(r2_at=(21, 0)).xml())
    args = [str(edited), "--presentation-of", str(tmp_path / "original.dchxml"), "--json", "--offline"]
    assert main(args) == 0
    gates = {g["id"]: g for g in json.loads(capsys.readouterr().out)["gates"]}
    assert gates["SCH-PRESENTATION"]["status"] == "PASS" and not gates["SCH-PRESENTATION-REVIEW"]["blocks"]
    swapped = base_schematic()
    swapped.part("C1", "TwoPin", (10, -15), ["+5V", "MID"], value="100n")
    edited.write_bytes(swapped.xml())
    assert main(args) == 1
    gates = {g["id"]: g for g in json.loads(capsys.readouterr().out)["gates"]}
    assert gates["SCH-PRESENTATION"]["status"] == "FAIL"
