"""Geometric coupling of a differential pair, measured on its real tracks and arcs (roadmap M5).

Geometry only: how much of each line runs beside the other on the same layer at the pair's gap, the gap
actually found along the lines, whether they cross, which pads they end on and how their lengths differ.
No impedance claim: impedance is NOT_RUN unless the caller supplies a measured value.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass

from .board_gates import PAIR_COUPLED_TOL_MM, PAIR_UNCOUPLED_MM, _node
from easyeda_conv.board_reader import ARC_CHORD_DEG, Board, Segment
from easyeda_conv.geom import Point, Shape, distance, nearest_point, point_segment_distance

STEP_MM = 0.05  # sample spacing along each line
# Parallel enough to be beside each other: a chord of one arc and the next chord of the concentric other arc, as
# the reader chords arcs, differ by up to one chord turn.
PARALLEL_SIN = math.sin(math.radians(ARC_CHORD_DEG)) + 1e-9


@dataclass
class PairMetric:
    pos: str
    neg: str
    gap_mm: float | None                         # the edge gap measured against; None: none declared or given
    length_mm: tuple[float, float]               # P, N; an arc along the arc
    coverage: tuple[float, float] | None         # share of P's length with N beside it, of N's with P
    uncoupled_mm: tuple[float, float] | None
    gap_found_mm: tuple[float, float, float] | None   # min, max, mean edge gap to a parallel mate alongside
    crossings: list[Point]                       # where copper of P and N meets on one layer
    terminals: tuple[tuple[str, ...], tuple[str, ...]]   # the part each line's ends land on, "(x, y)" on none
    terminals_match: bool
    skew_mm: float                               # P - N
    vias: tuple[int, int]
    unsupported: list[str]
    coupled: bool | None                         # None: not judged (no gap, or something unsupported)
    metric: str = "geometric"
    fanout_mm: float = PAIR_UNCOUPLED_MM         # uncoupled length each line may have, its break-outs
    tolerance_mm: float = PAIR_COUPLED_TOL_MM
    impedance: str = "NOT_RUN"
    impedance_ohms: float | None = None          # only a measured value the caller gave; never computed here


def pair_metric(board: Board, pos: str, neg: str, gap: float | None = None,
                measured_ohms: float | None = None) -> PairMetric:
    """`gap`: the pair's edge gap; by default the file's DifClearance for the pair. A line is coupled where a
    segment of the other line on its layer, parallel to it, runs beside it with an edge gap within
    PAIR_COUPLED_TOL_MM of `gap`. Coupled overall: no crossing, both lines end on the same parts, and neither
    runs uncoupled for more than PAIR_UNCOUPLED_MM in all (the router's one-lane repair budget, SPRAAR7J 3.3)."""
    if gap is None:
        gap = next((g for p, n, g in board.diff_pairs if {p, n} == {pos, neg} and g > 0.0), None)
    segs = {net: [s for s in board.segments if s.net == net and s.a != s.b] for net in (pos, neg)}
    unsupported: list[str] = []
    if gap is None:
        unsupported.append("no pair gap: the file declares none and none was given")
    length = (sum(s.length for s in segs[pos]), sum(s.length for s in segs[neg]))
    vias = tuple(sum(p.via and p.drilled and p.net == net for p in board.pads) for net in (pos, neg))
    # shortcut: equal via counts are taken to cancel in the skew (same spans); compare spans once blind vias are read
    if vias[0] != vias[1]:
        unsupported.append(f"{pos} has {vias[0]} vias, {neg} {vias[1]}: their barrels are not in the skew, "
                           "the stack-up thickness is unknown")
    crossings = list(dict.fromkeys(
        nearest_point(p.shape, n.shape) for p in segs[pos] for n in segs[neg]
        if p.layer == n.layer and distance(p.shape, n.shape) <= 0.0))
    terminals = (_ends(board, pos, segs[pos], unsupported), _ends(board, neg, segs[neg], unsupported))
    matched = Counter(terminals[0]) == Counter(terminals[1]) and not any(
        t.startswith("(") for t in terminals[0] + terminals[1])
    coverage = uncoupled = found = None
    if gap is not None:
        (p_on, p_gaps), (n_on, n_gaps) = _alongside(segs[pos], segs[neg], gap), _alongside(segs[neg], segs[pos], gap)
        coverage = (p_on / length[0] if length[0] else 0.0, n_on / length[1] if length[1] else 0.0)
        uncoupled = (length[0] - p_on, length[1] - n_on)
        gaps = p_gaps + n_gaps
        found = (min(gaps), max(gaps), sum(gaps) / len(gaps)) if gaps else None
    if crossings or not matched or (uncoupled and max(uncoupled) > PAIR_UNCOUPLED_MM + 1e-9):
        coupled: bool | None = False
    else:
        coupled = None if unsupported else True
    return PairMetric(pos, neg, gap, length, coverage, uncoupled, found, crossings, terminals, matched,
                      length[0] - length[1], vias, unsupported, coupled,
                      impedance="NOT_RUN" if measured_ohms is None else "measured (supplied)",
                      impedance_ohms=measured_ohms)


def _alongside(line: list[Segment], mates: list[Segment], gap: float) -> tuple[float, list[float]]:
    """Length of `line` coupled to `mates`, and the edge gap at every sample whose nearest mate copper on its layer
    is beside it: on a mate segment parallel to it, or on a joint of such segments (the chords of an arc); not a
    free end of the mate (a mate that stops short) nor a corner of it."""
    at: dict[tuple[int, tuple[float, float]], list[Segment]] = defaultdict(list)
    for m in mates:
        for q in (m.a, m.b):
            at[(m.layer, _node(q))].append(m)

    def parallel(s: Segment, m: Segment) -> bool:
        cross = (s.b[0] - s.a[0]) * (m.b[1] - m.a[1]) - (s.b[1] - s.a[1]) * (m.b[0] - m.a[0])
        return abs(cross) / (math.dist(s.a, s.b) * math.dist(m.a, m.b)) <= PARALLEL_SIN

    covered, gaps = 0.0, []
    for s in line:
        k = max(1, math.ceil(s.length / STEP_MM))
        for i in range(k):
            t = (i + 0.5) / k
            p = (s.a[0] + t * (s.b[0] - s.a[0]), s.a[1] + t * (s.b[1] - s.a[1]))
            near = min(((point_segment_distance(p, m.a, m.b), m) for m in mates if m.layer == s.layer),
                       default=None, key=lambda found: found[0])
            if near is None:
                continue
            d, m = near
            along = (p[0] - m.a[0]) * (m.b[0] - m.a[0]) + (p[1] - m.a[1]) * (m.b[1] - m.a[1])
            end = m.a if along <= 0.0 else m.b if along >= math.dist(m.a, m.b) ** 2 else None
            joint = [m] if end is None else at[(m.layer, _node(end))]
            if (end is not None and len(joint) < 2) or not all(parallel(s, j) for j in joint):
                continue
            gaps.append(d - (s.width + m.width) / 2.0)
            if abs(gaps[-1] - gap) <= PAIR_COUPLED_TOL_MM + 1e-9:
                covered += s.length / k
    return covered, gaps


def _ends(board: Board, net: str, segs: list[Segment], unsupported: list[str]) -> tuple[str, ...]:
    """The part each free end of the net's tracks lands on (on its layer), or "(x, y)" for none. A node with
    three tracks, or a track end on another track's run, is a branch: reported in `unsupported`."""
    vias = [p for p in board.pads if p.via and p.drilled and p.net == net]

    def node(at: Point) -> tuple[float, float]:
        # tracks that end in one via of their net meet there
        return next((_node(v.at) for v in vias if distance(Shape((at,)), v.shape) <= 0.0), _node(at))

    degree: Counter[tuple[float, float]] = Counter()
    layer: dict[tuple[float, float], int] = {}
    for s in segs:
        for end in (s.a, s.b):
            degree[node(end)] += 1
            layer[node(end)] = s.layer
    ends = []
    for at, count in sorted(degree.items()):
        if count > 2 or (count == 1 and any(point_segment_distance(at, s.a, s.b) < 1e-3
                                             and at not in (node(s.a), node(s.b)) for s in segs)):
            unsupported.append(f"{net} branches at ({at[0]:.2f}, {at[1]:.2f}): a branched line is not one pair path")
        elif count == 1:
            pad = next((p for p in board.pads if p.part and p.net == net and p.on(layer[at])
                        and distance(Shape((at,)), p.shape) <= 1e-6), None)
            ends.append(pad.owner if pad else f"({at[0]:.2f}, {at[1]:.2f})")
    return tuple(sorted(ends))
