"""S6b: a routed candidate read back against an approved proposal, and the same scenarios on the real copper."""
from __future__ import annotations

import math
import copy
import json

import pytest

import spice_design as d
from makepcb.board_gates import neck_rise_c
from makepcb.spice import classes, cli, evaluate, readback
from test_spice_classes import BOTH, EITHER, evidence, stack
from test_spice_cli import real

RHO, T = 2.0e-8, 1.378 * 0.0254e-3  # ohm m; metres of 1 oz copper


def ohm(length_mm: float, width_mm: float) -> float:
    return RHO * length_mm * 1e-3 / (width_mm * 1e-3 * T)


@pytest.fixture
def approved(tmp_path):
    real()
    out = evidence(tmp_path, "both", BOTH)[0]
    return classes.propose(out, stack(tmp_path))


def check(tmp_path, proposal, board, name="board", stack_change=None, requirements=d.REQUIREMENTS):
    path = board.write(tmp_path, f"{name}.dipxml")
    before = evaluate.sha256(path)
    report = readback.verify_route(proposal, proposal["proposal_id"], path, d.STACK | (stack_change or {}), requirements)
    assert evaluate.sha256(path) == before
    return report, {n: {c["check"]: c["verdict"] for c in r["checks"]} for n, r in report["nets"].items()}


def test_a_sound_route_passes_with_drops_equal_to_the_hand_calculation(tmp_path, approved):
    report, verdicts = check(tmp_path, approved, d.board_t(1.0))
    assert report["status"] == "PASS" and report["counts"] == {"paths_required": 5, "paths_checked": 5, "vias_on_paths": 0, "vias_checked": 0,
                                                         "nets_executed": 3, "nets_reused": 0}
    assert all(set(v.values()) == {"PASS"} for v in verdicts.values()), verdicts
    i1, i2 = (approved["nets"]["VLOAD"]["to"][p] for p in ("J2.1", "J3.1"))
    paths = {p["to"]: p for p in report["nets"]["VLOAD"]["paths"]}
    # trunk 11 mm carries both loads, then 8.73 mm to J2 and 10 + 8.73 mm to J3
    assert paths["J2.1"]["drop_v"] == pytest.approx((i1 + i2) * ohm(11, 1) + i1 * ohm(8.73, 1), rel=1e-6)
    assert paths["J3.1"]["drop_v"] == pytest.approx((i1 + i2) * ohm(11, 1) + i2 * ohm(18.73, 1), rel=1e-6)
    assert paths["J3.1"]["length_mm"] == pytest.approx(29.73) and paths["J3.1"]["layers"] == ["Top"] and paths["J3.1"]["min_width_mm"] == 1.0
    back = {p["to"]: p for p in report["nets"]["GND"]["paths"]}  # the return: J3 10 mm to the junction, then shared
    shared = ohm(8 + 30.73 + 3, 1)
    assert back["J3.2"]["drop_v"] == pytest.approx(i2 * ohm(3.73 + 10, 1) + (i1 + i2) * shared, rel=1e-6)
    assert report["nets"]["VLOAD"]["differences"] == ["the board file holds no net class for this net"]


def test_narrow_runs_with_wide_copper_between_them_are_judged_one_by_one():
    e = lambda a, b: frozenset((a, b))  # noqa: E731
    assert sorted(map(len, readback._runs({e(1, 2): 0, e(3, 4): 0, e(4, 5): 0}, []))) == [1, 2]
    assert len(readback._runs({e(1, 2): 0, e(3, 4): 0}, [e(2, 3)])) == 1  # a pad between two necks cools nothing
    # one width: the same figure as the width gate's neck
    assert readback._run_rise_c(2.9 * ohm(4, 0.6)) == pytest.approx(neck_rise_c(2.9, 0.6, 4, 1.0, 2), rel=1e-6)


