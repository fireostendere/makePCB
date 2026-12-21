"""S1 without the backend: the schematic graph, the model manifest as pin contract, and what blocks a scenario."""
from __future__ import annotations

import copy
import json
import math

import pytest

import spice_design as d
from makepcb.spice import compiler, graph, runner


def read(tmp_path, sch=None, name="design.dchxml"):
    return graph.read((sch or d.schematic()).write(tmp_path, name))


def stop(tmp_path, sch=None, models=None, scenario=None) -> tuple[str, str]:
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(read(tmp_path, sch), models or d.models(), scenario or d.SCENARIO)
    return e.value.verdict, e.value.reason


def changed(index: int, **new) -> list:
    parts = list(d.PARTS)
    refdes, sheet, value, nets = parts[index]
    parts[index] = (new.get("refdes", refdes), new.get("sheet", sheet), value, new.get("nets", nets))
    return parts


def test_the_frozen_bands_are_the_shockley_closed_form():
    vt, par = 1.380649e-23 * 300.15 / 1.602176634e-19, lambda a, b: a * b / (a + b)
    low = par(1000, 2000)
    total = 1000 + par(10000, 100 + low)
    lo, hi = 0.0, 5 / total
    for _ in range(200):  # 5 V = I*1 ohm + Vt ln(I/Is + 1) + I*total
        i = (lo + hi) / 2
        lo, hi = (i, hi) if 5 - i - vt * math.log(i / 1e-14 + 1) - i * total > 0 else (lo, i)
    vsys = i * total
    aux_p = vsys - i * 1000
    aux_m = aux_p / (100 + low) * low
    for want, band in zip((vsys, aux_p, aux_m), d.SCENARIO["required"]):
        assert (band["min"] + band["max"]) / 2 == pytest.approx(want, abs=1e-4)
        assert band["max"] - band["min"] <= 0.0201


def test_the_graph_reads_back_to_the_hand_written_pin_groups(tmp_path):
    g = read(tmp_path)
    assert not g.problems
    assert {"/Main/R1", "/Aux/R1"} <= set(g.instances)  # one refdes, two sheets, two instances
    assert g.instances["/Main/R1"].value == "1k" and g.instances["/Aux/R1"].value == "10k"
    assert compiler.source_relation(g, d.models()) == {n: frozenset(e) for n, e in d.TRUTH.items()}
    assert g.nets["AUX+"].isdisjoint(g.nets["AUX-"])


def test_the_scratch_circuit_keeps_nets_apart_and_has_only_the_stated_source(tmp_path):
    made = compiler.compile_scenario(read(tmp_path), d.models(), d.SCENARIO)
    nodes = made.node_map["nets"]
    assert len(set(nodes.values())) == len(nodes) == 5 and nodes["AUX+"] != nodes["AUX-"] and nodes["GND"] == "n0"
    parts = json.loads(made.bsc)["parts"]
    assert [p["type"] for p in parts].count("vdc") == 1  # no ideal supply per rail
    assert sum(p["type"] == "res" for p in parts) == 6  # R1 R2 R3, the other R1, source impedance, terminator
    assert not any(p["p"].get("r") == 10 for p in parts if p["type"] == "res")  # R9 is not fitted
    assert made.solver == {f"V({n})": f"V({nodes[n]})" for n in ("VSYS", "AUX+", "AUX-")}
    owners = {(t["owner"], t["pad"], t["node"]) for t in made.node_map["terminals"]}
    assert ("/Main/D1", "1", nodes["VIN"]) in owners and ("/Main/D1", "2", nodes["VSYS"]) in owners  # anode first


def test_reordered_xml_gives_the_same_identity_and_the_same_circuit(tmp_path):
    a = read(tmp_path)
    b = read(tmp_path, d.schematic(order=list(reversed(range(len(d.PARTS))))), "shuffled.dchxml")
    assert a.sha256 != b.sha256 and a.identity() == b.identity()
    one, two = (compiler.compile_scenario(g, d.models(), d.SCENARIO) for g in (a, b))
    assert one.bsc == two.bsc and one.node_map["schematic_sha256"] != two.node_map["schematic_sha256"]


