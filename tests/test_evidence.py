"""The evidence envelope refuses every missing, weakened or broken piece of evidence on its own."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from makepcb import evidence
from easyeda_conv.board_reader import read_board
from makepcb.evidence import Check, Evidence, envelope, rule_deck, verified, verify
from makepcb.iteration import Plan, Snapshot
from makepcb.model import GateResult
from makepcb.synthetic import base_board

BOX = (8, 9, 14, 11)  # the SIG gap between R1.2 and R2.1
# Route checks with no honest object count of their own: what they should look at is what they find.
UNCOVERED = {"PCB-CLEARANCE", "PCB-FABLIMITS", "PCB-VIAS", "PCB-THERMAL", "PCB-WIDTH"}


def _plan(tmp_path, *, reverse=False):
    paths = []
    for signal in (False, True):
        folder = tmp_path / ("routed" if signal else "open")
        folder.mkdir()
        paths.append(base_board(signal=signal).write(folder))
    if reverse:
        paths.reverse()
    before, after = (Snapshot(read_board(p)) for p in paths)
    return Plan(before, after, [{"op": "route", "net": "SIG"}]), paths[1]


@pytest.fixture
def clean(tmp_path):
    deck = tmp_path / "board.kicad_dru"
    deck.write_text("(rules (version 1))\n")
    plan, output = _plan(tmp_path)
    ev = envelope(plan, "candidate", rule_deck([deck]), nets=["SIG"], box=BOX, output=output,
                  required=["PCB-UNROUTED"])
    # The shape native_drc.run() returns: a GateResult under the original rule deck.
    ev.native_drc = GateResult("NATIVE-DRC", "native", numbers={
        "rules_sha256": {".kicad_dru": ev.rules_before[str(deck)]}, "violations": {}}).close().to_dict()
    return ev, deck


def test_clean_envelope_from_a_real_plan_verifies_and_roundtrips(clean):
    ev, _ = clean
    assert verify(ev) == []
    assert verified(ev).outcome == "verified"
    # The GND plane joins its pads on both sides; SIG is joined only after the route.
    assert ev.partition_before["SIG"] == [["R1 pad 2"], ["R2 pad 1"]]
    assert ev.partition_after["SIG"] == [["R1 pad 2", "R2 pad 1"]]
    unrouted = next(c for c in ev.checks if c.id == "PCB-UNROUTED")
    assert unrouted.state == "PASS" and unrouted.evaluated == unrouted.required > 0
    assert Evidence.from_json(ev.to_json()) == ev


def test_unreported_coverage_of_the_other_gates_is_refused_not_guessed(tmp_path):
    plan, output = _plan(tmp_path)
    ev = envelope(plan, "candidate", {}, nets=["SIG"], box=BOX, output=output)
    failures = verify(ev)
    assert failures and not any("PCB-UNROUTED" in f for f in failures)
    assert {c.id for c in ev.checks if c.evaluated is None} == UNCOVERED | {"PCB-REFPLANE"}   # no pair to judge


@pytest.mark.parametrize("name", ["input_sha256", "candidate_sha256", "output_sha256",
                                  "untouched_before", "untouched_after"])
def test_each_missing_hash_is_refused(clean, name):
    ev, _ = clean
    assert verify(replace(ev, **{name: None})) == [f"{name} missing"] + (
        ["copper or policy outside the allowed edit scope changed"] if name.startswith("untouched") else [])


def test_missing_rule_file_hash_is_refused(clean):
    ev, deck = clean
    bad = deepcopy(ev)
    bad.rules_before[str(deck)] = bad.rules_after[str(deck)] = None
    assert "rule deck hash missing" in verify(bad)


def test_a_rule_deck_changed_after_planning_is_refused(tmp_path):
    deck = tmp_path / "board.kicad_dru"
    deck.write_text("(rules (version 1) (rule w (constraint track_width (min 0.35mm))))\n")
    before = rule_deck([deck])
    deck.write_text("(rules (version 1) (rule w (constraint track_width (min 0.127mm))))\n")  # weakened
    plan, output = _plan(tmp_path)
    ev = envelope(plan, "candidate", before, nets=["SIG"], box=BOX, output=output, required=["PCB-UNROUTED"])
    assert verify(ev) == [f"rule deck changed: {deck}"]


def test_copper_outside_the_allowed_scope_is_refused(tmp_path):
    plan, output = _plan(tmp_path)
    ev = envelope(plan, "candidate", {}, nets=["GND"], output=output, required=["PCB-UNROUTED"])
    assert verify(ev) == ["copper or policy outside the allowed edit scope changed"]


def test_a_lost_connection_is_refused(tmp_path):
    plan, output = _plan(tmp_path, reverse=True)  # the SIG trace is ripped up
    ev = envelope(plan, "candidate", {}, nets=["SIG"], box=BOX, output=output, required=[])
    failures = verify(ev)
    assert "SIG: R1 pad 2, R2 pad 1 no longer joined" in failures


def test_a_pad_missing_after_counts_as_lost(clean):
    ev, _ = clean
    assert verify(replace(ev, partition_after={**ev.partition_after, "SIG": [["R1 pad 2"]]})) == [
        "SIG: R2 pad 1 no longer joined"]


@pytest.mark.parametrize("check, message", [
    (None, "PCB-UNROUTED: required check absent"),
    (Check("PCB-UNROUTED", "NOT_RUN", "no fill", 1, 1), "PCB-UNROUTED: NOT_RUN no fill"),
    (Check("PCB-UNROUTED", "FAIL", "", 1, 1), "PCB-UNROUTED: FAIL"),
    (Check("PCB-UNROUTED", "PASS", "", 0, 0), "PCB-UNROUTED: PASS on zero or unreported evaluated objects"),
    (Check("PCB-UNROUTED", "PASS", "", None, 1), "PCB-UNROUTED: PASS on zero or unreported evaluated objects"),
    (Check("PCB-UNROUTED", "PASS", "", 1, 2), "PCB-UNROUTED: coverage 1/2"),
    (Check("PCB-UNROUTED", "PASS", "", 1, None), "PCB-UNROUTED: coverage 1/None"),
])
def test_only_a_covered_pass_counts(clean, check, message):
    ev, _ = clean
    others = [c for c in ev.checks if c.id != "PCB-UNROUTED"]
    assert verify(replace(ev, checks=others + ([check] if check else []))) == [message]


def test_no_required_checks_is_refused(clean):
    ev, _ = clean
    assert verify(replace(ev, required_checks=[])) == ["no required checks"]


def test_unknown_schema_is_refused(clean):
    ev, _ = clean
    assert verify(replace(ev, schema="makepcb.evidence.v0")) == ["unknown evidence schema 'makepcb.evidence.v0'"]


@pytest.mark.parametrize("outcome", ["partial", "generated", "rejected", "timeout"])
def test_only_a_candidate_can_become_verified(clean, outcome):
    ev, _ = clean
    assert verify(replace(ev, outcome=outcome)) == [f"outcome {outcome!r} cannot be verified"]
    with pytest.raises(ValueError, match="cannot be verified"):
        verified(replace(ev, outcome=outcome))


def test_verified_cannot_be_declared_and_a_rejected_plan_stays_rejected(tmp_path):
    plan, output = _plan(tmp_path)
    with pytest.raises(ValueError, match="earned"):
        envelope(plan, "verified", {})
    rejected = Plan(plan.before, plan.before, [], {"rejected": True, "issues": []})
    assert envelope(rejected, "candidate", {}).outcome == "rejected"


def test_native_drc_on_other_rules_failing_or_not_run_is_refused(clean):
    ev, _ = clean
    other = dict(ev.native_drc, numbers={"rules_sha256": {".kicad_dru": "0" * 64}})
    assert verify(replace(ev, native_drc=other)) == ["native DRC did not run on the original rule deck"]
    assert verify(replace(ev, native_drc=dict(ev.native_drc, status="FAIL"))) == ["native DRC FAIL"]
    absent = dict(ev.native_drc, status="NOT_RUN", note="kicad-cli not on PATH")
    assert verify(replace(ev, native_drc=absent)) == ["native DRC NOT_RUN kicad-cli not on PATH"]


def test_from_json_rejects_a_foreign_document():
    with pytest.raises(ValueError, match="not an evidence envelope"):
        Evidence.from_json('{"schema": "makepcb.evidence.v1"}')


def test_untouched_digest_ignores_scope_copper_only(tmp_path):
    folder = tmp_path / "b"
    folder.mkdir()
    board = read_board(base_board().write(folder))
    assert evidence.untouched_digest(board, ["SIG"], BOX) != evidence.untouched_digest(board, [], None)
    assert evidence.untouched_digest(board, ["SIG"], (0, 0, 1, 1)) == evidence.untouched_digest(board, [], None)


def test_a_via_in_scope_is_editable_with_its_drill(tmp_path):
    boards = []
    for via in (False, True):
        folder = tmp_path / str(via)
        folder.mkdir()
        pcb = base_board()
        if via:
            pcb.via("SIG", (11, 10))
        boards.append(read_board(pcb.write(folder)))
    assert evidence.untouched_digest(boards[0], ["SIG"], BOX) == evidence.untouched_digest(boards[1], ["SIG"], BOX)
    assert evidence.untouched_digest(boards[0], [], BOX) != evidence.untouched_digest(boards[1], [], BOX)


def test_rule_deck_option_writes_the_envelope_beside_the_plan(tmp_path):
    from makepcb import router

    board = base_board(signal=False).write(tmp_path)
    deck = tmp_path / "board.kicad_dru"
    deck.write_text("(rules (version 1))\n")
    out = tmp_path / "route.json"
    args = [str(board), "--out", str(out), "--box", ",".join(map(str, BOX))]
    assert router.main(args) == 0 and not (tmp_path / "route.json.evidence.json").exists()
    assert router.main([*args, "--rule-deck", str(deck)]) == 0
    ev = Evidence.from_json((tmp_path / "route.json.evidence.json").read_text())
    assert ev.rules_before[str(deck)] == ev.rules_after[str(deck)] == rule_deck([deck])[str(deck)]
    assert ev.outcome == "candidate" and ev.candidate_sha256 == json.loads(out.read_text())["proposal_sha256"]
    assert ev.untouched_before == ev.untouched_after and ev.output_sha256 is None   # no --candidate written
    assert ev.partition_after["SIG"] == [["R1 pad 2", "R2 pad 1"]]


def test_the_route_gates_report_their_coverage_and_the_envelope_reads_it(clean):
    ev, _ = clean
    covered = ["PCB-UNROUTED", "PCB-STUB", "PCB-VIAINPAD"]
    assert verify(replace(ev, required_checks=covered)) == []
    by_id = {c.id: c for c in ev.checks}
    assert all(by_id[g].evaluated == by_id[g].required > 0 for g in covered)
    # the file's LaySizes name Top alone: the 3 Bottom segments are held to no MinTrace
    assert verify(replace(ev, required_checks=["PCB-FAB"])) == ["PCB-FAB: coverage 11/14"]
    # the default list (every route check): refused for the uncovered gates and those with nothing to look at
    refused = verify(replace(ev, required_checks=[c.id for c in ev.checks]))
    assert {f.split(":")[0] for f in refused} == UNCOVERED | {"PCB-FAB", "PCB-DIFFPAIR", "PCB-REFPLANE"}
    # one gate's coverage gone: refused again
    gone = [replace(c, evaluated=None) if c.id == "PCB-STUB" else c for c in ev.checks]
    assert verify(replace(ev, checks=gone, required_checks=covered)) == [
        "PCB-STUB: PASS on zero or unreported evaluated objects"]