def test_seeded_route_violations_are_caught(tmp_path, approved):
    _r, thin = check(tmp_path, approved, d.board_t(0.15), "thin")  # passed the intent, fails on the copper
    assert thin["VLOAD"]["width"] == "FAIL" and thin["VLOAD"]["drop"] == "FAIL" and thin["VLOAD"]["routed"] == "PASS"
    report, short = check(tmp_path, approved, d.board_t(1.0, neck=(0.2, 1.0)), "short_neck")
    assert short["VLOAD"]["width"] == "PASS" and "short neck accepted" in report["nets"]["VLOAD"]["checks"][1]["detail"]
    _r, long = check(tmp_path, approved, d.board_t(1.0, neck=(0.2, 7.5)), "long_neck")
    assert long["VLOAD"]["width"] == "FAIL"
    _r, open_ = check(tmp_path, approved, d.board_t(1.0, ground="no_via"), "no_via")  # a layer change with no barrel
    assert open_["GND"] == {"routed": "FAIL"}
    report, no_data = check(tmp_path, approved, d.board_t(1.0, ground="via"), "via")
    assert no_data["GND"]["via"] == "not_evaluated" and report["status"] == "not_evaluated"  # a hole alone proves nothing
    plated = {"via": {"finished_drill_mm": 0.3, "plating_um_min": 18, "board_thickness_mm": 1.6}}
    report, small = check(tmp_path, approved, d.board_t(1.0, ground="via"), "via2", plated)
    assert small["GND"]["via"] == "FAIL" and report["counts"]["vias_checked"] == 1  # 0.0180 mm2 of barrel for 0.87 A
    _r, big = check(tmp_path, approved, d.board_t(1.0, ground="via"), "via3",
                    {"via": {"finished_drill_mm": 1.0, "plating_um_min": 25, "board_thickness_mm": 1.6}})
    assert big["GND"]["via"] == "PASS"
    thin_inner = copy.deepcopy(d.STACK["layers"])
    thin_inner[0]["copper_oz_min"] = 0.25  # the same drawing on thinner copper
    _r, quarter = check(tmp_path, approved, d.board_t(1.0), "quarter", {"layers": thin_inner})
    assert quarter["VLOAD"]["width"] == "FAIL"
    _r, unknown = check(tmp_path, approved, d.board_t(1.0), "layer", {"layers": [d.STACK["layers"][0]]})
    assert unknown["GND"]["width"] == "not_evaluated"  # Bottom is not in the profile: not 1 oz by assumption
    _r, no_budget = check(tmp_path, approved, d.board_t(1.0), "budget", requirements={})
    assert no_budget["VLOAD"]["drop"] == "not_evaluated"
    gone = d.board_t(1.0)
    gone.nets["VLOAD"].pop()  # the branch to J3 was never routed
    _r, part = check(tmp_path, approved, gone, "unrouted")
    assert part["VLOAD"] == {"routed": "FAIL"}
    poured = d.board_t(1.0, ground="no_via")
    poured.pour(1)
    _r, plane = check(tmp_path, approved, poured, "plane")
    assert plane["GND"] == {"routed": "not_evaluated"}  # maybe through the plane: not modelled, so not passed


def test_only_the_approved_proposal_is_verified(tmp_path, approved):
    path = d.board_t().write(tmp_path)
    with pytest.raises(ValueError):
        readback.verify_route(approved, "0" * 16, path, d.STACK)
    conflict = copy.deepcopy(approved) | {"status": "conflict"}
    with pytest.raises(ValueError):
        readback.verify_route(conflict, conflict["proposal_id"], path, d.STACK)
    (tmp_path / "p.json").write_text(json.dumps(approved))
    (tmp_path / "s.json").write_text(json.dumps(d.STACK))
    (tmp_path / "r.json").write_text(json.dumps(d.REQUIREMENTS))
    args = ["verify-route", str(tmp_path / "p.json"), str(path), "--stack", str(tmp_path / "s.json"), "--requirements", str(tmp_path / "r.json")]
    with pytest.raises(SystemExit):
        cli.main([*args, "--approve", "not-the-id", "--out", str(tmp_path / "x.json")])
    assert cli.main([*args, "--approve", approved["proposal_id"], "--out", str(tmp_path / "ok.json")]) == 0
    assert json.loads((tmp_path / "ok.json").read_text())["schema"] == "makepcb.route-readback.v1"


