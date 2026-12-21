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
    assert stop(tmp_path, block) == ("NOT_RUN", "schematic:open_hierarchy_pin:B1.X")  # a block pin that leads nowhere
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
        compiler.deck_incidence(deck + "Q1 n1 n2 n3 npn\n", "n0")


def test_a_manifest_nobody_reviewed_and_every_missing_model_are_named(tmp_path):
    draft = d.models() | {"reviewed_by": ""}
    assert stop(tmp_path, models=draft) == ("NOT_RUN", "manifest_not_reviewed")
    holes = d.models()
    del holes["instances"]["/Main/R3"]
    holes["instances"]["/Main/D1"] = {"model": None, "note": "choose a model"}
    assert stop(tmp_path, models=holes) == ("NOT_RUN", "missing_model:/Main/D1,/Main/R3")


def test_draft_models_reads_plain_values_and_leaves_the_rest_open(tmp_path):
    from makepcb.spice import cli
    design = d.schematic().write(tmp_path)
    assert cli.main(["draft-models", str(design), "--out", str(tmp_path / "draft.json")]) == 0
    draft = json.loads((tmp_path / "draft.json").read_text())
    assert draft["reviewed_by"] == "" and set(draft["instances"]) == set(d.models()["instances"])
    assert draft["instances"]["/Main/R1"] == d.models()["instances"]["/Main/R1"] | {"origin": "drafted from the schematic value '1k': review it"}
    assert draft["instances"]["/Main/R2"]["params"] == {"r": 100.0} and draft["instances"]["/Aux/R1"]["params"] == {"r": 10000.0}
    for key in ("/Main/J1", "/Main/D1", "/Main/R9"):  # a connector, a diode, "10R DNP": a person decides
        assert draft["instances"][key]["model"] is None and len(draft["instances"][key]["terminals"]) == 2
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(read(tmp_path), compiler.load_models((tmp_path / "draft.json").read_text()), d.SCENARIO)
    assert e.value.reason == "manifest_not_reviewed"
    for text, want in (("4k7", 4700.0), ("0R", 0.0), ("1R5", 1.5), ("2M2", 2.2e6), ("100", 100.0), ("47k 1%", None), ("NTC", None)):
        assert cli.plain_value(text, "R") == want
    for text, want in (("100n", 1e-7), ("4.7uF", 4.7e-6), ("22p", 2.2e-11), ("1u 16V", None)):
        assert cli.plain_value(text, "C") == pytest.approx(want) if want else cli.plain_value(text, "C") is None


HALF = ".subckt HALF top mid bot\nR1 top mid 1k\nR2 mid bot 1k\n.ends\n"


def external(tmp_path, text=HALF, **change):
    """A three-pin part U1 (TOP, MIDDLE, GND) with a self-authored subcircuit file next to the manifest."""
    import hashlib
    from makepcb.synthetic import Sch
    sch = Sch()
    sch.part("J1", "TwoPin", (0, 0), ["TOP", "GND"], value="CONN2")
    sch.part("U1", "TwoPin", (20, 0), ["TOP", "MIDDLE"], value="HALF")
    xml = sch.xml()
    folder = tmp_path / f"ext{len(list(tmp_path.glob('ext*')))}"
    (folder / "models").mkdir(parents=True)
    (folder / "design.dchxml").write_bytes(xml)
    (folder / "models" / "half.lib").write_text(text)
    entry = {"model": "subckt:PAIR", "file": "models/half.lib", "sha256": hashlib.sha256(text.encode()).hexdigest(),
             "origin": "self-authored for this test", "license": "Apache-2.0, redistributable",
             "terminals": [{"ordinal": 1, "cad_pin_number": "1", "pad": "1", "net": "TOP"},
                           {"ordinal": 2, "cad_pin_number": "2", "pad": "2", "net": "MIDDLE"}]} | change
    manifest = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "instances": {
        "/Main/J1": d._two("builtin:port", {}, ("TOP", "GND")), "/Main/U1": entry}}
    (folder / "models.json").write_text(json.dumps(manifest))
    return folder


