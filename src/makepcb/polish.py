"""Opt-in polish operators (roadmap M5): candidates, not general superiority.

Each operator is a pure function (board, nets, box, rules) -> proposed edits in the form
`cleanup.apply` lays: a replacement {net, layer, width, old, new} or an {"op": "remove"}. A
replacement may carry "arcs": indices into "new" of points that are the middle of a true circular arc
from the point before to the point after (DipTrace's Arc="Y"); the board model holds such an arc as
chords that each carry their exact share of the arc's length. Operators propose geometry only and
skip locked traces, differential pairs, nets outside `nets` and copper not wholly inside `box`;
whether a proposal is legal is decided by `polish` alone, on the refilled whole board:

- straighten: drop inner points of a run where the straight 0/45/90 chord replaces the chain;
- corner_to_arc: a 90 degree turn (a hard corner, or two 45 degree bends) becomes a tangent arc of `radius`;
- pad_entry: where PCB-PADENTRY flags a run's end, only its tail is laid again to enter along a pad axis;
- prune: `prune.plan_prune` as it is (isolated static vias, single-segment dead branches);
- width_transition: a width step between two collinear segments, on no pad or via, moves to a node
  (the shorter segment takes the longer one's width). A taper is unsupported: segments have one width.

What cleanup already does and these do not repeat: `cleanup.plan_cleanup` lays every run in a box
again as 0/45/90 chains with square pad entries and cuts 90 degree corners at 45 degrees; `prune`
removes isolated vias and dead branches. Neither reads locks, takes a net scope, makes arcs or moves
width steps.
"""

from __future__ import annotations

import dataclasses
import math
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path
from typing import Any

from . import board_gates as gates
from . import cleanup
from easyeda_conv.board_reader import Board, Pad, Segment, _arc
from .evidence import untouched_digest
from easyeda_conv.geom import Box, Point, Shape, box_inside, box_of, distance
from .impact import _copper
from .iteration import Plan, Snapshot
from .model import Finding
from .route_guard import regressions
from easyeda_conv.xml_load import load_export

RADIUS = 1.0  # mm, corner_to_arc's default arc radius
KEEP = 0.05   # mm of straight each leg keeps past an arc's tangent point
REACH = 5.0   # mm out along a pad's axis that pad_entry looks for the bend onto it
UNSUPPORTED = {"width_transition": "taper not expressible: the board model's segments have one width"}


def locked_traces(board: Board) -> set[int]:
    """Trace ids (the reader's order) locked in the saved file: the trace, a point of it or its net."""
    export = load_export(board.path)
    if export.sha256 != board.source_sha256:
        raise ValueError("locks must be read from the unchanged saved board")
    found, k = set(), 0
    for net in export.root.findall("Board/Nets/Net"):
        for trace in net.findall("Traces/Trace"):
            if any(e.get("Locked", "N") != "N" for e in (net, trace, *trace.findall("Points/Point"))):
                found.add(k)
            k += 1
    return found


def _runs(board: Board, nets: list[str], box: Box | None) -> list[cleanup.Run]:
    locked, pairs = locked_traces(board), gates._pair_nets(board)
    return [r for r in cleanup.runs(board)[0]
            if r.net in nets and r.net not in pairs and r.trace not in locked and len(r.points) > 1
            and (box is None or box_inside(box_of(r.points, r.width / 2), box))]


def _edit(board: Board, run: cleanup.Run, new: list[Point], **more: Any) -> dict[str, Any]:
    return {"net": run.net, "layer": board.layer_name(run.layer), "width": run.width,
            "old": [list(p) for p in run.points], "new": [list(p) for p in new], **more}


def straighten(board: Board, nets: list[str], box: Box | None = None, rules: Path | None = None) -> list[dict]:
    edits = []
    for r in _runs(board, nets, box):
        pts, new, i = r.points, [r.points[0]], 0
        while i < len(pts) - 1:
            i = next(j for j in range(len(pts) - 1, i, -1) if j == i + 1 or cleanup.direction(pts[i], pts[j]) is not None)
            new.append(pts[i])
        if len(new) < len(pts):
            edits.append(_edit(board, r, new))
    return edits


def _unit(a: Point, b: Point) -> Point:
    d = math.dist(a, b)
    return (b[0] - a[0]) / d, (b[1] - a[1]) / d


