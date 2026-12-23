"""Plane geometry for the gates: one shape type, exact distances, a grid index.

Standard library only, so the gates give the same answer with and without Shapely.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

Point = tuple[float, float]
Box = tuple[float, float, float, float]


def box_of(points: Iterable[Point], pad: float = 0.0) -> Box:
    xs, ys = zip(*points, strict=True)
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def box_union(boxes: Iterable[Box]) -> Box:
    x0, y0, x1, y1 = zip(*boxes, strict=True)
    return (min(x0), min(y0), max(x1), max(y1))


def box_gap(a: Box, b: Box) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def box_inside(inner: Box, outer: Box, tol: float = 1e-6) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] >= outer[1] - tol
        and inner[2] <= outer[2] + tol
        and inner[3] <= outer[3] + tol
    )


def point_segment_distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    if length2 == 0.0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _cross(o: Point, a: Point, b: Point) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def segments_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    """True when the two segments properly cross (not a touch, not collinear)."""
    d1, d2, d3, d4 = _cross(c, d, a), _cross(c, d, b), _cross(a, b, c), _cross(a, b, d)
    return d1 * d2 < 0 and d3 * d4 < 0


def segment_distance(a: Point, b: Point, c: Point, d: Point) -> float:
    if segments_cross(a, b, c, d):
        return 0.0
    return min(
        point_segment_distance(a, c, d),
        point_segment_distance(b, c, d),
        point_segment_distance(c, a, b),
        point_segment_distance(d, a, b),
    )


def collinear_overlap(a: Point, b: Point, c: Point, d: Point, tol: float) -> float:
    """Length the two segments share along one line, 0 when they are not collinear."""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    if length == 0.0 or math.hypot(d[0] - c[0], d[1] - c[1]) == 0.0:
        return 0.0
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    if any(abs((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) > tol for p in (c, d)):
        return 0.0
    t0, t1 = sorted(((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) for p in (c, d))
    return max(0.0, min(length, t1) - max(0.0, t0))


def point_in_polygon(p: Point, polygon: Sequence[Point]) -> bool:
    inside = False
    for (x0, y0), (x1, y1) in zip(polygon, [*polygon[1:], polygon[0]], strict=True):
        if (y0 > p[1]) != (y1 > p[1]) and p[0] < x0 + (p[1] - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def signed_area(polygon: Sequence[Point]) -> float:
    """Above 0 where the points go round counter-clockwise."""
    return sum(
        x0 * y1 - x1 * y0
        for (x0, y0), (x1, y1) in zip(polygon, [*polygon[1:], polygon[0]], strict=True)
    ) / 2.0


def polygon_area(polygon: Sequence[Point]) -> float:
    return abs(signed_area(polygon))


def stroke(a: Point, b: Point, r: float) -> tuple[Point, ...]:
    """The area a round pen of radius r covers from a to b."""
    turn = math.atan2(b[1] - a[1], b[0] - a[0])
    ends = ((at, start + math.pi * i / 12) for at, start in ((b, turn - math.pi / 2), (a, turn + math.pi / 2)) for i in range(13))
    return tuple((x + r * math.cos(t), y + r * math.sin(t)) for (x, y), t in ends)


CUT = 0.01  # mm: EasyEDA takes an outline with a cut without width, or with rings for holes, for the whole area


def _crossings(ring: Sequence[Point], y: float) -> list[tuple[Point, int]]:
    """Where a horizontal line crosses the edges of a ring, and which edges."""
    return [((a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]), y), k)
            for k, (a, b) in enumerate(zip(ring, [*ring[1:], ring[0]], strict=True)) if (a[1] > y) != (b[1] > y)]


def keyholed(ring: Sequence[Point], holes: Iterable[Sequence[Point]]) -> list[Point]:
    """One ring for an area with holes: a narrow cut leads from the outline into each hole. A hole no higher than two
    cuts is left out."""
    ring = list(ring) if signed_area(ring) > 0 else list(ring)[::-1]
    for hole in sorted(holes, key=lambda h: -max(x for x, _ in h)):
        hole = list(hole)[::-1] if signed_area(hole) > 0 else list(hole)
        i = max(range(len(hole)), key=lambda k: hole[k][0])
        y, low, high = hole[i][1], min(p[1] for p in hole), max(p[1] for p in hole)
        if high - low <= 2 * CUT:
            continue
        # the cut's two sides, off the corner's own height: neighbours in a row have their corners there too
        for lower, upper in ((y + a * CUT, y + b * CUT) for a, b in ((1, 2), (-2, -1), (5, 6), (-6, -5), (.5, .75), (-.75, -.5))):
            if not low < lower < upper < high:
                continue
            (into, m), (out, n) = (max(_crossings(hole, side)) for side in (lower, upper))
            around = [into, *[*hole[m + 1:], *hole[:m + 1]][:(n - m) % len(hole) or len(hole)], out]  # clockwise, the long way
            ends = [min(((p, k) for p, k in _crossings(ring, q[1]) if p[0] >= q[0] - 1e-9), default=None) for q in (around[0], around[-1])]
            if ends[0] is None or ends[1] is None:
                raise ValueError("a hole that is not inside its outline")
            (into, k), (out, n) = ends[0], ends[1]
            rest = [*ring[k + 1:], *ring[:k + 1]]  # from the end of the edge the cut leaves by
            skipped = (n - k) % len(ring)
            if all(around[0][1] - 1e-9 <= p[1] <= around[-1][1] + 1e-9 for p in rest[:skipped]):
                ring = [out, *rest[skipped:], into, *around]
                break
        else:
            raise ValueError("no room for a cut from the outline into a hole")
    return ring


def merged(shapes: Sequence[Sequence[Sequence[Point]]]) -> list[list[Point]]:
    """The outlines of the area some shapes cover together: counter-clockwise around it, clockwise around holes.
    A shape is its rings; what lies in an odd number of them belongs to it."""
    spot = lambda p: (round(p[0], 6), round(p[1], 6))  # noqa: E731
    lines = {(min(a, b), max(a, b)) for shape in shapes for ring in shape
             for a, b in zip(map(spot, ring), map(spot, [*ring[1:], ring[0]]), strict=True) if a != b}
    pieces: set[tuple[Point, Point]] = set()
    ordered = sorted(lines)
    cuts: dict[tuple[Point, Point], set[Point]] = {line: {*line} for line in ordered}
    for i, (a, b) in enumerate(ordered):
        for c, d in ordered[i + 1:]:
            if c[0] > b[0] + 1e-6:
                break
            if min(c[1], d[1]) > max(a[1], b[1]) + 1e-6 or max(c[1], d[1]) < min(a[1], b[1]) - 1e-6:
                continue
            for p, (q, r) in ((a, (c, d)), (b, (c, d)), (c, (a, b)), (d, (a, b))):
                if point_segment_distance(p, q, r) < 1.5e-6:
                    cuts[q, r].add(p)
            den = (b[0] - a[0]) * (d[1] - c[1]) - (b[1] - a[1]) * (d[0] - c[0])
            if abs(den) > 1e-15:
                t = ((c[0] - a[0]) * (d[1] - c[1]) - (c[1] - a[1]) * (d[0] - c[0])) / den
                u = ((c[0] - a[0]) * (b[1] - a[1]) - (c[1] - a[1]) * (b[0] - a[0])) / den
                if 0 <= t <= 1 and 0 <= u <= 1:
                    p = spot((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
                    cuts[a, b].add(p)
                    cuts[c, d].add(p)
    for (a, b), on in cuts.items():
        row = sorted(on, key=lambda p: math.dist(a, p))
        pieces |= {(min(p, q), max(p, q)) for p, q in zip(row, row[1:]) if p != q}

    def covered(p: Point) -> bool:
        return any(sum(point_in_polygon(p, ring) for ring in shape) % 2 for shape in shapes)

    onward: dict[Point, list[Point]] = {}
    for a, b in pieces:
        step = 4e-6 / math.dist(a, b)
        middle, side = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), ((a[1] - b[1]) * step, (b[0] - a[0]) * step)
        left, right = (covered((middle[0] + s * side[0], middle[1] + s * side[1])) for s in (1, -1))
        if left != right:
            onward.setdefault(a if left else b, []).append(b if left else a)
    rings: list[list[Point]] = []
    while onward:
        ring = [next(iter(onward))]
        while ring[-1] in onward and (len(ring) == 1 or ring[-1] != ring[0]):
            here = ring[-1]
            back = math.atan2(ring[-2][1] - here[1], ring[-2][0] - here[0]) if len(ring) > 1 else 0.0
            # where rings meet in one point each goes its own way: the sharpest turn to the right of where it came from
            to = max(onward[here], key=lambda q: (math.atan2(q[1] - here[1], q[0] - here[0]) - back) % (2 * math.pi))
            onward[here].remove(to)
            if not onward[here]:
                del onward[here]
            ring.append(to)
        if len(ring) > 3:
            rings.append(ring[:-1])
    return rings


@dataclass(frozen=True)
class Shape:
    """A polyline swept by a disc of `radius`; `filled` closes it into an area.

    One point with a radius is a round pad or via, two points a wire, pin or trace,
    a filled ring a rectangle, polygon, pad or text box.
    """

    points: tuple[Point, ...]
    radius: float = 0.0
    filled: bool = False
    box: Box = field(init=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "box", box_of(self.points, self.radius))

    def edges(self) -> Iterator[tuple[Point, Point]]:
        pts = self.points
        if len(pts) == 1:
            yield pts[0], pts[0]
            return
        yield from zip(pts, pts[1:], strict=False)
        if self.filled and len(pts) > 2:
            yield pts[-1], pts[0]

    def contains(self, p: Point) -> bool:
        return self.filled and len(self.points) > 2 and point_in_polygon(p, self.points)

    def centre(self) -> Point:
        return ((self.box[0] + self.box[2]) / 2.0, (self.box[1] + self.box[3]) / 2.0)


def rectangle(box: Box) -> Shape:
    x0, y0, x1, y1 = box
    return Shape(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), filled=True)


def distance(a: Shape, b: Shape) -> float:
    """Gap between two shapes in mm; 0 when they touch, cross or one holds the other."""
    if a.contains(b.points[0]) or b.contains(a.points[0]):
        return 0.0
    best = min(segment_distance(p, q, r, s) for p, q in a.edges() for r, s in b.edges())
    return max(0.0, best - a.radius - b.radius)


def nearest_point(a: Shape, b: Shape) -> Point:
    """A point of `a` close to `b`, for reporting where a conflict is."""
    best: tuple[float, Point] = (math.inf, a.points[0])
    for p, q in a.edges():
        for r, s in b.edges():
            for candidate, (u, v) in ((p, (r, s)), (q, (r, s)), (r, (p, q)), (s, (p, q))):
                d = point_segment_distance(candidate, u, v)
                if d < best[0]:
                    best = (d, candidate)
            if segments_cross(p, q, r, s):
                den = (q[0] - p[0]) * (s[1] - r[1]) - (q[1] - p[1]) * (s[0] - r[0])
                t = ((r[0] - p[0]) * (s[1] - r[1]) - (r[1] - p[1]) * (s[0] - r[0])) / den
                return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
    return best[1]


def transform(
    p: Point, *, at: Point = (0.0, 0.0), angle: float = 0.0, flip_x: bool = False,
    flip_y: bool = False,
) -> Point:
    """Flip in the local frame, rotate counter-clockwise by `angle` radians, then move."""
    x = -p[0] if flip_x else p[0]
    y = -p[1] if flip_y else p[1]
    c, s = math.cos(angle), math.sin(angle)
    return (at[0] + x * c - y * s, at[1] + x * s + y * c)


class Grid:
    """Uniform grid over boxes: candidates whose box may be within `reach` of a query."""

    def __init__(self, cell: float) -> None:
        self.cell = cell
        self._cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._boxes: list[Box] = []

    def _span(self, box: Box, reach: float) -> Iterator[tuple[int, int]]:
        c = self.cell
        for i in range(math.floor((box[0] - reach) / c), math.floor((box[2] + reach) / c) + 1):
            for j in range(math.floor((box[1] - reach) / c), math.floor((box[3] + reach) / c) + 1):
                yield i, j

    def add(self, box: Box) -> int:
        index = len(self._boxes)
        self._boxes.append(box)
        for key in self._span(box, 0.0):
            self._cells[key].append(index)
        return index

    def near(self, box: Box, reach: float) -> list[int]:
        found = {i for key in self._span(box, reach) for i in self._cells.get(key, ())}
        return sorted(i for i in found if box_gap(box, self._boxes[i]) <= reach)


def opened(ring: Sequence[Point]) -> list[Point]:
    """The ring with its cuts without width opened: KiCad keeps an area with holes as such a ring."""
    if len({*ring}) == len(ring):
        return list(ring)
    rings = sorted(merged([[ring]]), key=signed_area)
    return keyholed(rings[-1], rings[:-1]) if len(rings) > 1 and all(signed_area(r) < -1e-6 for r in rings[:-1]) else list(ring)