def test_real_scenarios_on_the_extracted_copper_fail_the_original_band_on_a_thin_route(tmp_path, approved):
    at_load = {"probe": "V(/Main/J3.1)", "unit": "V", "measure": "dc", "min": 4.95, "max": 5.0}  # the load's own requirement
    scenario = d.scenario_t("both_on", [d.LOAD_U1, d.LOAD_U2])
    scenario["required"].append(at_load)
    folder = tmp_path / "in"
    folder.mkdir()
    design = d.schematic(d.PARTS_T).write(folder)
    (folder / "scenarios.json").write_text(json.dumps({"schema": evaluate.SCHEMA, "scenarios": [scenario]}))
    (folder / "models.json").write_text(json.dumps(d.models_t()))
    args = ["run", str(design), "--scenarios", str(folder / "scenarios.json"), "--models", str(folder / "models.json")]
    assert cli.main([*args, "--out", str(tmp_path / "ideal")]) == 0  # on ideal nets the pad sees the net voltage
    measured = {}
    for name, width in (("wide", 1.0), ("thin", 0.15)):
        report, _v = check(tmp_path, approved, d.board_t(width), name)
        (tmp_path / f"{name}.json").write_text(json.dumps(report))
        code = cli.main([*args, "--interconnect", str(tmp_path / f"{name}.json"), "--out", str(tmp_path / f"ev_{name}")])
        doc = json.loads((tmp_path / f"ev_{name}" / "evidence.json").read_text())
        row = next(r for r in doc["scenarios"][0]["rows"] if r["check"] == "band:V(/Main/J3.1)@dc")
        measured[name] = (code, row["verdict"], row["measured"], report)
        assert doc["interconnect"] == "extracted from a routed board" and doc["scenarios"][0]["rows"][-1]["verdict"] == "PASS"  # ngspice agrees
    assert measured["wide"][:2] == (0, "PASS") and measured["thin"][:2] == (1, "FAIL")
    # the readback's figure uses the currents of the ideal run, so it bounds the simulated drop from above: on the
    # real copper the resistive loads see less voltage and draw a little less
    for name in ("wide", "thin"):
        _c, _v, volts, report = measured[name]
        by_readback = max(p["drop_v"] for p in report["nets"]["VLOAD"]["paths"]) + report["nets"]["VIN"]["paths"][0]["drop_v"]
        ideal = json.loads((tmp_path / "ideal" / "evidence.json").read_text())["scenarios"][0]["rows"][0]["measured"]
        assert 0.9 * by_readback <= ideal - volts <= by_readback, (name, ideal - volts, by_readback)


def test_real_exclusive_loads_do_not_add_on_the_shared_trunk(tmp_path):
    real()
    either = classes.propose(evidence(tmp_path, "either", EITHER)[0], stack(tmp_path))
    report, _v = check(tmp_path, either, d.board_t(1.0))
    i2 = either["nets"]["VLOAD"]["to"]["J3.1"]
    path = next(p for p in report["nets"]["VLOAD"]["paths"] if p["to"] == "J3.1")
    assert path["drop_v"] == pytest.approx(i2 * ohm(11 + 18.73, 1), rel=1e-6)  # only U2's own current on the trunk