def _turn(u: Point, v: Point) -> float:
    """Signed turn from u to v, degrees, counter-clockwise positive."""
    return math.degrees(math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1]))


def _fillet(prev: Point, p: Point, q: Point, nxt: Point, radius: float) -> tuple[Point, Point, Point] | None:
    """(tangent point in, arc middle, tangent point out) of the arc that replaces the 90 degree turn
    prev -> p (-> q) -> nxt, a hard corner when p == q, else two 45 degree bends; None if it does not fit."""
    if min(math.dist(prev, p), math.dist(q, nxt)) < 1e-6:
        return None
    u, v = _unit(prev, p), _unit(q, nxt)
    theta = _turn(u, v)
    if abs(abs(theta) - 90.0) > 1.0:
        return None
    if p == q:
        c = p
    else:
        if math.dist(p, q) < 1e-6:
            return None
        w = _unit(p, q)
        if any(abs(t - theta / 2) > 1.0 for t in (_turn(u, w), _turn(w, v))):
            return None
        s = ((q[0] - p[0]) * v[1] - (q[1] - p[1]) * v[0]) / (u[0] * v[1] - u[1] * v[0])
        c = (p[0] + s * u[0], p[1] + s * u[1])
    t = radius * math.tan(math.radians(abs(theta)) / 2)
    if math.dist(prev, c) - t < KEEP or math.dist(c, nxt) - t < KEEP:
        return None
    t1, t2 = (c[0] - t * u[0], c[1] - t * u[1]), (c[0] + t * v[0], c[1] + t * v[1])
    side = 1.0 if theta > 0 else -1.0
    o = (t1[0] - side * u[1] * radius, t1[1] + side * u[0] * radius)
    k = _unit(o, c)
    return t1, (o[0] + radius * k[0], o[1] + radius * k[1]), t2


def corner_to_arc(board: Board, nets: list[str], box: Box | None = None, rules: Path | None = None,
                  radius: float = RADIUS) -> list[dict]:
    edits = []
    for r in _runs(board, nets, box):
        pts, out, arcs, i = r.points, [r.points[0]], [], 1
        while i < len(pts) - 1:
            for span in (1, 2):
                arc = i + span < len(pts) and _fillet(out[-1], pts[i], pts[i + span - 1], pts[i + span], radius)
                if arc:
                    out += arc
                    arcs.append(len(out) - 2)
                    i += span
                    break
            else:
                out.append(pts[i])
                i += 1
        if arcs:
            edits.append(_edit(board, r, out + [pts[-1]], arcs=arcs))
    return edits


def _entry_tail(pts: list[Point], pad: Pad, width: float) -> list[Point] | None:
    """The points with the tail from the last point that allows it laid again as ... -> P -> F -> E -> centre:
    E the outside point of a square entry (`cleanup.entries`), F on that entry's axis, every bend 45 degrees."""
    for k in range(len(pts) - 2, -1, -1):
        a, best = pts[k], None
        d_in = cleanup.direction(pts[k - 1], a) if k else None
        for e, d in cleanup.entries(pad, width):
            if cleanup.direction(e, pad.at) != d:
                continue    # a turned pad's axis is off the 0/45/90 directions
            ux, uy = cleanup.DIRS[d]
            n = math.hypot(ux, uy)
            far = (e[0] - ux / n * REACH, e[1] - uy / n * REACH)
            for f in ([e] if cleanup.direction(a, e) == d else []) + cleanup._meets([a], (e, far), e, REACH):
                way = [a, e] if f == e else [a, f, e]
                dirs = [d_in, *(cleanup.direction(p, q) for p, q in pairwise(way)), d]
                length = sum(math.dist(p, q) for p, q in pairwise(way))
                if all(cleanup.turn(x, y) <= 1 for x, y in pairwise(dirs)) and (best is None or length < best[0]):
                    best = (length, way)
        if best:
            return pts[:k] + best[1] + [pad.at]
    return None


def pad_entry(board: Board, nets: list[str], box: Box | None = None, rules: Path | None = None) -> list[dict]:
    flagged = {f.objects[:2] for f in gates.pad_entry(gates.Layout(board)).findings}
    edits = []
    for r in _runs(board, nets, box):
        new = r.points
        for _ in range(2):
            new = new[::-1]   # the end judged is the last point
            pad = next((p for p in board.pads if (p.label, f"trace {r.net} #{r.trace}") in flagged
                        and p.net == r.net and p.on(r.layer) and distance(Shape((new[-1],)), p.shape) <= r.width / 2), None)
            if pad is not None:
                new = _entry_tail(new, pad, r.width) or new
        if new != r.points:
            edits.append(_edit(board, r, new))
    return edits


