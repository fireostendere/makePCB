"""PCB-VIAS must agree with the reader about which ViaStyle marks are drilled."""
from __future__ import annotations

from makepcb import run_gates
from makepcb.synthetic import Pcb


def via_gate(pcb, tmp_path):
    return next(g for g in run_gates(pcb.write(tmp_path)) if g.id == "PCB-VIAS")


def test_an_undrilled_mark_cannot_bridge_ends_on_different_layers(tmp_path):
    pcb = Pcb()
    pcb.trace("A", [(6, 10), (10, 10, 0, .2, "via"), (14, 10, 0, .2)])
    pcb.trace("A", [(10, 9), (10, 10, 0, .2)])
    pcb.trace("A", [(10, 10), (10, 15, 1, .2)])
    gate = via_gate(pcb, tmp_path)
    assert gate.status == "FAIL"
    assert any("meet where there is no via" in f.message for f in gate.findings)
    assert gate.numbers["vias"] == gate.numbers["vias_on_traces"] == 0
    pcb.via("A", (10, 10))
    gate = via_gate(pcb, tmp_path)
    assert gate.status == "PASS"
    assert gate.numbers["vias"] == 1 and gate.numbers["vias_on_traces"] == 0


def test_a_floating_mark_does_not_count_as_the_only_via_on_a_two_layer_board(tmp_path):
    pcb = Pcb()
    pcb.trace("A", [(3, 10), (10, 10, 0, .2, "via")])
    pcb.trace("B", [(11, 10), (17, 10, 1, .2)])
    gate = via_gate(pcb, tmp_path)
    assert gate.status == "FAIL"
    assert [f.message for f in gate.findings] == ["traces run on both layers and the board has no via"]


def test_a_point_with_an_unknown_via_style_is_not_a_plated_barrel(tmp_path):
    pcb = Pcb()
    pcb.trace("A", [(6, 10), (10, 10, 0, .2, "via"), (14, 10, 1, .2)])
    assert via_gate(pcb, tmp_path).status == "PASS"
    pcb.nets["A"][0] = pcb.nets["A"][0].replace('ViaStyle="0"', 'ViaStyle="99"')
    gate = via_gate(pcb, tmp_path)
    assert gate.status == "FAIL" and gate.numbers["vias"] == 0
    assert any("trace changes layer where there is no via" in f.message for f in gate.findings)
