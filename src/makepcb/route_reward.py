"""Lexicographic reward of a route action: which of two outcomes of the same state is better (roadmap M4 item 5).

The hard tier comes first and alone: valid (guard clean and the evidence verified), then total connectivity, the
connections completed over every net of the partition (ground and planes included). Only when the hard tier is
equal does the second tier count: a Pareto comparison over length, vias, pair skew, reference-plane coverage, time
and resource. Dominance only, no weighted sum, so no amount of second-tier gain buys back a hard violation, and
"incomparable" is a legal answer. An unknown (None) metric is not comparable for the pair: never 0, never best.
"""

from __future__ import annotations

from typing import Any

HARD = ("valid", "connections")         # both higher is better, in this order
# metric -> +1 when higher is better, -1 when lower is
SECOND = {"length_mm": -1, "vias": -1, "skew_mm": -1, "refplane": 1, "seconds": -1, "resource": -1}


def connections(partition: dict[str, list[list[str]]] | None) -> int | None:
    """Pad-to-pad connections completed in a partition (net -> groups of joined pads): pads less groups, summed
    over every net; None when the partition is unknown."""
    if partition is None:
        return None
    return sum(sum(map(len, groups)) - len(groups) for groups in partition.values())


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """a against b, outcomes of the same state: {result: better | worse | equal | incomparable, tier: hard |
    second, unknown: the metrics that could not be compared}. Missing keys are unknown."""
    for key in HARD:
        x, y = a.get(key), b.get(key)
        if x is None or y is None:
            return {"result": "incomparable", "tier": "hard", "unknown": [key]}
        if x != y:
            return {"result": "better" if x > y else "worse", "tier": "hard", "unknown": []}
    unknown = [m for m in SECOND if a.get(m) is None or b.get(m) is None]
    signs = {(sign * (a[m] - b[m]) > 0) - (sign * (a[m] - b[m]) < 0) for m, sign in SECOND.items() if m not in unknown}
    if signs == {0} and not unknown:
        result = "equal"
    elif signs - {0} == {1}:
        result = "better"
    elif signs - {0} == {-1}:
        result = "worse"
    else:       # trade-offs, nothing comparable, or equal on what is known with the rest unknown
        result = "incomparable"
    return {"result": result, "tier": "second", "unknown": unknown}
