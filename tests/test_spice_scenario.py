"""Scenario-bound ngspice screening: the traps of the M6 audit, each on a small synthetic circuit.

Tests marked by the ``engine`` fixture run real ngspice (PATH or the makepcb-ngspice docker
image) and are skipped with the reason when there is none; the rest never start it.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from makepcb import spice_scenario as spice
from easyeda_conv.schematic_reader import read_schematic
from makepcb.synthetic import Sch, complete_schematic

# Test fixture: the widely published 1N4148 parameters, supplied as the part's own model.
DIODE_LIB = ".model D1N4148 D(Is=2.52n Rs=0.568 N=1.752 Cjo=4p M=0.4 tt=20n)\n"


@pytest.fixture(scope="module")
def engine() -> spice.Engine:
    found = spice.find_engine()
    if isinstance(found, str):
        pytest.skip(found)
    return found


def _files(folder: Path, sch: Sch, models: dict, scenarios: dict) -> tuple[Path, Path, Path]:
    (folder / "d.lib").write_text(DIODE_LIB)
    (folder / "models.json").write_text(json.dumps(models))
    (folder / "scenarios.json").write_text(json.dumps(scenarios))
    return sch.write(folder), folder / "models.json", folder / "scenarios.json"


def _deck(folder: Path, sch: Sch, models: dict, scenarios: dict, name: str) -> str:
    path, models_file, scenarios_file = _files(folder, sch, models, scenarios)
    _, found, _ = spice.load_scenarios(scenarios_file)
    return spice.build_deck(read_schematic(path), spice.load_models(models_file)[0],
                            next(s for s in found if s.name == name))


def _r(value: str) -> dict:
    return {"element": "R", "pins": ["1", "2"], "value": value}


DIODE = {"element": "D", "pins": ["1", "2"], "value": "D1N4148", "library": "d.lib"}  # pin 1 anode


def _source(net: str, volts: float) -> dict:
    return {"net": net, "ref": "GND", "volts": volts}


def _scenario(name: str, sources: list[dict], probes: list[tuple[str, float, float]], **more) -> dict:
    return {"name": name, "sources": sources,
            "probes": [{"net": n, "min": lo, "max": hi} for n, lo, hi in probes], **more}


# ------------------------------------------------------------------ unique reversible nodes


def _terminated() -> Sch:
    sch = Sch()
    sch.part("RT", "TwoPin", (0, 0), ["AUX+", "AUX-"], value="100")
    sch.part("R2", "TwoPin", (20, 0), ["AUX-", "GND"], value="100")
    return sch


TERMINATED = {"RT": _r("100"), "R2": _r("100")}
AUX = {"ground": "GND", "required": ["aux"],
       "scenarios": [_scenario("aux", [_source("AUX+", 1.0)], [("AUX-", 0.45, 0.55)])]}


def test_aux_plus_and_aux_minus_stay_two_nodes_and_keep_the_terminator(tmp_path: Path) -> None:
    names = ["AUX+", "AUX-", "aux", "AUX", "n_x", "a_2b", "a+", "Ω1", "+5V"]
    assert len({spice.node(n) for n in names}) == len(names)
    assert all(spice.net_of(spice.node(n)) == n for n in names)
    # ngspice folds case: every node is already lower case, so folding cannot merge two
    assert all(spice.node(n) == spice.node(n).lower() for n in names)
    deck = _deck(tmp_path, _terminated(), TERMINATED, AUX, "aux")
    elements = {spice.net_of(line.split()[0][2:]): line.split()[1:]
                for line in deck.splitlines() if line.startswith("R_")}
    a, b, value = elements["RT"]
    assert value == "100"
    assert (spice.net_of(a), spice.net_of(b)) == ("AUX+", "AUX-")


def test_two_nets_of_one_name_are_an_error(tmp_path: Path) -> None:
    path, models_file, _ = _files(tmp_path, _terminated(), TERMINATED, AUX)
    path.write_bytes(_terminated().xml().replace(b"<Name>AUX-</Name>", b"<Name>AUX+</Name>"))
    models, _ = spice.load_models(models_file)
    _, scenarios, _ = spice.load_scenarios(tmp_path / "scenarios.json")
    with pytest.raises(ValueError, match="net names name more than one net: AUX\\+"):
        spice.build_deck(read_schematic(path), models, scenarios[0])


def test_the_terminator_divides_in_ngspice(tmp_path: Path, engine: spice.Engine) -> None:
    record = spice.evaluate(*_files(tmp_path, _terminated(), TERMINATED, AUX))
    assert record["status"] == "PASS", record
    assert record["results"][0]["volts"]["AUX-"] == pytest.approx(0.5, abs=1e-6)


# ------------------------------------------------------------------------ diode orientation


def _supply(forward: bool) -> Sch:
    """VIN - D1 - VOUT - R1 - GND; reversed: D1's pins exchanged on the sheet."""
    sch = Sch()
    sch.part("D1", "TwoPin", (0, 0), ["VIN", "VOUT"] if forward else ["VOUT", "VIN"])
    sch.part("R1", "TwoPin", (20, 0), ["VOUT", "GND"], value="100")
    return sch


