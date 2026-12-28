"""Placement candidates: immutable constraints, the legalizer and the features, one way for every proposer."""

from __future__ import annotations

import copy
import math
from pathlib import Path

import pytest

from easyeda_conv.board_reader import Board, read_board
from makepcb.place_candidates import Constraints, features, legalize, summarize
from makepcb.placement import centre, courtyard
from makepcb.synthetic import Pcb


def read(pcb: Pcb, tmp_path: Path) -> Board:
    return read_board(pcb.write(tmp_path))


def place(x: float, y: float, rotation: float = 0.0, side: str = "Top") -> dict:
    return {"x": x, "y": y, "rotation": rotation, "side": side}


def pads(board: Board, ref: str) -> list:
    return [p for p in board.pads if p.owner == ref and not p.via]


def apart(a: tuple, b: tuple) -> bool:
    return a[0] >= b[2] or b[0] >= a[2] or a[1] >= b[3] or b[1] >= a[3]


def two_parts(tmp_path: Path) -> Board:
    pcb = Pcb()
    pcb.comp("J1", "Header", (5, 10), {1: "A", 2: "B"}, silk=None)
    pcb.comp("C1", "Chip", (14, 14), {1: "A", 2: "C"}, silk=None)
    return read(pcb, tmp_path)


def test_a_candidate_that_moves_a_fixed_connector_is_rejected_naming_it(tmp_path: Path) -> None:
    board = two_parts(tmp_path)
    cons = Constraints(fixed=frozenset({"J1"}))
    report = legalize(board, {"J1": place(6, 10), "C1": place(14, 15)}, cons)
    assert report.status == "rejected" and report.candidate is None
    assert len(report.reasons) == 1 and report.reasons[0].startswith("J1: fixed")
    assert legalize(board, {"J1": place(5, 10), "C1": place(14, 15)}, cons).status == "legal"   # where it stands


def test_a_candidate_that_moves_a_part_outside_the_eco_scope_is_rejected(tmp_path: Path) -> None:
    board = two_parts(tmp_path)
    report = legalize(board, {"J1": place(5, 12)}, Constraints(scope=frozenset({"C1"})))
    assert report.track == "ECO" and report.status == "rejected"
    assert report.reasons == ["J1: outside the ECO scope, the candidate moved 2.000 mm, turned 0 degrees"]


def test_overlapping_parts_are_legalized_fixed_parts_stay_and_the_move_is_reported(tmp_path: Path) -> None:
    board = two_parts(tmp_path)
    raw = {"C1": place(5.5, 10)}                                  # right on the fixed header
    report = legalize(board, raw, Constraints(fixed=frozenset({"J1"})))
    assert report.status == "legal" and report.track == "FULL" and report.unplaced == []
    assert pads(report.board, "J1") == pads(board, "J1")
    assert apart(courtyard(pads(report.board, "J1")), courtyard(pads(report.board, "C1")))
    now = report.candidate["C1"]
    assert report.moves == {"C1": pytest.approx(math.dist((5.5, 10), (now["x"], now["y"])), abs=1e-3)}
    assert report.moves["C1"] > 0 and report.features["legalizer_moved_parts_count"] == 1
    # legalizing the legal result again changes nothing
    again = legalize(board, report.candidate, Constraints(fixed=frozenset({"J1"})))
    assert again.status == "legal" and again.moves == {} and again.candidate == report.candidate


def test_a_part_that_cannot_fit_is_reported_and_the_result_is_a_refusal(tmp_path: Path) -> None:
    pcb = Pcb(size=(10, 4))                                       # 4 mm high: the QFN's pads need 4.3 with the edge
    pcb.comp("J1", "Header", (3, 2), {1: "A", 2: "B"}, silk=None)
    pcb.comp("U1", "Qfn", (7, 2), {1: "A", 9: "GND"}, silk=None)
    board = read(pcb, tmp_path)
    report = legalize(board, {"U1": place(3, 2)}, Constraints(fixed=frozenset({"J1"})))
    assert report.status == "refused" and report.unplaced == ["U1"]
    assert report.candidate is None and report.board is None and report.features is None
    assert "J1 and U1 overlap" in report.reasons and "U1: no legal place within 10 mm" in report.reasons