def mutate(name, approved, tmp_path):
    """(proposal, board, stack change, requirements, nets that must be judged again) for one change."""
    board, change, need, redo = d.board_t(1.0), None, copy.deepcopy(d.REQUIREMENTS), set()
    if name == "one_net_copper":  # only VLOAD's trunk gets a neck
        board, redo = d.board_t(1.0, neck=(0.2, 7.5)), {"VLOAD"}
    elif name == "return_via":
        board, redo = d.board_t(1.0, ground="via"), {"GND"}
    elif name == "unrelated_net":  # another net's copper appears on the board
        board.comp("R7", "Chip", (8, 20), {1: "SIG_A", 2: "SIG_B"})
        board.trace("SIG_A", [(7, 20), (3, 20, 0, 0.2)])
    elif name == "stack":  # a global input: everything again
        change, redo = {"temperature_rise_c": 20.0}, {"VIN", "VLOAD", "GND"}
    elif name == "one_budget":
        need["GND"]["max_drop_v"] = 0.01
        redo = {"GND"}
    elif name == "same_class_name_other_demand":  # the net keeps its name; its demand does not
        approved = copy.deepcopy(approved)
        approved["nets"]["VIN"]["per_scenario"]["both_on"]["to"]["F1.1"] *= 2
        approved["proposal_id"] = "another-proposal"  # a changed proposal is another proposal
        redo = {"VIN"}
    return approved, board, change, need, redo


@pytest.mark.parametrize("name", ["one_net_copper", "return_via", "unrelated_net", "stack", "one_budget",
                                  "same_class_name_other_demand", "nothing"])
def test_incremental_readback_equals_the_full_one(tmp_path, approved, name):
    base, _v = check(tmp_path, approved, d.board_t(1.0), "base")
    proposal, board, change, need, redo = mutate(name, approved, tmp_path)
    path = board.write(tmp_path, "next.dipxml")
    stack_now = d.STACK | (change or {})
    full = readback.verify_route(proposal, proposal["proposal_id"], path, stack_now, need)
    eco = readback.verify_route(proposal, proposal["proposal_id"], path, stack_now, need, base)
    assert {n for n, r in eco["nets"].items() if r["execution"] == "executed"} == redo  # nothing affected is skipped
    assert eco["counts"]["nets_reused"] == 3 - len(redo) and full["counts"]["nets_reused"] == 0
    strip = lambda r: {n: {k: v for k, v in x.items() if k not in ("execution", "first_report")} for n, x in r["nets"].items()}
    assert strip(eco) == strip(full) and eco["status"] == full["status"]
    assert {k: v for k, v in eco["counts"].items() if not k.startswith("nets_")} == {k: v for k, v in full["counts"].items() if not k.startswith("nets_")}
    for net, r in eco["nets"].items():
        assert (r["first_report"] == base["report_id"]) == (net not in redo)  # a carried-over net says where it was judged


def test_real_copper_change_reruns_only_the_scenarios_that_see_it(tmp_path, approved):
    scenarios = [d.scenario_t("both_on", [d.LOAD_U1, d.LOAD_U2]), d.SCENARIO_B]
    folder = tmp_path / "in"
    folder.mkdir()
    design = d.schematic(d.PARTS_T + d.PARTS_B).write(folder)
    (folder / "scenarios.json").write_text(json.dumps({"schema": evaluate.SCHEMA, "scenarios": scenarios}))
    both = d.models_t()
    both["instances"] |= {k: v for k, v in d.models_ab()["instances"].items() if k in ("/Aux/J3", "/Aux/R5", "/Aux/R6")}
    (folder / "models.json").write_text(json.dumps(both))
    args = ["run", str(design), "--scenarios", str(folder / "scenarios.json"), "--models", str(folder / "models.json")]
    for name, board in (("a", d.board_t(1.0)), ("b", d.board_t(1.0, neck=(0.2, 7.5)))):
        (tmp_path / f"{name}.json").write_text(json.dumps(check(tmp_path, approved, board, name)[0]))
    assert cli.main([*args, "--interconnect", str(tmp_path / "a.json"), "--out", str(tmp_path / "ev_a")]) == 0
    cli.main([*args, "--interconnect", str(tmp_path / "b.json"), "--baseline", str(tmp_path / "ev_a"), "--out", str(tmp_path / "ev_b")])
    doc = json.loads((tmp_path / "ev_b" / "evidence.json").read_text())
    assert {s["id"]: s["execution"] for s in doc["scenarios"]} == {"both_on": "executed", d.SCENARIO_B["id"]: "cached"}


