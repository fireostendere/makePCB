"""Lexicographic reward: the hard tier first and alone, then Pareto dominance; unknown is never 0 or best."""

from __future__ import annotations

from makepcb.route_reward import SECOND, compare, connections

KNOWN = {"length_mm": 30.0, "vias": 2, "skew_mm": 0.5, "refplane": 0.9, "seconds": 1.0, "resource": 10.0}


def outcome(valid=True, conn=10, **metrics):
    return {"valid": valid, "connections": conn, **KNOWN, **metrics}


def test_a_new_hard_violation_is_never_outweighed_by_any_second_tier_gain():
    clean = outcome(length_mm=1e9, vias=10**6, skew_mm=1e6, refplane=0.0, seconds=1e6, resource=1e9)
    violating = outcome(valid=False, length_mm=0.0, vias=0, skew_mm=0.0, refplane=1.0, seconds=0.0, resource=0.0)
    assert compare(clean, violating) == {"result": "better", "tier": "hard", "unknown": []}
    assert compare(violating, clean)["result"] == "worse"
    # nor is lost connectivity bought back by less copper
    assert compare(outcome(conn=9, length_mm=0.0, vias=0), outcome())["result"] == "worse"
    # validity first: more connections never excuse a violation
    assert compare(outcome(valid=False, conn=99), outcome(conn=1))["result"] == "worse"


def test_unknown_metric_is_not_comparable_never_zero_or_best():
    assert compare(outcome(valid=None), outcome()) == {"result": "incomparable", "tier": "hard", "unknown": ["valid"]}
    assert compare(outcome(conn=None), outcome())["result"] == "incomparable"
    # validity already decides: the unknown connections are never reached
    assert compare(outcome(conn=None), outcome(valid=False))["result"] == "better"
    # vias unknown on one side: the rest decides; a None is not 0 vias, so it never wins on vias
    r = compare(outcome(vias=None, length_mm=20.0), outcome(vias=0))
    assert r == {"result": "better", "tier": "second", "unknown": ["vias"]}
    assert compare(outcome(vias=None), outcome(vias=0))["result"] == "incomparable"   # equal on what is known
    nothing = {"valid": True, "connections": 3}
    assert compare(nothing, nothing) == {"result": "incomparable", "tier": "second", "unknown": list(SECOND)}


def test_dominance_equal_and_incomparable():
    assert compare(outcome(), outcome()) == {"result": "equal", "tier": "second", "unknown": []}
    assert compare(outcome(vias=1), outcome())["result"] == "better"
    assert compare(outcome(refplane=0.5), outcome())["result"] == "worse"            # higher coverage is better
    assert compare(outcome(vias=1, length_mm=40.0), outcome())["result"] == "incomparable"   # a trade-off


def test_ground_nets_count_in_connectivity():
    before = {"S1": [["R1.2", "R2.1"]], "GND": [["R1.1"], ["R2.2"], ["C1.2"]]}
    gnd_joined = {"S1": [["R1.2", "R2.1"]], "GND": [["R1.1", "R2.2", "C1.2"]]}
    assert connections(before) == 1 and connections(gnd_joined) == 3 and connections(None) is None
    a, b = outcome(conn=connections(gnd_joined)), outcome(conn=connections(before), length_mm=1.0)
    assert compare(a, b) == {"result": "better", "tier": "hard", "unknown": []}