def test_a_part_too_tall_for_its_region_is_moved_out_or_refused_when_fixed(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("C1", "Chip", (12, 10), {1: "A", 2: "B"}, silk=None)
    board = read(pcb, tmp_path)
    region = (10.0, 0.0, 20.0, 20.0)
    for heights in ({"C1": 2.0}, {}):                             # too tall, and of unknown height
        cons = Constraints(heights_mm=heights, height_limits=(("Top", region, 1.0),))
        report = legalize(board, {}, cons)
        assert report.status == "legal" and set(report.moves) == {"C1"}
        assert apart(courtyard(pads(report.board, "C1")), region)
    assert legalize(board, {}, Constraints(heights_mm={"C1": 0.8}, height_limits=(("Top", region, 1.0),))).moves == {}
    fixed = legalize(board, {}, Constraints(fixed=frozenset({"C1"}), heights_mm={"C1": 2.0},
                                            height_limits=(("Top", region, 1.0),)))
    assert fixed.status == "refused" and fixed.reasons == ["C1: 2 mm tall, in the height limit 1 mm"]


def test_a_service_access_zone_is_cleared_of_bodies(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("J1", "Socket", (5, 5), {1: "A", 2: "B"}, silk=None)   # body from y 3.45 to 11.05
    pcb.comp("C1", "Chip", (5, 1.8), {1: "A", 2: "C"}, silk=None)  # in front of it
    board = read(pcb, tmp_path)
    zone = (2.0, 0.0, 8.0, 3.4)
    cons = Constraints(fixed=frozenset({"J1"}), heights_mm={"C1": 0.5}, access=(("J1 plug", "Top", zone, 0.0),))
    report = legalize(board, {}, cons)
    assert report.status == "legal" and set(report.moves) == {"C1"}
    assert apart(courtyard(pads(report.board, "C1")), zone)
    assert pads(report.board, "J1") == pads(board, "J1")


def test_a_group_keeps_its_spread_when_a_member_is_moved(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("C1", "Chip", (9, 14), {1: "A", 2: "B"}, silk=None)    # above U1
    pcb.comp("C2", "Chip", (5, 17), {1: "B", 2: "C"}, silk=None)
    pcb.comp("U1", "Qfn", (10, 10), {1: "C", 9: "GND"}, silk=None)
    board = read(pcb, tmp_path)
    raw = {"C2": place(9, 10)}                                    # 4 mm from C1, on U1
    free = legalize(board, raw, Constraints(fixed=frozenset({"U1"})))
    kept = legalize(board, raw, Constraints(fixed=frozenset({"U1"}), groups={"in": (frozenset({"C1", "C2"}), 4.0)}))
    spread = lambda r: math.dist(centre(pads(r.board, "C1")), centre(pads(r.board, "C2")))  # noqa: E731
    assert free.status == "legal" and spread(free) > 4.0         # the nearest free place alone breaks the group
    assert kept.status == "legal" and spread(kept) <= 4.0 + 1e-6 and set(kept.moves) == {"C2"}


def test_features_match_a_hand_calculation_and_unknowns_are_none(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "VCC", 9: "GND"}, silk=None)  # pin 1 at (8.35, 10.25), 0.6 x 0.25
    pcb.comp("C1", "Chip", (5, 10.25), {1: "GND", 2: "VCC"}, silk=None)  # VCC pad 1 x 1 at (6, 10.25)
    pcb.comp("R1", "Chip", (5, 15), {1: "S", 2: "T"}, silk=None)
    pcb.comp("R2", "Chip", (12, 18), {1: "S", 2: "U"}, silk=None)
    f = features(read(pcb, tmp_path))
    # S: pads (4, 15) and (11, 18): 7 + 3; VCC: (6, 10.25) and (8.35, 10.25): 2.35; GND: (4, 10.25) and (10, 10): 6.25
    assert f["hpwl_mm_by_net"] == {"GND": 6.25, "S": 10.0, "VCC": 2.35}
    assert f["hpwl_total_mm"] == pytest.approx(18.6)
    assert f["decap_pin_distance_mm_by_ref"] == {"C1": pytest.approx(8.05 - 6.5)}
    assert f["decap_pin_distance_max_mm"] == pytest.approx(1.55)
    assert f["connector_edge_distance_mm_by_ref"] == {} and f["connector_edge_distance_max_mm"] is None
    assert f["legalizer_moved_parts_count"] is None and f["legalizer_displacement_total_mm"] is None
    assert f["escape_free_pad_sides_by_ref"]["R1"] == 8 and f["escape_blocked_pads_count"] == 0
    assert f["congestion_peak_pins_per_capacity_ratio"] > 0 and f["congestion_overfull_tiles_count"] == 0


def test_an_already_legal_candidate_is_left_as_it_is_and_the_board_is_not_mutated(tmp_path: Path) -> None:
    board = two_parts(tmp_path)
    before = copy.deepcopy(board)
    raw = {"C1": place(14, 6, rotation=90.0)}
    report = legalize(board, raw, Constraints(fixed=frozenset({"J1"})))
    assert report.status == "legal" and report.moves == {} and report.candidate == raw
    assert report.features["legalizer_displacement_total_mm"] == 0.0
    assert sorted(p.at for p in pads(report.board, "C1")) == [(14.0, 5.0), (14.0, 7.0)]
    legalize(board, {"C1": place(5.5, 10)}, Constraints(fixed=frozenset({"J1"})))
    assert board == before


def test_full_and_eco_reports_are_never_summarized_together(tmp_path: Path) -> None:
    board = two_parts(tmp_path)
    full = [legalize(board, {"C1": place(14, 6)}, Constraints(fixed=frozenset({"J1"}))),
            legalize(board, {"J1": place(6, 10)}, Constraints(fixed=frozenset({"J1"})))]
    eco = legalize(board, {"C1": place(15, 14)}, Constraints(scope=frozenset({"C1"})))
    with pytest.raises(ValueError, match="one track"):
        summarize([*full, eco])
    s = summarize(full)
    assert (s["track"], s["candidates"], s["legal"], s["rejected"]) == ("FULL", 2, 1, 1)
    assert s["features"]["legalizer_moved_parts_count"] == {"mean": 0.0, "known_count": 1}
    assert summarize([eco])["track"] == "ECO"