TABLE = {"clearance": {"source": "synthetic test table, not a standard", "table": [{"up_to_v": 15.0, "mm": 0.3}, {"up_to_v": 50.0, "mm": 0.6}]}}


def test_clearance_comes_from_the_voltage_table_and_is_measured_on_the_route(tmp_path):
    real()
    out = evidence(tmp_path, "both", BOTH)[0]
    path = tmp_path / "stack_c.json"
    path.write_text(json.dumps(d.STACK | TABLE))
    proposal = classes.propose(out, path)
    assert proposal["status"] == "proposed" and {e["clearance_mm"] for e in proposal["nets"].values()} == {0.3}
    assert not any(u.startswith("clearance") for e in proposal["nets"].values() for u in e["unresolved"])
    low = tmp_path / "stack_low.json"
    low.write_text(json.dumps(d.STACK | {"clearance": {"table": [{"up_to_v": 3.0, "mm": 0.1}]}}))
    assert classes.propose(out, low)["status"] == "conflict"  # 5 V is above the table: no clearance is invented

    def run(board, name, baseline=None):
        return readback.verify_route(proposal, proposal["proposal_id"], board.write(tmp_path, f"{name}.dipxml"), d.STACK | TABLE,
                                     d.REQUIREMENTS, baseline)

    base = run(d.board_t(1.0), "clear")
    assert base["status"] == "PASS" and all(c["verdict"] == "PASS" for r in base["nets"].values() for c in r["checks"] if c["check"] == "clearance")
    crowded = d.board_t(1.0)  # a foreign trace 0.2 mm from the edge of the 1 mm VLOAD trunk
    crowded.comp("R7", "Chip", (14, 14), {1: "SIG_A", 2: "SIG_B"})
    crowded.trace("SIG_A", [(13.2, 14), (13.2, 10.8, 0, 0.2), (17, 10.8, 0, 0.2)])
    full, eco = run(crowded, "crowded"), run(crowded, "crowded2", base)
    verdict = {n: {c["check"]: c["verdict"] for c in r["checks"]}["clearance"] for n, r in full["nets"].items()}
    assert verdict == {"GND": "PASS", "VIN": "PASS", "VLOAD": "FAIL"} and full["status"] == "FAIL"
    assert {n for n, r in eco["nets"].items() if r["execution"] == "executed"} == {"VLOAD"}  # the neighbour came close
    assert eco["nets"]["VLOAD"]["checks"] == full["nets"]["VLOAD"]["checks"]


def plane_board(fill=True):
    """The T board with its return on a bottom pour instead of traces."""
    from makepcb.synthetic import Pcb
    pcb = Pcb((40.0, 25.0))
    pcb.comp("J1", "Header", (3, 5), {1: "VIN", 2: "GND"})
    pcb.comp("F1", "Chip", (8, 10), {1: "VIN", 2: "VLOAD"})
    pcb.comp("J2", "Header", (30, 10), {1: "VLOAD", 2: "GND"})
    pcb.comp("J3", "Header", (30, 20), {1: "VLOAD", 2: "GND"})
    pcb.trace("VIN", [(1.73, 5), (1.73, 10, 0, 1.0), (7, 10, 0, 1.0)])
    pcb.trace("VLOAD", [(9, 10), (20, 10, 0, 1.0), (28.73, 10, 0, 1.0)])
    pcb.trace("VLOAD", [(20, 10), (20, 20, 0, 1.0), (28.73, 20, 0, 1.0)])
    pcb.pour(1, net="GND", fill=([(1.0, 1.0, 39.0, 24.0, 0)], []) if fill else None)
    return pcb