def test_a_manifest_that_contradicts_the_schematic_is_a_mapping_error(tmp_path):
    swapped = d.models()
    rows = swapped["instances"]["/Main/D1"]["terminals"]
    rows[0]["net"], rows[1]["net"] = rows[1]["net"], rows[0]["net"]  # model pins swapped against the CAD
    assert stop(tmp_path, models=swapped) == ("ERROR", "terminal_mismatch:/Main/D1.1")
    wrong_pad = d.models()
    wrong_pad["instances"]["/Main/R2"]["terminals"][1]["pad"] = "1"
    assert stop(tmp_path, models=wrong_pad) == ("ERROR", "terminal_mismatch:/Main/R2.2")
    # AUX- merged into AUX+ in the drawing: the reviewed manifest still says AUX-
    assert stop(tmp_path, d.schematic(changed(3, nets=("AUX+", "AUX+")))) == ("ERROR", "terminal_mismatch:/Main/R2.2")
    assert stop(tmp_path, d.schematic(d.PARTS[:-1])) == ("ERROR", "unknown_instance:/Aux/J2")  # connector gone
    no_z = copy.deepcopy(d.SCENARIO)
    no_z["sources"][0]["series_ohm"] = 0
    assert stop(tmp_path, scenario=no_z) == ("ERROR", "source_without_impedance:BENCH")


def test_what_cannot_be_resolved_blocks_the_scenario_as_not_run(tmp_path):
    missing = d.models()
    del missing["instances"]["/Main/R3"]
    assert stop(tmp_path, models=missing) == ("NOT_RUN", "missing_model:/Main/R3")
    vendor = d.models()
    vendor["instances"]["/Main/D1"]["model"] = "vendor:SS14.lib"  # no file, no licence: never an ideal diode instead
    assert stop(tmp_path, models=vendor) == ("NOT_RUN", "unsupported_model:/Main/D1:vendor:SS14.lib")
    no_port = d.models()
    del no_port["instances"]["/Aux/J2"]
    assert stop(tmp_path, d.schematic(d.PARTS[:-1]), no_port) == ("NOT_RUN", "unresolved_boundary:/Aux/J2.1")
    verdict, reason = stop(tmp_path, d.schematic(changed(6, sheet=0)))  # the second R1 moved onto the first one's sheet
    assert verdict == "NOT_RUN" and "duplicate_instance:/Main/R1" in reason
    block = d.schematic()
    block.part("B1", "Block", (0, 40), ["VSYS"])
    assert stop(tmp_path, block) == ("NOT_RUN", "schematic:unsupported_hierarchy:B1")
    one_pad = d.schematic().xml().replace(b'PadId="2">\n    <Name>2</Name>', b'PadId="1">\n    <Name>2</Name>')
    assert one_pad != d.schematic().xml()
    (tmp_path / "pad.dchxml").write_bytes(one_pad)
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(graph.read(tmp_path / "pad.dchxml"), d.models(), d.SCENARIO)
    assert e.value.verdict == "NOT_RUN" and "ambiguous_pad:/Main/R2.1" in e.value.reason


def test_blocked_and_backendless_runs_give_every_required_check_and_write_nothing(tmp_path):
    g, work = read(tmp_path), tmp_path / "work"
    rows = runner.run_design_scenario(g, d.models(), d.SCENARIO, work, None)
    assert len(rows) == 6 and {(r["verdict"], r["reason"]) for r in rows} == {("NOT_RUN", "missing_bspice")}
    missing = d.models()
    del missing["instances"]["/Main/R3"]
    rows = runner.run_design_scenario(g, missing, d.SCENARIO, work, "bspice")
    assert len(rows) == 6 and {r["verdict"] for r in rows} == {"NOT_RUN"} and not work.exists()


def test_a_deck_with_two_nodes_swapped_does_not_match_the_source(tmp_path):
    made = compiler.compile_scenario(read(tmp_path), d.models(), d.SCENARIO)
    node = {t["element"]: [] for t in made.node_map["terminals"]}
    for t in made.node_map["terminals"]:
        node[t["element"]].append("0" if t["node"] == "n0" else t["node"])
    deck = "* hand deck\n" + "\n".join(f"{e} {a} {b} 1" for e, (a, b) in node.items()) + "\n.model X D\n"
    seen = compiler.deck_incidence(deck, "n0")
    assert seen == made.incidence
    assert compiler.deck_relation(seen, made.node_map) == compiler.source_relation(read(tmp_path), d.models())
    a, b = node["D1"]
    turned = compiler.deck_incidence(deck.replace(f"D1 {a} {b} 1", f"D1 {b} {a} 1"), "n0")
    assert turned != made.incidence
    with pytest.raises(compiler.Blocked):
        compiler.deck_incidence(deck + "X1 n1 n2 sub\n", "n0")