def prune(board: Board, nets: list[str], box: Box | None = None, rules: Path | None = None) -> list[dict]:
    from .prune import plan_prune
    return plan_prune(board, list(nets), box=box, rules=rules).edits


def width_steps(board: Board) -> list[tuple[Segment, Segment, tuple[float, float]]]:
    """(segment, segment, point) where two collinear segments of one net and different widths meet
    and nothing else does: no third segment, pad or via of the net."""
    ends: dict[tuple, list[Segment]] = defaultdict(list)
    for s in board.segments:
        if not s.arc and s.length > 1e-6:
            for p in (s.a, s.b):
                ends[(s.net, s.layer, cleanup._key(p))].append(s)
    found = []
    for (net, layer, at), (s, t) in ((k, v) for k, v in ends.items() if len(v) == 2):
        us, ut = _unit(s.a, s.b), _unit(t.a, t.b)
        if (s.width != t.width and abs(us[0] * ut[1] - us[1] * ut[0]) < 1e-3
                and not any(p.net == net and p.on(layer) and (p.drilled or not p.via)
                            and distance(Shape((at,)), p.shape) <= 0.0 for p in board.pads)):
            found.append((s, t, at))
    return found


def width_transition(board: Board, nets: list[str], box: Box | None = None, rules: Path | None = None) -> list[dict]:
    locked, pairs = locked_traces(board), gates._pair_nets(board)
    edits = []
    for s, t, at in width_steps(board):
        if not all(x.net in nets and x.net not in pairs and x.trace not in locked
                   and (box is None or box_inside(x.shape.box, box)) for x in (s, t)):
            continue
        short, long = sorted((s, t), key=lambda x: x.length)
        far = lambda x: x.b if cleanup._key(x.a) == at else x.a  # noqa: E731
        layer = board.layer_name(s.layer)
        edits += [{"op": "remove", "net": s.net, "layer": layer, "points": [list(short.a), list(short.b)]},
                  {"net": s.net, "layer": layer, "width": long.width,
                   "old": [list(long.a), list(long.b)],
                   "new": [list(far(short)), list(far(long))] if cleanup._key(long.a) == at
                   else [list(far(long)), list(far(short))]}]
    return edits


# name -> (operator, the metrics it must lower: one lower, none higher)
OPERATORS = {
    "straighten": (straighten, ("length_mm", "corners")),
    "corner_to_arc": (corner_to_arc, ("corners", "length_mm")),
    "pad_entry": (pad_entry, ("padentry",)),
    "prune": (prune, ("vias", "length_mm")),
    "width_transition": (width_transition, ("width_steps",)),
}


def apply(board: Board, edits: list[dict[str, Any]]) -> Board:
    """`cleanup.apply`, with each "arcs" middle laid as the true arc's chords, each with its exact length."""
    by_name = {board.layer_name(k): k for k in {s.layer for s in board.segments} | set(board.layers)}
    plain, marks = [], {}
    for e in edits:
        if "arcs" not in e:
            plain.append(e)
            continue
        new = [tuple(p) for p in e["new"]]
        laid = new[:1]
        for i in range(1, len(new)):
            if i in e["arcs"]:
                length, *chords = _arc(new[i - 1], new[i], new[i + 1])
                for a, b in pairwise(chords):
                    marks[(e["net"], by_name[e["layer"]], *sorted((cleanup._key(a), cleanup._key(b))))] = \
                        length / (len(chords) - 1)
                laid += chords[1:-1]   # the tangent points are the points either side
            else:
                laid.append(new[i])
        plain.append({k: v for k, v in e.items() if k != "arcs"} | {"new": [list(p) for p in laid]})
    out = cleanup.apply(board, plain)
    if not marks:
        return out
    key = lambda s: (s.net, s.layer, *sorted((cleanup._key(s.a), cleanup._key(s.b))))  # noqa: E731
    return dataclasses.replace(out, segments=[
        dataclasses.replace(s, arc=True, arc_length=marks[key(s)]) if key(s) in marks else s for s in out.segments])