def test_a_return_through_poured_copper_is_solved_on_its_mesh(tmp_path, approved, monkeypatch):
    budget = d.REQUIREMENTS | {"GND": {"max_drop_v": 1.0}}
    report, verdicts = check(tmp_path, approved, plane_board(), "plane", requirements=budget)
    assert verdicts["GND"] == {"routed": "PASS", "width": "PASS", "via": "PASS", "drop": "PASS"}
    sheet = readback.COPPER_RESISTIVITY_OHM_M / (1.0 * readback.MIL_PER_OZ * readback.MM_PER_MIL * 1e-3)  # one square, 1 oz
    gnd = report["nets"]["GND"]
    amps = sum(max(per["from"].get(p, 0.0) for per in approved["nets"]["GND"]["per_scenario"].values()) for p in ("J2.2", "J3.2"))
    for path in gnd["paths"]:
        leaf = path["to"] if path["from"] == "J1.2" else path["from"]
        far = {"J2.2": (27.0, 5.0), "J3.2": (27.0, 15.0)}[leaf]
        assert sheet * math.hypot(*far) / 23.0 < path["ohms"] <= sheet * (sum(far) / 0.5 + 6)  # the one-cell strip
        # spread over the plane the drop is far under the strip's, and over what the whole plane would drop end to end
        assert 0.2 * sheet * amps * 27.0 / 23.0 < path["drop_v"] < 0.5 * gnd["drop_bound_v"][leaf], (path, gnd["drop_bound_v"])
    tight, v = check(tmp_path, approved, plane_board(), "tight", requirements=d.REQUIREMENTS | {"GND": {"max_drop_v": 0.0001}})
    assert v["GND"]["drop"] == "FAIL"  # a solved drop over the budget is a failure
    _r, v = check(tmp_path, approved, plane_board(fill=False), "unfilled")
    assert v["GND"] == {"routed": "not_evaluated"}  # no poured copper in the file: nothing is assumed
    monkeypatch.setattr(readback, "_solve", lambda *a: None)  # without numpy only the strip bound is known
    bound, v = check(tmp_path, approved, plane_board(), "bound", requirements=d.REQUIREMENTS | {"GND": {"max_drop_v": 0.0001}})
    assert v["GND"]["drop"] == "not_evaluated" and "upper bound" in next(c["detail"] for c in bound["nets"]["GND"]["checks"] if c["check"] == "drop")


def test_the_mesh_solve_equals_a_strip_of_copper_by_hand():
    """A 1 x 10 chain of 1 ohm resistors beside a second equal chain, tied at both ends: 5 ohm, half the current each."""
    edges: dict = {}

    def join(a, b, ohms):
        edges.setdefault(a, []).append((b, ohms, {}))
        edges.setdefault(b, []).append((a, ohms, {}))
    for row in "ab":
        for i in range(10):
            join((row, i), (row, i + 1), 1.0)
    for i in (0, 10):
        join(("a", i), ("b", i), 0.0)
    volts = readback._solve(edges, ("a", 0), {("b", 10): 2.0})
    assert volts[("a", 10)] == pytest.approx(10.0, rel=1e-6) and volts[("b", 5)] == pytest.approx(5.0, rel=1e-6)


def test_poured_copper_of_another_net_counts_for_clearance(tmp_path):
    real()
    out = evidence(tmp_path, "both", BOTH)[0]
    path = tmp_path / "stack_c.json"
    path.write_text(json.dumps(d.STACK | TABLE))
    proposal = classes.propose(out, path)
    board = d.board_t(1.0)
    board.comp("R7", "Chip", (14, 14), {1: "SIG_A", 2: "SIG_B"})
    board.pour(0, net="SIG_A", fill=([(11.0, 10.6, 18.0, 12.0, 0)], []), box=(11.0, 10.6, 18.0, 12.0))  # 0.1 mm from the trunk
    report = readback.verify_route(proposal, proposal["proposal_id"], board.write(tmp_path, "poured.dipxml"), d.STACK | TABLE, d.REQUIREMENTS)
    found = {n: next(c for c in r["checks"] if c["check"] == "clearance") for n, r in report["nets"].items()}
    assert found["VLOAD"]["verdict"] == "FAIL" and "pour" in found["VLOAD"]["detail"] and found["VIN"]["verdict"] == "PASS"