SUPPLY = {"D1": DIODE, "R1": _r("100")}
SUPPLY_SCENARIOS = {"ground": "GND", "required": ["on"], "scenarios": [
    _scenario("on", [_source("VIN", 5.0)], [("VOUT", 3.9, 4.6)]),
    # the audit's mistake: an ideal source on both rails hides which way the diode points
    _scenario("clamped", [_source("VIN", 5.0), _source("VOUT", 5.0)], [("VOUT", 4.9, 5.1)])]}


def test_the_diode_is_emitted_anode_then_cathode_from_the_pin_mapping(tmp_path: Path) -> None:
    forward = _deck(tmp_path, _supply(True), SUPPLY, SUPPLY_SCENARIOS, "on")
    reverse = _deck(tmp_path, _supply(False), SUPPLY, SUPPLY_SCENARIOS, "on")
    assert f"D__441 {spice.node('VIN')} {spice.node('VOUT')} D1N4148" in forward
    assert f"D__441 {spice.node('VOUT')} {spice.node('VIN')} D1N4148" in reverse


def test_a_reversed_diode_changes_the_load_voltage(tmp_path: Path, engine: spice.Engine) -> None:
    good = spice.evaluate(*_files(tmp_path, _supply(True), SUPPLY, SUPPLY_SCENARIOS), names=["on"])
    bad = spice.evaluate(*_files(tmp_path, _supply(False), SUPPLY, SUPPLY_SCENARIOS), names=["on"])
    forward, reverse = good["results"][0]["volts"]["VOUT"], bad["results"][0]["volts"]["VOUT"]
    assert good["status"] == "PASS" and bad["status"] == "FAIL"
    assert forward > 3.9 and abs(reverse) < 0.1, (forward, reverse)
    sch = read_schematic(tmp_path / "design.dchxml")  # the reversed one, written last
    models, _ = spice.load_models(tmp_path / "models.json")
    _, scenarios, _ = spice.load_scenarios(tmp_path / "scenarios.json")
    check = spice.orientation(sch, models, scenarios[0], "D1")
    assert check["status"] == "EXERCISED" and check["max_change_v"] > 3.9
    assert check["reversed"]["VOUT"] == pytest.approx(forward, abs=1e-6)
    clamped = spice.orientation(sch, models, scenarios[1], "D1")
    assert clamped["status"] == "NOT_EXERCISED"
    assert clamped["note"] == "orientation not exercised by this scenario"


# --------------------------------------------------------------- models, sources, ordering


