"""Return path of the nets that need a reference plane (the declared differential pairs, as
PCB-REFPLANE takes them), judged on the poured copper itself: the fill saved in the file or the one
pour_fill.py computes. A pour without its fill is no evidence either way: the traces over it are
NOT_RUN, never covered by its outline.

Per trace: the share of its length over filled copper of the next layer in (either neighbour of an
inner layer), every gap longer than the trace is wide with where it starts and ends, the clearance
holes of other drilled pads that perforate the plane under it (the via shadow), the holes whose
clearance holes merge into one slot there, and at each layer change whose two reference layers
differ, a stitching via within STITCH_MM that lands on the very islands under the trace on both.
For the board: islands of a pour that no copper of its net touches (open islands).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from .board_gates import (
    CONTACT_TOLERANCE_MM,
    EDGE_CELL_MM,
    REFPLANE_STEP_MM,
    REFPLANE_VIA_MM,
)
from easyeda_conv.board_reader import Board, Fill, Pad, Pour
from easyeda_conv.geom import distance, point_in_polygon, point_segment_distance
from .model import Finding, Status

STITCH_MM = 1.0  # house: the return current's via stands at most this far from the signal via


@dataclass
class TraceReturn:
    net: str
    trace: int
    status: Status  # PASS, FAIL or NOT_RUN
    covered: float | None  # share of the judged length over filled reference copper; None: not run
    findings: list[Finding] = field(default_factory=list)
    shadow: list[tuple[str, int]] = field(default_factory=list)  # (pad label, layer) perforating under it
    note: str = ""


def _island_at(fill: Fill) -> Callable[[tuple[float, float]], int | None]:
    """The island whose copper covers the point: under a hatch line, or within half a line of an
    island outline (a saved fill draws both)."""
    half = fill.line_width / 2.0
    cells: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float], int]]] = defaultdict(list)
    for ring, island in fill.outlines:
        for a, b in zip(ring, ring[1:]):
            for gx in range(math.floor((min(a[0], b[0]) - half) / EDGE_CELL_MM),
                            math.floor((max(a[0], b[0]) + half) / EDGE_CELL_MM) + 1):
                for gy in range(math.floor((min(a[1], b[1]) - half) / EDGE_CELL_MM),
                                math.floor((max(a[1], b[1]) + half) / EDGE_CELL_MM) + 1):
                    cells[gx, gy].append((a, b, island))

    def at(p: tuple[float, float]) -> int | None:
        found = fill.island_at(p)
        if found is not None:
            return found
        return next((i for a, b, i in cells.get((math.floor(p[0] / EDGE_CELL_MM), math.floor(p[1] / EDGE_CELL_MM)), ())
                     if point_segment_distance(p, a, b) <= half), None)

    return at


def analyze(board: Board) -> tuple[list[TraceReturn], list[Finding]]:
    """Per trace of a pair net its return path; then the board's open islands."""
    name = board.layer_name
    nets = {n for pos, neg, _ in board.diff_pairs for n in (pos, neg)}
    mate = {a: b for pos, neg, _ in board.diff_pairs for a, b in ((pos, neg), (neg, pos))}
    order = board.layers

    def refs(layer: int) -> list[int]:
        if layer not in order:
            return []
        i = order.index(layer)
        return [order[j] for j in (i - 1, i + 1) if 0 <= j < len(order)]

    filled: dict[int, list[tuple[int, Pour, Callable]]] = defaultdict(list)
    bare: dict[int, list[Pour]] = defaultdict(list)
    for k, pour in enumerate(board.pours):
        if len(pour.outline) < 3:
            continue
        if pour.poured and pour.fill is not None:
            filled[pour.layer].append((k, pour, _island_at(pour.fill)))
        else:
            bare[pour.layer].append(pour)

    def under(layers: list[int], p: tuple[float, float]) -> tuple[int, int, int] | None:
        """(layer, pour, island) of the filled copper over or under the point."""
        for ref in layers:
            for k, _pour, at in filled[ref]:
                island = at(p)
                if island is not None:
                    return ref, k, island
        return None

    holes = [p for p in board.pads if p.drilled and p.hole > 0.0 and (p.via or p.through)]
    traces: dict[tuple[str, int], list] = defaultdict(list)
    for s in board.segments:
        if s.net in nets and s.a != s.b:
            traces[s.net, s.trace].append(s)
    results: dict[tuple[str, int], TraceReturn] = {}
    for (net, tid), segs in sorted(traces.items()):
        own = [h.at for h in holes if h.net in (net, mate.get(net))]
        out = TraceReturn(net, tid, "PASS", None)
        judged = covered = 0.0
        unfilled: set[str] = set()
        gap: list = []  # [layer, width, start, end, length] of the open gap

        def close() -> None:
            if gap and gap[4] > gap[1] + 1e-9:  # a shorter one is a clearance hole the lane passes over
                (layer, width, a, b, length), where = gap, ", ".join(name(r) for r in refs(gap[0]))
                out.findings.append(Finding(name(layer), (net, f"trace #{tid}"),
                                            f"runs {length:.2f} mm over a gap in the filled copper of {where}, "
                                            f"from ({a[0]:.3f}, {a[1]:.3f}) to ({b[0]:.3f}, {b[1]:.3f})",
                                            at=a, measured=length, limit=width))
            gap.clear()

        last = None
        for s in segs:
            if last != (s.a, s.layer):
                close()
            last = (s.b, s.layer)
            length = math.dist(s.a, s.b)  # shortcut: an arc is judged on its chord, as the reader keeps it
            steps = max(1, math.ceil(length / REFPLANE_STEP_MM))
            dx, dy, dl = (s.b[0] - s.a[0]) / steps, (s.b[1] - s.a[1]) / steps, length / steps
            for k in range(steps):
                p = (s.a[0] + (k + 0.5) * dx, s.a[1] + (k + 0.5) * dy)
                if any(math.dist(p, h) < REFPLANE_VIA_MM for h in own):
                    close()  # its own via's clearance hole: not judged, as PCB-REFPLANE
                    continue
                if under(refs(s.layer), p) is not None:
                    judged += dl
                    covered += dl
                    close()
                    continue
                zone = next((z for r in refs(s.layer) for z in bare[r] if point_in_polygon(p, z.outline)), None)
                if zone is not None:
                    unfilled.add(f"{zone.net or 'no net'} on {name(zone.layer)}")
                    close()
                    continue
                judged += dl
                if not gap:
                    gap[:] = [s.layer, s.width, (s.a[0] + k * dx, s.a[1] + k * dy), p, 0.0]
                gap[3], gap[4] = (s.a[0] + (k + 1) * dx, s.a[1] + (k + 1) * dy), gap[4] + dl
        close()
        _shadow(out, segs, holes, own, filled, refs, under, name)
        if unfilled:
            out.status, out.note = "NOT_RUN", "zone not filled: " + ", ".join(sorted(unfilled))
        else:
            out.covered = covered / judged if judged else None
        results[net, tid] = out

    # layer changes: a drilled via of the net where its traces on two layers end
    for via in holes:
        if via.net not in nets or not via.via:
            continue
        ends = [s for s in board.segments if s.net == via.net
                and min(math.dist(s.a, via.at), math.dist(s.b, via.at)) <= via.shape.radius]
        sides = {s.layer: s for s in ends}
        if len(sides) < 2:
            continue
        (la, sa), (lb, sb) = sorted(sides.items())[:2]
        if set(refs(la)) & set(refs(lb)):
            continue  # one plane between them carries the return on both sides
        out = results.get((via.net, sa.trace)) or results.get((via.net, sb.trace))
        if out is None:
            continue
        planes = [_plane_near(s, via, refs(s.layer), under) for s in (sa, sb)]
        if None in planes:
            continue  # no filled copper under the trace near the via: its gap is already a finding
        near = [v for v in holes if v.via and v.net != via.net and math.dist(v.at, via.at) <= STITCH_MM]
        legal = []
        for v in near:
            missing = [name(layer) for layer, k, island in planes
                       if not (board.pours[k].net == v.net
                               and island in board.pours[k].fill.islands_of(v.shape, CONTACT_TOLERANCE_MM))]
            if missing:
                out.findings.append(Finding(name(la), (via.net, v.label), "stitching via does not land on the filled "
                                            f"copper under the trace on {', '.join(missing)}: not a legal stitch",
                                            at=v.at))
            else:
                legal.append(v)
        if not legal:
            out.findings.append(Finding(name(la), (via.net, via.label),
                                        f"changes layer from {name(la)} to {name(lb)} with no legal stitching via "
                                        f"between {name(planes[0][0])} and {name(planes[1][0])} within {STITCH_MM:g} mm",
                                        at=via.at, measured=float(len(legal)), limit=STITCH_MM))
    for out in results.values():
        out.findings.sort(key=Finding.sort_key)
        if out.status != "NOT_RUN" and out.findings:
            out.status = "FAIL"
    return list(results.values()), _open_islands(board, filled)