def test_a_branch_that_leaves_the_middle_of_a_trace_is_a_junction(tmp_path, approved):
    """The T board with J3's branch tapped 5 mm before the trunk's own corner point: same copper, no shared endpoint."""
    from makepcb.synthetic import Pcb
    pcb = Pcb((40.0, 25.0))
    pcb.comp("J1", "Header", (3, 5), {1: "VIN", 2: "GND"})
    pcb.comp("F1", "Chip", (8, 10), {1: "VIN", 2: "VLOAD"})
    pcb.comp("J2", "Header", (30, 10), {1: "VLOAD", 2: "GND"})
    pcb.comp("J3", "Header", (30, 20), {1: "VLOAD", 2: "GND"})
    pcb.trace("VIN", [(1.73, 5), (1.73, 10, 0, 1.0), (7, 10, 0, 1.0)])
    pcb.trace("VLOAD", [(9, 10), (28.73, 10, 0, 1.0)])  # one segment, no point at x = 20
    pcb.trace("VLOAD", [(20, 10.3), (20, 20, 0, 1.0), (28.73, 20, 0, 1.0)])  # starts inside the trunk's copper
    pcb.trace("GND", [(31.27, 10), (35, 10, 1, 1.0), (35, 2, 1, 1.0), (4.27, 2, 1, 1.0), (4.27, 5, 1, 1.0)])
    pcb.trace("GND", [(31.27, 20), (35, 20, 1, 1.0), (35, 6, 1, 1.0)])  # ends on the middle of the other return
    report, verdicts = check(tmp_path, approved, pcb, "tee")
    plain, _v = check(tmp_path, approved, d.board_t(1.0), "plain")
    assert report["status"] == "PASS" and all(set(v.values()) == {"PASS"} for v in verdicts.values()), verdicts
    drops = lambda r: {(q["from"], q["to"]): q["drop_v"] for q in r["nets"]["VLOAD"]["paths"]}
    for key, value in drops(plain).items():  # the same copper: the same drops, the 0.3 mm stub aside
        assert drops(report)[key] == pytest.approx(value, rel=0.03)


def test_two_traces_of_a_net_that_cross_mid_run_are_joined(tmp_path, approved):
    from makepcb.synthetic import Pcb
    pcb = Pcb((40.0, 25.0))
    pcb.comp("J1", "Header", (3, 5), {1: "VIN", 2: "GND"})
    pcb.comp("F1", "Chip", (8, 10), {1: "VIN", 2: "VLOAD"})
    pcb.comp("J2", "Header", (30, 10), {1: "VLOAD", 2: "GND"})
    pcb.comp("J3", "Header", (30, 20), {1: "VLOAD", 2: "GND"})
    pcb.trace("VIN", [(1.73, 5), (1.73, 10, 0, 1.0), (7, 10, 0, 1.0)])
    pcb.trace("VLOAD", [(9, 10), (28.73, 10, 0, 1.0)])
    pcb.trace("VLOAD", [(20, 8), (20, 20, 0, 1.0), (28.73, 20, 0, 1.0)])  # crosses the trunk at (20, 10), 2 mm stub above
    pcb.trace("GND", [(31.27, 10), (35, 10, 1, 1.0), (35, 2, 1, 1.0), (4.27, 2, 1, 1.0), (4.27, 5, 1, 1.0)])
    pcb.trace("GND", [(31.27, 20), (35, 20, 1, 1.0), (35, 10, 1, 1.0)])
    report, verdicts = check(tmp_path, approved, pcb, "cross")
    plain, _v = check(tmp_path, approved, d.board_t(1.0), "plain")
    assert report["status"] == "PASS", verdicts
    drops = lambda r: {(q["from"], q["to"]): q["drop_v"] for q in r["nets"]["VLOAD"]["paths"]}
    assert drops(report) == pytest.approx(drops(plain), rel=1e-6)  # the same copper carries the same current