PAIR = ".subckt PAIR a b\nR1 a b 1k\n.ends\n"
SCENARIO_X = {"id": "ext.divider", "analysis": {"kind": "op"}, "ground": "/Main/J1.2",
              "sources": [{"id": "S", "volts_dc": 5.0, "series_ohm": 1000.0, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
              "loads": [{"id": "L", "ohms": 2000.0, "positive": "/Main/U1.2", "negative": "/Main/J1.2"}],
              "required": [{"probe": "V(MIDDLE)", "unit": "V", "measure": "dc", "min": 2.499, "max": 2.501}],  # 5 * 2k / 4k
              "comparators": ["analytical"]}


def blocked_ext(folder):
    models = compiler.load_models((folder / "models.json").read_text(), folder)
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(graph.read(folder / "design.dchxml"), models, SCENARIO_X)
    return e.value.verdict, e.value.reason


def test_an_external_model_needs_its_file_digest_provenance_and_pin_count(tmp_path):
    good = external(tmp_path, PAIR)
    made = compiler.compile_scenario(graph.read(good / "design.dchxml"), compiler.load_models((good / "models.json").read_text(), good), SCENARIO_X)
    part = next(p for p in json.loads(made.bsc)["parts"] if p["type"] == "subckt")
    assert part["p"]["modelText"] == PAIR and part["p"]["pinmap"] == [0, 1]
    assert made.node_map["external_models"]["/Main/U1"]["license"] == "Apache-2.0, redistributable"
    assert blocked_ext(external(tmp_path, PAIR, sha256="0" * 64)) == ("ERROR", "model_digest_mismatch:/Main/U1")
    assert blocked_ext(external(tmp_path, PAIR, license="")) == ("NOT_RUN", "model_without_provenance:/Main/U1")
    assert blocked_ext(external(tmp_path, PAIR, file="models/absent.lib")) == ("NOT_RUN", "model_file_missing:/Main/U1")
    assert blocked_ext(external(tmp_path, PAIR, file="../models.json")) == ("ERROR", "model_path_outside_root:/Main/U1")
    assert blocked_ext(external(tmp_path, ".include other.lib\n" + PAIR)) == ("NOT_RUN", "model_has_includes:/Main/U1")
    assert blocked_ext(external(tmp_path, HALF.replace("HALF", "PAIR"))) == ("ERROR", "subckt_pin_count:/Main/U1")
    assert blocked_ext(external(tmp_path, HALF)) == ("ERROR", "subckt_not_in_file:/Main/U1:PAIR")
    missing_root = compiler.load_models((good / "models.json").read_text())
    with pytest.raises(compiler.Blocked) as e:
        compiler.compile_scenario(graph.read(good / "design.dchxml"), missing_root, SCENARIO_X)
    assert e.value.reason == "model_file_missing:/Main/U1"


def test_an_unconnected_pin_is_allowed_on_a_boundary_part_only(tmp_path):
    from makepcb.synthetic import Sch

    def build(model):
        sch = Sch()
        sch.part("J1", "TwoPin", (0, 0), ["TOP", "GND"], value="CONN2")
        sch.part("J2", "TwoPin", (20, 0), ["TOP", None], value="x")
        sch.part("R1", "TwoPin", (40, 0), ["TOP", "GND"], value="1k")
        folder = tmp_path / model.replace(":", "_")
        folder.mkdir()
        g = graph.read(sch.write(folder))
        rows = [{"ordinal": i + 1, "cad_pin_number": p.number, "pad": p.pad, "net": p.net} for i, p in enumerate(g.instances["/Main/J2"].pins)]
        models = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "instances": {
            "/Main/J1": d._two("builtin:port", {}, ("TOP", "GND")), "/Main/R1": d._two("builtin:R", {"r": 1000.0}, ("TOP", "GND")),
            "/Main/J2": {"model": model, "params": {"r": 1.0}, "terminals": rows}}}
        scenario = SCENARIO_X | {"loads": [], "required": [{"probe": "V(TOP)", "unit": "V", "measure": "dc", "min": 2.4, "max": 2.6}]}
        return compiler.compile_scenario(g, models, scenario)

    assert build("builtin:port").node_map["nets"]["TOP"]
    with pytest.raises(compiler.Blocked) as e:
        build("builtin:R")
    assert e.value.reason.startswith("unresolved_pin:/Main/J2")


def test_a_listed_and_hashed_include_is_inlined_and_any_other_is_refused(tmp_path):
    import hashlib
    digest = hashlib.sha256(PAIR.encode()).hexdigest()

    def build(listed):
        folder = external(tmp_path, "* wrapper\n.include inner.lib\n.subckt PAIR2 a b\nX1 a b PAIR\n.ends\n", model="subckt:PAIR2",
                          **({"includes": listed} if listed is not None else {}))
        (folder / "models" / "inner.lib").write_text(PAIR)
        return folder

    good = build([{"file": "inner.lib", "sha256": digest}])
    made = compiler.compile_scenario(graph.read(good / "design.dchxml"), compiler.load_models((good / "models.json").read_text(), good), SCENARIO_X)
    text = next(p for p in json.loads(made.bsc)["parts"] if p["type"] == "subckt")["p"]["modelText"]
    assert ".include" not in text and "R1 a b 1k" in text
    assert blocked_ext(build(None)) == ("NOT_RUN", "model_has_includes:/Main/U1")
    assert blocked_ext(build([{"file": "inner.lib", "sha256": "0" * 64}])) == ("ERROR", "model_digest_mismatch:/Main/U1:inner.lib")
    assert blocked_ext(build([{"file": "../models.json", "sha256": digest}])) == ("NOT_RUN", "model_has_includes:/Main/U1")
    corners = "* corners\n.lib slow\n.subckt PAIR a b\nR1 a b 2k\n.ends\n.endl slow\n.lib typ\n" + PAIR + ".endl typ\n"
    listed = [{"file": "corners.lib", "sha256": hashlib.sha256(corners.encode()).hexdigest()}]
    for name, want in (("typ", "R1 a b 1k"), ("slow", "R1 a b 2k"), ("fast", None)):
        folder = external(tmp_path, f".lib corners.lib {name}\n.subckt PAIR2 a b\nX1 a b PAIR\n.ends\n", model="subckt:PAIR2", includes=listed)
        (folder / "models" / "corners.lib").write_text(corners)
        if want is None:
            assert blocked_ext(folder) == ("ERROR", "lib_section_not_in_file:/Main/U1:fast")
            continue
        made = compiler.compile_scenario(graph.read(folder / "design.dchxml"), compiler.load_models((folder / "models.json").read_text(), folder), SCENARIO_X)
        text = next(p for p in json.loads(made.bsc)["parts"] if p["type"] == "subckt")["p"]["modelText"]
        assert want in text and ".lib" not in text and text.count(".subckt PAIR ") == 1
    nested = build([{"file": "inner.lib", "sha256": hashlib.sha256(b".include leaf.lib\n").hexdigest()},
                    {"file": "leaf.lib", "sha256": digest}])
    (nested / "models" / "inner.lib").write_text(".include leaf.lib\n")
    (nested / "models" / "leaf.lib").write_text(PAIR)
    made = compiler.compile_scenario(graph.read(nested / "design.dchxml"), compiler.load_models((nested / "models.json").read_text(), nested), SCENARIO_X)
    assert "R1 a b 1k" in next(p for p in json.loads(made.bsc)["parts"] if p["type"] == "subckt")["p"]["modelText"]


def test_a_net_through_a_hierarchy_block_is_one_net_of_the_circuit(tmp_path):
    """The divider's lower resistor sits in a block's sheet; each side calls the middle net its own name."""
    from makepcb.synthetic import Sch
    sch = Sch()
    sch.sheets = ["Main", "Child"]
    sch.part("J1", "TwoPin", (0, 0), ["TOP", "GND"], value="CONN2")
    sch.part("R1", "TwoPin", (20, 0), ["TOP", "OUTER"], value="1k")
    sch.part("Block1", "Block", (40, 0), ["OUTER"])
    sch.part("HConnector1", "HConn", (0, 0), ["INNER"], value="X", sheet=1)
    sch.part("R2", "TwoPin", (20, 0), ["INNER", "GND"], value="1k", sheet=1)
    g = graph.read(sch.write(tmp_path))
    assert g.problems == [] and g.nets["OUTER"] == {("/Main/R1", "2"), ("/Child/R2", "1")} and "INNER" not in g.nets
    models = {"schema": "makepcb.spice-models.v1", "reviewed_by": "test", "instances": {
        "/Main/J1": d._two("builtin:port", {}, ("TOP", "GND")), "/Main/R1": d._two("builtin:R", {"r": 1000.0}, ("TOP", "OUTER")),
        "/Child/R2": d._two("builtin:R", {"r": 1000.0}, ("OUTER", "GND"))}}
    scenario = SCENARIO_X | {"loads": [], "required": [{"probe": "V(OUTER)", "unit": "V", "measure": "dc", "min": 1.6, "max": 1.7}]}
    made = compiler.compile_scenario(g, models, scenario)  # 5 V, 1k source, 1k, 1k: 1.667 V
    assert sorted(p["type"] for p in json.loads(made.bsc)["parts"]) == ["gnd", "res", "res", "res", "vdc"]


def test_a_row_may_name_its_model_terminal(tmp_path):
    """The diode drawn cathode first: the manifest says which pad is which, the drawing order does not."""
    read(tmp_path)
    models = d.models()
    rows = models["instances"]["/Main/D1"]["terminals"]
    made = compiler.compile_scenario(read(tmp_path), models, d.SCENARIO)
    models["instances"]["/Main/D1"]["terminals"] = [rows[0] | {"terminal": 2}, rows[1] | {"terminal": 1}]
    turned = compiler.compile_scenario(read(tmp_path), models, d.SCENARIO)
    nodes = lambda m: [t["node"] for t in m.node_map["terminals"] if t["owner"] == "/Main/D1"]
    assert nodes(turned) == nodes(made)[::-1]