def test_a_part_without_a_model_makes_every_scenario_incomplete(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(spice, "find_engine", lambda: pytest.fail("nothing complete to run"))
    record = spice.evaluate(*_files(tmp_path, _supply(True), {"D1": DIODE}, SUPPLY_SCENARIOS))
    assert record["status"] == "INCOMPLETE"
    assert record["models"] == {"required": ["D1", "R1"], "supplied": ["D1"], "missing": ["R1"]}
    assert all(r["status"] == "INCOMPLETE" and "R1 has no model" in r["reasons"]
               for r in record["results"])
    assert record["scenarios"]["evaluated"] == []
    assert record["kind"].startswith("screening") and "not a measurement" in record["kind"]


def test_a_diode_model_its_library_does_not_define_is_incomplete(tmp_path: Path) -> None:
    other = {**SUPPLY, "D1": {**DIODE, "value": "BAT54"}}
    with pytest.raises(spice.Incomplete, match="D1: .model BAT54 is not in its library"):
        _deck(tmp_path, _supply(True), other, SUPPLY_SCENARIOS, "on")


def test_a_library_may_not_pull_in_or_run_anything(tmp_path: Path) -> None:
    _files(tmp_path, _supply(True), SUPPLY, SUPPLY_SCENARIOS)
    for line in (".include other.lib", ".control\nshell id\n.endc"):
        (tmp_path / "d.lib").write_text(DIODE_LIB + line)
        with pytest.raises(ValueError, match="is not allowed in a model library"):
            spice.load_models(tmp_path / "models.json")


def test_no_source_is_added_to_a_rail_for_its_name(tmp_path: Path) -> None:
    # +5V has a supply flag and C1 sits across it, yet only the declared source on MID exists.
    models = {"R1": _r("10k"), "R2": _r("22k"), "C1": {"element": "C", "pins": ["1", "2"],
                                                       "value": "100n"}}
    scenarios = {"ground": "GND", "required": ["mid"],
                 "scenarios": [_scenario("mid", [_source("MID", 1.0)], [("+5V", 0.0, 1.0)])]}
    deck = _deck(tmp_path, complete_schematic(), models, scenarios, "mid")
    sources = [line for line in deck.splitlines() if line[:1] in "VIvi"]
    assert sources == [f"Vscn1 {spice.node('MID')} 0 DC 1"]
    assert "PWR" not in deck and "GND" not in deck


def test_the_deck_does_not_depend_on_input_order(tmp_path: Path) -> None:
    parts = [("D1", ["VUSB", "VOUT"]), ("D2", ["VBAT", "VOUT"]), ("R1", ["VOUT", "GND"]),
             ("R2", ["VBAT", "GND"])]
    models = {"D1": DIODE, "D2": DIODE, "R1": _r("100"), "R2": _r("10k")}
    scenario = _scenario("both", [_source("VUSB", 5.0), _source("VBAT", 3.7)],
                         [("VOUT", 0, 5), ("VBAT", 0, 5)],
                         loads=[{"net": "VOUT", "ref": "GND", "amps": 0.01},
                                {"net": "VBAT", "ref": "GND", "ohms": 1000}])
    decks = set()
    for seed in range(4):
        rng = random.Random(seed)
        sch = Sch()
        for refdes, nets in rng.sample(parts, len(parts)):
            sch.part(refdes, "TwoPin", (rng.random(), 0), nets)
        shuffled = {k: models[k] for k in rng.sample(list(models), len(models))}
        mixed = {**scenario, **{k: rng.sample(scenario[k], len(scenario[k]))
                                for k in ("sources", "loads", "probes")}}
        folder = tmp_path / str(seed)
        folder.mkdir()
        decks.add(_deck(folder, sch, shuffled, {"ground": "GND", "required": ["both"],
                                                "scenarios": [mixed]}, "both"))
    assert len(decks) == 1


# ------------------------------------------------------------------ evidence and coverage


def test_a_changed_child_sheet_invalidates_the_evidence(tmp_path: Path) -> None:
    def design(value: str) -> Sch:
        sch = _supply(True)
        sch.part("R9", "TwoPin", (0, 40), ["VOUT", "GND"], value=value, sheet=1)  # child sheet
        return sch

    models = {**SUPPLY, "R9": _r("1k")}
    files = _files(tmp_path, design("1k"), models, SUPPLY_SCENARIOS)
    record = spice.evaluate(*files, names=[])
    assert spice.stale(record) == []
    assert "R9" in record["models"]["required"] and record["sheets_in_schematic"] == ["Main", "1"]
    assert {i["role"] for i in record["inputs"]} == {"schematic", "models", "library", "scenarios"}
    design("2k").write(tmp_path)  # only the part on the child sheet changed
    assert spice.stale(record) == [f"schematic {files[0].resolve()} changed"]
    design("1k").write(tmp_path)
    (tmp_path / "d.lib").write_text(DIODE_LIB.replace("Rs=0.568", "Rs=0.6"))
    assert spice.stale(record) == [f"library {(tmp_path / 'd.lib').resolve()} changed"]


def test_zero_or_some_required_scenarios_run_is_never_pass(tmp_path: Path, monkeypatch) -> None:
    # A test double for ngspice: this proves the coverage bookkeeping, not any voltage.
    monkeypatch.setattr(spice, "find_engine", lambda: spice.Engine([], "", "stub"))
    monkeypatch.setattr(spice, "run_deck", lambda deck, engine: ("OK", {"VOUT": 4.3}, ""))
    scenarios = {"ground": "GND", "required": ["usb", "battery"], "scenarios": [
        _scenario("usb", [_source("VUSB", 5.0)], [("VOUT", 4.0, 4.6)]),
        _scenario("battery", [_source("VBAT", 3.7)], [("VOUT", 4.0, 4.6)])]}
    files = _files(tmp_path, _diode_or(), DIODE_OR, scenarios)
    assert spice.evaluate(*files, names=[])["status"] == "INCOMPLETE"
    some = spice.evaluate(*files, names=["usb"])
    assert some["status"] == "INCOMPLETE" and some["scenarios"]["not_evaluated"] == ["battery"]
    assert spice.evaluate(*files)["status"] == "PASS"
    scenarios["required"].append("both")
    files = _files(tmp_path, _diode_or(), DIODE_OR, scenarios)
    record = spice.evaluate(*files)
    assert record["status"] == "INCOMPLETE" and record["scenarios"]["undefined"] == ["both"]


def test_without_ngspice_a_scenario_is_not_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(spice.shutil, "which", lambda name: None)
    record = spice.evaluate(*_files(tmp_path, _supply(True), SUPPLY, SUPPLY_SCENARIOS))
    assert record["status"] == "NOT_RUN" and "ngspice is not on PATH" in record["engine"]


# ---------------------------------------------------------------- conditional power path


def _diode_or() -> Sch:
    """USB and battery ORed onto VOUT by D1 and D2; R1 is the load."""
    sch = Sch()
    sch.part("D1", "TwoPin", (0, 0), ["VUSB", "VOUT"])
    sch.part("D2", "TwoPin", (0, 20), ["VBAT", "VOUT"])
    sch.part("R1", "TwoPin", (20, 0), ["VOUT", "GND"], value="100")
    return sch


DIODE_OR = {"D1": DIODE, "D2": DIODE, "R1": _r("100")}
POWER_PATHS = {"ground": "GND", "required": ["usb", "battery", "both"], "scenarios": [
    _scenario("usb", [_source("VUSB", 5.0)], [("VOUT", 3.9, 4.6)]),
    _scenario("battery", [_source("VBAT", 3.7)], [("VOUT", 2.6, 3.3)]),
    _scenario("both", [_source("VUSB", 5.0), _source("VBAT", 3.7)], [("VOUT", 3.9, 4.6)])]}


def test_each_power_path_is_its_own_scenario(tmp_path: Path) -> None:
    for name, nets in (("usb", ["VUSB"]), ("battery", ["VBAT"]), ("both", ["VBAT", "VUSB"])):
        deck = _deck(tmp_path, _diode_or(), DIODE_OR, POWER_PATHS, name)
        driven = [spice.net_of(line.split()[1]) for line in deck.splitlines()
                  if line.startswith("Vscn")]
        assert driven == nets


def test_the_diode_or_is_evaluated_in_every_scenario(tmp_path: Path, engine: spice.Engine) -> None:
    files = _files(tmp_path, _diode_or(), DIODE_OR, POWER_PATHS)
    record = spice.evaluate(*files)
    volts = {r["name"]: r["volts"]["VOUT"] for r in record["results"]}
    assert record["status"] == "PASS", record
    assert record["scenarios"]["evaluated"] == ["battery", "both", "usb"]
    assert volts["both"] == pytest.approx(volts["usb"], abs=0.01)  # the higher source carries it
    assert volts["battery"] < volts["usb"] - 1.0
    sch = read_schematic(files[0])
    models, _ = spice.load_models(files[1])
    _, scenarios, _ = spice.load_scenarios(files[2])
    by_name = {s.name: s for s in scenarios}
    assert spice.orientation(sch, models, by_name["battery"], "D2")["status"] == "EXERCISED"
    assert spice.orientation(sch, models, by_name["usb"], "D2")["note"] == spice.NOT_EXERCISED