def corners(board: Board) -> int:
    """Bends: two joined straight segments of a trace on one layer that change direction."""
    by_trace: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        by_trace[s.trace].append(s)
    return sum(1 for segs in by_trace.values() for one, two in pairwise(segs)
               if not (one.arc or two.arc) and one.layer == two.layer and math.dist(one.b, two.a) < 1e-6
               and min(one.length, two.length) >= gates.ANGLE_MIN_SEGMENT_MM
               and abs(_turn(_unit(one.a, one.b), _unit(two.a, two.b))) > 1.0)


def _checks(snapshot: Snapshot) -> list:
    layout = snapshot.layout
    return [*snapshot.route_checks, gates.angles(layout), gates.jogs(layout), gates.pad_entry(layout),
            gates.via_joint(layout), gates.appendix(layout)]


def measure(snapshot: Snapshot, checks: list) -> dict[str, Any]:
    board = snapshot.board
    return {"length_mm": round(sum(s.length for s in board.segments), 5),
            "vias": sum(1 for p in board.pads if p.via and p.drilled), "corners": corners(board),
            "padentry": next(len(g.findings) for g in checks if g.id == "PCB-PADENTRY"),
            "width_steps": len(width_steps(board)), "findings": sum(len(g.findings) for g in checks),
            "pieces": len(set(snapshot.pad_partition.values()))}


def _scope(board: Board, candidate: Board, nets: list[str], box: Box | None) -> list[str]:
    reasons = []
    if untouched_digest(board, nets, box) != untouched_digest(candidate, nets, box):
        reasons.append("copper or policy outside the allowed edit scope changed")
    old, new = _copper(board), _copper(candidate)
    if any(c.net not in nets or (box is not None and not box_inside(c.shape.box, box))
           for c in ((new - old) + (old - new))):
        reasons.append("changed copper outside the nets or box")
    locked = locked_traces(board)
    key = lambda s: (s.net, s.layer, s.width, s.a, s.b, s.arc, s.arc_length)  # noqa: E731
    if Counter(key(s) for s in board.segments if s.trace in locked) - Counter(map(key, candidate.segments)):
        reasons.append("a locked trace changed")
    return reasons


def polish(board: Board, operator: str, nets: list[str], *, box: Box | None = None,
           rules: Path | None = None, **options: Any) -> Plan:
    """Apply one operator's proposal to a copy and keep it only if, under the same rules on the refilled
    whole board, nothing outside scope changed, no connection or check regressed, no gate finding is new
    and the operator's objective improved. The plan's review holds the reason and before/after numbers;
    a rejected or empty proposal leaves `plan.after is plan.before` and no edits."""
    function, objective = OPERATORS[operator]
    before = Snapshot(board, rules)
    proposed = function(board, list(nets), box, rules, **options)
    checks_before = _checks(before)
    review: dict[str, Any] = {"kind": "polish", "operator": operator, "proposed": proposed, "rejected": False,
                              "reason": "", "issues": [], "before": measure(before, checks_before), "after": None,
                              "unsupported": UNSUPPORTED.get(operator, "")}
    if not proposed:
        review["reason"] = "nothing to propose"
        return Plan(before, before, [], review)
    after = Snapshot(apply(board, proposed), rules)
    checks_after = _checks(after)
    issues = [("SCOPE", Finding("board", (), reason)) for reason in _scope(board, after.board, nets, box)]
    issues += regressions(before, after)
    for old, new in zip(checks_before[len(before.route_checks):], checks_after[len(after.route_checks):], strict=True):
        issues += [(new.id, f) for f in (Counter(new.findings) - Counter(old.findings)).elements()]
    review["after"] = numbers = measure(after, checks_after)
    lower = [numbers[k] < review["before"][k] for k in objective]
    higher = [numbers[k] > review["before"][k] for k in objective]
    if not issues and (not any(lower) or any(higher)):
        issues.append(("OBJECTIVE", Finding("board", objective, f"{'/'.join(objective)} did not improve")))
    if issues:
        gate, first = issues[0]
        review.update(rejected=True, reason=f"{gate}: {first.line()}",
                      issues=[{"gate": g, **f.to_dict()} for g, f in issues[:20]])
        return Plan(before, before, [], review)
    return Plan(before, after, proposed, review)
