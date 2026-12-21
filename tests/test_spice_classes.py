"""S6a: the net-class proposal from real scenario evidence. Proposal only: nothing here routes or edits a rule."""
from __future__ import annotations

import json

import pytest

import spice_design as d
from makepcb.board_gates import ipc2221_width_mm
from makepcb.spice import backend, classes, cli, evaluate
from test_spice_cli import real, run


def evidence(tmp_path, name, scenarios, order=None):
    folder = tmp_path / f"in_{name}"
    folder.mkdir()
    design = d.schematic(d.PARTS_T, order=order).write(folder)
    (folder / "scenarios.json").write_text(json.dumps({"schema": evaluate.SCHEMA, "scenarios": scenarios}))
    (folder / "models.json").write_text(json.dumps(d.models_t()))
    code, doc = run([str(design), "--scenarios", str(folder / "scenarios.json"), "--models", str(folder / "models.json")], tmp_path / name)
    return tmp_path / name, code, {p.name: evaluate.sha256(p) for p in folder.iterdir()}, folder


def stack(tmp_path, **change):
    path = tmp_path / f"stack{len(list(tmp_path.glob('stack*')))}.json"
    path.write_text(json.dumps(d.STACK | change))
    return path


BOTH = [d.scenario_t("both_on", [d.LOAD_U1, d.LOAD_U2])]
EITHER = [d.scenario_t("only_u1", [d.LOAD_U1]), d.scenario_t("only_u2", [d.LOAD_U2])]


def test_real_concurrent_loads_add_on_the_trunk_and_exclusive_ones_do_not(tmp_path):
    real()
    par = lambda a, b: a * b / (a + b)
    v = 5 * par(12.5, 50 / 7) / (0.011 + par(12.5, 50 / 7))  # independent: source 1 mohm + F1 10 mohm, then the loads
    i1, i2 = v / 12.5, v / (50 / 7)
    out, code, before, folder = evidence(tmp_path, "both", BOTH)
    assert code == 0
    p = classes.propose(out, stack(tmp_path))
    load = p["nets"]["VLOAD"]
    assert p["status"] == "proposed" and load["envelope_amps"] == pytest.approx(i1 + i2, abs=1e-6)  # about 1.1 A
    assert load["to"] == {"J2.1": pytest.approx(i1, abs=1e-6), "J3.1": pytest.approx(i2, abs=1e-6)} and load["from"] == ["F1.2"]
    assert p["nets"]["VIN"]["envelope_amps"] == pytest.approx(i1 + i2, abs=1e-6) and p["nets"]["VIN"]["from"] == ["J1.1"]
    assert p["nets"]["GND"]["envelope_amps"] == pytest.approx(i1 + i2, abs=1e-6)  # the return, counted once
    assert load["to"]["J2.1"] < load["envelope_amps"]  # the U1 branch is not a 1.1 A sink
    design = load["design_amps"]
    assert design == pytest.approx(1.25 * (i1 + i2), abs=1e-6)
    top, inner = ipc2221_width_mm(design, 1.0, 10.0, True), ipc2221_width_mm(design, 0.5, 10.0, False)
    assert load["widths_mm"]["Top"] >= top > load["widths_mm"]["Top"] - 0.05  # rounded up to the step, never down
    assert load["widths_mm"]["In1"] >= inner and load["widths_mm"]["In1"] > 2 * load["widths_mm"]["Top"]  # thin inner copper
    assert load["rules_fragment"]["nets"]["VLOAD"]["from"] == ["F1.2"] and any("voltage_drop" in u for u in load["unresolved"])
    assert before == {q.name: evaluate.sha256(q) for q in folder.iterdir()}  # planning wrote nothing to the sources

    either = classes.propose(evidence(tmp_path, "either", EITHER)[0], stack(tmp_path))
    assert either["nets"]["VLOAD"]["envelope_amps"] == pytest.approx(5 * (50 / 7) / (0.011 + 50 / 7) / (50 / 7), abs=1e-6)  # 0.7, not 1.1
    assert either["nets"]["VLOAD"]["limiting_scenario"] == "only_u2" and set(either["nets"]["VLOAD"]["per_scenario"]) == {"only_u1", "only_u2"}
    assert either["nets"]["VLOAD"]["to"]["J2.1"] == pytest.approx(5 / 12.511, abs=1e-6)  # each load keeps its own maximum

    shuffled = classes.propose(evidence(tmp_path, "shuffled", BOTH, order=[3, 1, 2, 0])[0], stack(tmp_path))
    assert {n: (e["status"], e["widths_mm"], e["from"], e["to"]) for n, e in shuffled["nets"].items()} == {
        n: (e["status"], e["widths_mm"], e["from"], pytest.approx(e["to"])) for n, e in p["nets"].items()}


def test_real_proposal_never_weakens_a_rule_and_reports_conflict_and_missing_stack(tmp_path):
    real()
    out = evidence(tmp_path, "both", BOTH)[0]
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"nets": {"VLOAD": 3.0}}))  # the designer already asked for 3 A
    kept = classes.propose(out, stack(tmp_path), rules)["nets"]["VLOAD"]
    assert kept["design_amps"] == 3.0 and kept["limiting"] == "existing_rule" and kept["existing_rule_amps"] == 3.0
    limit = tmp_path / "limits.json"
    limit.write_text(json.dumps({"VLOAD": {"width_max_mm": 0.2, "why": "impedance range of the pair"}}))
    tight = classes.propose(out, stack(tmp_path), None, limit)
    assert tight["status"] == "conflict" and tight["nets"]["VLOAD"]["status"] == "conflict" and tight["nets"]["VIN"]["status"] == "proposed"
    for no_stack in (None, stack(tmp_path, reviewed_by=""), stack(tmp_path, layers=[])):
        bare = classes.propose(out, no_stack)
        assert bare["status"] == "not_evaluated" and all(e["widths_mm"] is None for e in bare["nets"].values())  # never 1 oz by assumption
    assert cli.main(["propose-classes", str(out), "--out", str(tmp_path / "bare.json")]) == 1
    assert cli.main(["propose-classes", str(out), "--stack", str(stack(tmp_path)), "--out", str(tmp_path / "p.json")]) == 0
    assert json.loads((tmp_path / "p.json").read_text())["schema"] == "makepcb.netclass-proposal.v1"
    with pytest.raises(SystemExit):
        cli.main(["propose-classes", str(out), "--out", str(tmp_path / "p.json")])  # never over an existing file

    failing = [d.scenario_t("both_on", [d.LOAD_U1, d.LOAD_U2]) | {"required": [{"probe": "V(VLOAD)", "unit": "V", "measure": "dc", "min": 4.999, "max": 5.0}]}]
    bad = classes.propose(evidence(tmp_path, "failing", failing)[0], stack(tmp_path))
    assert bad["status"] == "not_evaluated" and bad["problems"] == ["scenario_not_pass:both_on:FAIL"]
    assert all(e["envelope_amps"] is None and e["widths_mm"] is None for e in bad["nets"].values())  # a failed case is not a zero
    raw = out / "both_on" / "both_on.stdout.txt"
    raw.write_text(raw.read_text().replace("0.", "0.0", 1))
    assert classes.propose(out, stack(tmp_path))["problems"] == ["artifacts_changed:both_on"]


def test_without_a_backend_there_is_no_envelope(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "find", lambda: None)
    p = classes.propose(evidence(tmp_path, "none", BOTH)[0], stack(tmp_path))
    assert p["status"] == "not_evaluated" and p["nets"] == {} and p["problems"] == ["scenario_not_pass:both_on:NOT_RUN"]
