"""PCB-NETLIST, PCB-FAB and the duplicate RefDes of SCH-NET, each passing and failing."""

from __future__ import annotations

import json
from pathlib import Path

from makepcb.synthetic import Pcb, Sch, base_board, board_schematic, complete_schematic

from makepcb import GateResult, run_gates


def gate(path: Path, gate_id: str, **options: Path) -> GateResult:
    return next(g for g in run_gates(path, **options) if g.id == gate_id)


def netlist(tmp_path: Path, pcb: Pcb, sch_parts: list[tuple[str, list[str | None], str]],
            rules: dict | None = None) -> GateResult:
    sch = board_schematic() if not sch_parts else Sch()
    for i, (refdes, nets, value) in enumerate(sch_parts):
        sch.part(refdes, "TwoPin", (20 * i, 0), nets, value=value)
    options: dict[str, Path] = {"schematic": sch.write(tmp_path)}
    if rules is not None:
        options["rules"] = tmp_path / "rules.json"
        options["rules"].write_text(json.dumps(rules))
    return gate(pcb.write(tmp_path), "PCB-NETLIST", **options)


BASE = [("J1", ["+5V", "GND"], ""), ("R1", ["+5V", "SIG"], ""), ("R2", ["SIG", "GND"], "")]


def test_netlist_passes_on_its_own_schematic_and_does_not_run_without_one(tmp_path: Path) -> None:
    assert netlist(tmp_path, base_board(), []).status == "PASS"
    assert gate(base_board().write(tmp_path), "PCB-NETLIST").status == "NOT_RUN"


def test_a_renamed_net_is_the_same_circuit(tmp_path: Path) -> None:
    renamed = [("J1", ["VIN", "GND"], ""), ("R1", ["VIN", "MID"], ""), ("R2", ["MID", "GND"], "")]
    result = netlist(tmp_path, base_board(), renamed)
    assert (result.status, result.numbers["renamed_nets"]) == ("PASS", 2)


def test_a_pad_on_another_net_fails(tmp_path: Path) -> None:
    swapped = [("J1", ["GND", "+5V"], ""), ("R1", ["+5V", "SIG"], ""), ("R2", ["SIG", "GND"], "")]
    result = netlist(tmp_path, base_board(), swapped)
    assert result.status == "FAIL"
    assert "J1.1->+5V" in " | ".join(f.message for f in result.findings)


def test_a_resistor_placed_end_for_end_is_the_same_circuit(tmp_path: Path) -> None:
    turned = [("J1", ["+5V", "GND"], ""), ("R1", ["SIG", "+5V"], ""), ("R2", ["SIG", "GND"], "")]
    result = netlist(tmp_path, base_board(), turned)
    assert (result.status, result.numbers["swapped_unpolarized"]) == ("PASS", ["R1"])


def test_missing_extra_and_value(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.comp("FID1", "Chip", (18, 18), {}, silk=None)  # no net: no circuit
    parts = [*BASE[:2], ("R2", ["SIG", "GND"], "10k"), ("C9", ["+5V", "GND"], "")]
    result = netlist(tmp_path, pcb, parts)
    found = {(f.objects[0], f.message.split(" ")[0]) for f in result.findings}
    assert ("C9", "part") in found and ("R2", "value") in found
    assert result.numbers["board_only_unconnected"] == 1
    kept = netlist(tmp_path, pcb, [*BASE, ("C9", [None, None], "")], {"no_footprint": ["C9"]})
    assert kept.status == "PASS"


def test_fab_passes_within_the_files_minimums_and_fails_below(tmp_path: Path) -> None:
    assert gate(base_board().write(tmp_path), "PCB-FAB").status == "PASS"
    pcb = base_board()
    pcb.trace("SIG", [(9, 12), (13, 12, 0, 0.1)])
    pcb.sizes = 'MinTrace="0.15" MinDrill="0.35" MinRing="0.2"'
    result = gate(pcb.write(tmp_path), "PCB-FAB")
    assert result.status == "FAIL"
    assert (result.numbers["trace"], result.numbers["drill"], result.numbers["ring"]) == (1, 1, 1)
    ring = next(f for f in result.findings if "ring" in f.message)
    assert ring.measured is not None and abs(ring.measured - 0.15) < 1e-6  # via 0.6 / 0.3


def test_fab_does_not_run_without_limits(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.sizes = None
    assert gate(pcb.write(tmp_path), "PCB-FAB").status == "NOT_RUN"


def test_duplicate_refdes_fails_sch_net(tmp_path: Path) -> None:
    assert gate(complete_schematic().write(tmp_path), "SCH-NET").status == "PASS"
    sch = complete_schematic()
    sch.part("R1", "TwoPin", (40, -15), ["+5V", "GND"], value="1k")
    result = gate(sch.write(tmp_path), "SCH-NET")
    assert "2 parts carry this RefDes" in [f.message for f in result.findings]


def test_a_net_through_a_hierarchy_block_is_one_net(tmp_path: Path) -> None:
    """R1 on the main sheet reaches R2 in the block's sheet through the block pin X and the
    connector it names by PadId (part Id 2); the two sides name the net differently."""
    from makepcb.synthetic import Pcb, Sch

    sch = Sch()
    sch.part("R1", "TwoPin", (50, 50), ["A", "OUTER"])
    sch.part("Block1", "Block", (80, 50), ["OUTER"])
    sch.part("HConnector1", "HConn", (50, 50), ["INNER"], value="X", sheet=1)
    sch.part("R2", "TwoPin", (80, 50), ["INNER", "B"], sheet=1)
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 10), {1: "A", 2: "SIG"})
    pcb.comp("R2", "Chip", (15, 10), {1: "SIG", 2: "B"})
    pcb.trace("SIG", [(6, 10), (14, 10, 0, 0.25)])
    gate = next(g for g in run_gates(pcb.write(tmp_path), schematic=sch.write(tmp_path))
                if g.id == "PCB-NETLIST")
    assert gate.status == "PASS", [f.message for f in gate.findings]


def test_a_terminal_on_several_pads_is_numbered_with_an_at_sign(tmp_path: Path) -> None:
    """DipTrace numbers the pads of one terminal "2@" (a connector's shell tabs): pad 2 of the schematic."""
    board = base_board().write(tmp_path)
    text = board.read_text(encoding="utf-8")
    board.write_text(text.replace("<Number>2</Number>", "<Number>2@</Number>"), encoding="utf-8")
    assert gate(board, "PCB-NETLIST", schematic=board_schematic().write(tmp_path)).status == "PASS"