def _plane_near(seg, via: Pad, layers: list[int], under: Callable) -> tuple[int, int, int] | None:
    """The filled copper under the trace nearest the via, walking out from the via up to STITCH_MM."""
    start, end = (seg.a, seg.b) if math.dist(seg.a, via.at) <= math.dist(seg.b, via.at) else (seg.b, seg.a)
    length = math.dist(start, end)
    for k in range(1, math.ceil(min(length, STITCH_MM) / REFPLANE_STEP_MM) + 1):
        t = min(1.0, k * REFPLANE_STEP_MM / length)
        found = under(layers, (start[0] + t * (end[0] - start[0]), start[1] + t * (end[1] - start[1])))
        if found is not None:
            return found
    return None


def _shadow(out: TraceReturn, segs: list, holes: list[Pad], own: list, filled: dict, refs: Callable,
            under: Callable, name: Callable) -> None:
    """Clearance holes of other drilled pads that cut the plane under the trace's width, and those
    whose holes merge into one slot (no copper on the line between their centres)."""
    found: dict[int, list[Pad]] = defaultdict(list)
    for s in segs:
        for ref in refs(s.layer):
            if not filled[ref]:
                continue
            reach = max(p.clearance + p.line_width for _, p, _ in filled[ref])
            for h in holes:
                if h.at in own or not h.on(ref) or h in found[ref] or distance(h.shape, s.shape) > reach:
                    continue
                # the point of the trace's copper nearest the hole: is the plane there?
                (ax, ay), (bx, by) = s.a, s.b
                t = max(0.0, min(1.0, ((h.at[0] - ax) * (bx - ax) + (h.at[1] - ay) * (by - ay))
                                 / ((bx - ax) ** 2 + (by - ay) ** 2)))
                n = (ax + t * (bx - ax), ay + t * (by - ay))
                d = math.dist(n, h.at)
                q = n if d == 0.0 else (n[0] + (h.at[0] - n[0]) * min(1.0, s.width / 2.0 / d),
                                        n[1] + (h.at[1] - n[1]) * min(1.0, s.width / 2.0 / d))
                if under([ref], q) is None:
                    found[ref].append(h)
    for ref, perforating in found.items():
        out.shadow += [(h.label, ref) for h in perforating]
        reach = max(p.clearance + p.line_width for _, p, _ in filled[ref])
        parent = list(range(len(perforating)))

        def root(i: int) -> int:
            while parent[i] != i:
                i = parent[i]
            return i

        for i, a in enumerate(perforating):
            for j in range(i):
                b = perforating[j]
                span = math.dist(a.at, b.at)
                size = sum(max(h.shape.box[2] - h.shape.box[0], h.shape.box[3] - h.shape.box[1]) / 2.0
                           for h in (a, b))
                if span > size + 2.0 * reach:
                    continue  # farther apart than two clearance holes reach: copper may be missing for another cause
                steps = max(1, math.ceil(span / REFPLANE_STEP_MM))
                if all(under([ref], (a.at[0] + (b.at[0] - a.at[0]) * k / steps,
                                     a.at[1] + (b.at[1] - a.at[1]) * k / steps)) is None for k in range(steps + 1)):
                    parent[root(i)] = root(j)
        groups: dict[int, list[Pad]] = defaultdict(list)
        for i, h in enumerate(perforating):
            groups[root(i)].append(h)
        for group in groups.values():
            if len(group) < 2:
                continue
            spacing = min(math.dist(a.at, b.at) for i, a in enumerate(group) for b in group[:i])
            extent = max(math.dist(a.at, b.at) for i, a in enumerate(group) for b in group[:i])
            first = min(group, key=lambda h: h.at)
            out.findings.append(Finding(name(ref), (out.net, *sorted(h.label for h in group)),
                                        f"{len(group)} clearance holes merge into one slot {extent:.2f} mm long "
                                        f"under the trace, holes {spacing:.2f} mm apart", at=first.at,
                                        measured=spacing))


def _open_islands(board: Board, filled: dict) -> list[Finding]:
    """Islands of a filled pour that no pad, via or trace of its net touches."""
    findings = []
    for layer, pours in filled.items():
        for _k, pour, _at in pours:
            if pour.net is None:
                continue
            shapes = [p.shape for p in board.pads if p.net == pour.net and p.on(layer) and (p.drilled or not p.via)]
            shapes += [s.shape for s in board.segments if s.net == pour.net and s.layer == layer]
            touched = {i for shape in shapes for i in pour.fill.islands_of(shape, CONTACT_TOLERANCE_MM)}
            first: dict[int, tuple[float, float]] = {}
            for row in sorted(pour.fill.rows):
                for x0, x1, island in pour.fill.rows[row]:
                    first.setdefault(island, ((x0 + x1) / 2.0, pour.fill.top - row * pour.fill.pitch))
            findings += [Finding(board.layer_name(layer), (pour.net, f"island {i}"),
                                 "poured island that no copper of its net touches: an open island", at=at)
                         for i, at in sorted(first.items()) if i not in touched]
    return sorted(findings, key=Finding.sort_key)
