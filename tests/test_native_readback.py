import pytest

from makepcb.interchange import Netlist
from makepcb.native_readback import readback

VIA = ('(via blind locked (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") '
       '(tenting front back) (net 1) (uuid "v1"))')
SEG = '(segment (start 5 10) (end 10 10) (width 0.25) (layer "F.Cu") (net 1) (uuid "s1"))'
FOOTPRINT = ('(footprint "t:R" (layer "F.Cu") (uuid "f1") (at 5 10 90) '
             '(property "Reference" "R1" (at 0 0 0) (layer "F.Fab") (uuid "p1")) '
             '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A") (uuid "pa")) '
             '(pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "B") (uuid "pb")))')
ZONE = ('(zone (net 2) (net_name "B") (layer "B.Cu") (uuid "z1") (priority 1) '
        '(polygon (pts (xy 0 0) (xy 20 0) (xy 20 20))) (filled_polygon (layer "B.Cu") (pts (xy 1 1))))')


def board(*items: str) -> str:
    return "\n".join(['(kicad_pcb (version 20241229) (generator "pcbnew")',
                      '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (2 "B.Cu" signal))',
                      '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035))))',
                      '(net 0 "") (net 1 "A") (net 2 "B")',
                      '(gr_rect (start 0 0) (end 30 30) (layer "Edge.Cuts") (uuid "e1"))',
                      *items, ")"])


BEFORE = board(VIA, SEG, FOOTPRINT, ZONE)


def fields(result) -> set:
    return {finding.objects for finding in result.findings}


def test_blind_via_saved_as_through_without_tenting_is_refused():
    through = '(via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))'
    result = readback(BEFORE, board(through, SEG, FOOTPRINT, ZONE), set(), "native")
    assert result.status == "FAIL" and result.id == "READBACK-NATIVE"
    assert fields(result) == {("v1", "type"), ("v1", "layers"), ("v1", "locked"), ("v1", "tenting")}
    assert any(f.message == "type: blind -> through" for f in result.findings)


def test_unsupported_objects_are_refused_not_dropped():
    odd_via = VIA.replace("(net 1)", "(net 1) (wormhole yes)")
    result = readback(BEFORE, board(odd_via, SEG, FOOTPRINT, ZONE, "(mystery_object (at 1 1))"), {"v1"}, "apply")
    unsupported = [f.objects for f in result.findings if f.message == "unsupported object"]
    assert result.status == "FAIL" and ("via", "wormhole") in unsupported and ("mystery_object",) in unsupported


def test_untouched_items_changed_are_refused_with_item_and_field():
    moved = FOOTPRINT.replace("(at 5 10 90)", "(at 5 10 0)").replace('(net 2 "B")', '(net 1 "A")')
    result = readback(BEFORE, board(VIA, SEG.replace("0.25", "0.2"), moved, ZONE.replace("(priority 1)", "")),
                      {"v1"}, "apply")
    assert fields(result) == {("s1", "width"), ("f1", "at"), ("f1", "pad 2 net"), ("z1", "priority")}
    gone = readback(BEFORE, board(VIA, FOOTPRINT, ZONE, SEG.replace('"s1"', '"s2"')), set(), "apply")
    assert {f.message for f in gone.findings} == {"removed outside the allowed set", "added outside the allowed set"}


def test_allowed_items_may_change_and_new_items_be_created():
    rerouted = SEG.replace("(end 10 10)", "(end 12 10)")
    added = SEG.replace('"s1"', '"s9"')
    result = readback(BEFORE, board(VIA, rerouted, added, FOOTPRINT, ZONE), {"s1", "s9"}, "proposal")
    assert result.status == "PASS" and result.numbers["stage"] == "proposal"


def test_identical_and_reformatted_boards_are_accepted_and_refill_is_not_a_change():
    reformatted = board(VIA, SEG.replace("0.25", "0.250"), FOOTPRINT,
                        ZONE.replace("(xy 1 1)", "(xy 2 2)")).replace(" ", "  ").replace('"pcbnew"', '"other"')
    assert readback(BEFORE, BEFORE, set(), "reader").status == "PASS"
    assert readback(BEFORE, reformatted, set(), "fill").status == "PASS"


def test_pin_mapping_is_checked_against_the_original_schematic():
    schematic = Netlist(["R1"], [("A", [("R1", "1"), ("R1", "2")])])
    result = readback(BEFORE, BEFORE, set(), "apply", schematic)
    assert result.status == "FAIL" and {f.where for f in result.findings} == {"schematic"}
    same = Netlist(["R1"], [("A", [("R1", "1")]), ("B", [("R1", "2")])])
    assert readback(BEFORE, BEFORE, set(), "apply", same).status == "PASS"


def test_stage_must_be_named():
    with pytest.raises(ValueError, match="stage"):
        readback(BEFORE, BEFORE, set(), "done")
