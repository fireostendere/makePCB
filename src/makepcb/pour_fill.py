"""The copper of DipTrace's pours computed here, as Objects > Update All Copper Pours lays it, so a
board is judged the moment its traces change, without a refill in the CAD and a save.

DipTrace draws a pour with a pen LineWidth wide. Where the pen may go: inside the pour outline and
the board, half a pen inside them (the copper reaches the outline itself), and Clearance plus half
a pen away from copper and holes of other nets, from the thermally relieved pads of its own net and
from the outline of every pour of another net that pours before it, poured or not. Islands are the
parts of that region that touch, found on rows finer than the hatch: a sliver no hatch line crosses
still joins two parts. IslandConnection takes away the islands no copper of the net reaches
directly or by a spoke, IslandRegion those whose copper is under MinimumArea. A thermally relieved
pad gets a spoke along each of its own axes whose end the copper covers. What is kept is written
as DipTrace saves it (board_reader.Fill): hatch lines a hair closer than they are wide, each
tagged with its island, and the spokes.

Measured against a 4-layer board DipTrace 5.3 refilled, 13 poured pours: where the pen goes agrees
to 0.9986 of the area (intersection over union), the hatch lines to 0.995, and all gates give the
same findings but one REFPLANE gap 0.05 mm shorter. Facts taken from that board: BoardClearance is
not applied (SnapToBoard="N"); copper keeps 3.4 um more than Clearance; a later pour keeps clear of
an earlier pour's whole outline, not of its copper; pours of a layer pour lowest Priority first,
the smaller outline first on a tie. shortcut: a hatched pour (Type="Hatch") is filled solid, a
"2 spoke" style gets four spokes and a copper shape in a pattern is no obstacle; extend when a
board has one of them.
"""

from __future__ import annotations

import dataclasses
import math
from collections import defaultdict

from easyeda_conv.board_reader import Board, Fill, Pad, Pour
from easyeda_conv.geom import Point, Shape, box_of, polygon_area

from .mains import of

SUBROWS = 4  # rows per hatch pitch: where the pen can go is followed this finely
DIPTRACE_MARGIN_MM = 0.0034  # DipTrace keeps copper this much farther than the clearance
HATCH_END_MM = 0.0205  # and ends each hatch line this much short of where the pen could go

Span = tuple[float, float]


def _inside(poly: tuple[Point, ...], y: float) -> list[Span]:
    """The row's intervals inside a polygon (even-odd)."""
    xs = []
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        if (y0 <= y < y1) or (y1 <= y < y0):
            xs.append(x0 + (y - y0) * (x1 - x0) / (y1 - y0))
    xs.sort()
    return [(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2)]


def _capsule(a: Point, b: Point, r: float, y: float) -> Span | None:
    """The row's interval within r of segment ab (a capsule is convex: one interval)."""
    (ax, ay), (bx, by) = a, b
    lo, hi = math.inf, -math.inf
    for cx, cy in (a, b):  # the round ends
        d = y - cy
        if -r < d < r:
            h = math.sqrt(r * r - d * d)
            lo, hi = min(lo, cx - h), max(hi, cx + h)
    dx, dy = bx - ax, by - ay
    if dy == 0.0:
        if -r < y - ay < r:
            lo, hi = min(lo, ax, bx), max(hi, ax, bx)
    else:  # the band beside the segment: near its line, and between the normals at its ends
        length = math.hypot(dx, dy)
        mid = ax + (y - ay) * dx / dy
        half = r * length / abs(dy)
        blo, bhi = mid - half, mid + half
        if dx != 0.0:
            p0 = ax - (y - ay) * dy / dx
            p1 = ax + (length * length - (y - ay) * dy) / dx
            blo, bhi = max(blo, min(p0, p1)), min(bhi, max(p0, p1))
        elif not 0.0 <= (y - ay) / dy <= 1.0:
            blo, bhi = math.inf, -math.inf
        if blo < bhi:
            lo, hi = min(lo, blo), max(hi, bhi)
    return (lo, hi) if lo < hi else None


def _grown(shape: Shape, grow: float, y: float, out: list[Span]) -> None:
    """Adds the row's intervals within `grow` of the shape's copper."""
    r = shape.radius + grow
    pts = shape.points
    if shape.filled and len(pts) > 2:
        out += _inside(pts, y)
        edges = zip(pts, pts[1:] + pts[:1])
    else:
        edges = zip(pts, pts[1:]) if len(pts) > 1 else ((pts[0], pts[0]),)
    for a, b in edges:
        if min(a[1], b[1]) - r < y < max(a[1], b[1]) + r:
            found = _capsule(a, b, r, y)
            if found is not None:
                out.append(found)


def _minus(keep: list[Span], cut: list[Span]) -> list[Span]:
    if not cut:
        return keep
    cut.sort()
    out = []
    for lo, hi in keep:
        x = lo
        for clo, chi in cut:
            if chi <= x:
                continue
            if clo >= hi:
                break
            if clo > x:
                out.append((x, clo))
            x = chi
            if x >= hi:
                break
        if x < hi:
            out.append((x, hi))
    return out


def _clip(a: list[Span], b: list[Span]) -> list[Span]:
    return [(max(lo, blo), min(hi, bhi)) for lo, hi in a for blo, bhi in b if min(hi, bhi) > max(lo, blo)]


class _Rows:
    """Intervals on the rows of a pour: row k at y = top - k * pitch, k = 0..last."""

    def __init__(self, top: float, pitch: float, last: int, box: tuple[float, float, float, float]) -> None:
        self.top, self.pitch, self.last, self.box = top, pitch, last, box
        self.at: dict[int, list[Span]] = defaultdict(list)

    def span(self, y0: float, y1: float) -> range:
        """The rows between the heights y0 and y1."""
        return range(max(0, math.ceil((self.top - y1) / self.pitch)),
                     min(self.last, math.floor((self.top - y0) / self.pitch)) + 1)

    def add(self, shape: Shape, grow: float) -> None:
        x0, y0, x1, y1 = shape.box
        if x0 - grow > self.box[2] or x1 + grow < self.box[0]:
            return
        for k in self.span(y0 - grow, y1 + grow):
            _grown(shape, grow, self.top - k * self.pitch, self.at[k])


def _spoked(pad: Pad, pour: Pour) -> bool:
    """A pad of the pour's net that joins it by spokes, not directly."""
    if pad.via:
        return not pour.via_direct and "spoke" in pour.spoke.casefold()
    # shortcut: a pad set never to join ("none") is filled as if joined solid; model its clearance if a board uses one
    if joint := pad.pour_joints.get(pour.layer, pad.pour_joints.get(-1)):
        return "spoke" in joint.casefold()
    return "spoke" in (pour.spoke if pad.through else pour.smd_spoke).casefold()


def _reach(shape: Shape, centre: Point, u: Point) -> float:
    """How far the shape's copper reaches from its centre along the unit vector u."""
    return max((p[0] - centre[0]) * u[0] + (p[1] - centre[1]) * u[1] for p in shape.points) + shape.radius


def pour_copper(board: Board, pour: Pour, earlier: list[Pour], every_row: bool = False) -> Fill:
    """The copper of one pour; `earlier`: the pours of its layer that pour before it. The rows
    are DipTrace's hatch lines; `every_row`: all the finer rows the islands are found on."""
    r = pour.line_width / 2.0
    gap = pour.clearance + DIPTRACE_MARGIN_MM + r  # from a pen centre to copper of another net
    box = box_of(pour.outline)
    # DipTrace's hatch lines lie a hair closer than they are wide, the first a pitch below the
    # top of where the pen can go; that top is row 0 here, and every SUBROWS-th row a hatch line
    hatch = pour.line_width - DIPTRACE_MARGIN_MM
    pitch = hatch / SUBROWS
    top = box[3] - r
    last = max(0, math.floor((top - box[1] - r) / pitch + 1e-9))
    cuts = _Rows(top, pitch, last, box)
    own = _Rows(top, pitch, last, box)  # the net's copper grown by the pen: what an island touches
    spoked: list[Pad] = []
    mine = pour.net is not None
    plated = {(p.at, p.hole) for p in board.pads if p.hole > 0.0}
    for pad in board.pads:
        if pad.via and not pad.drilled:  # a mark DipTrace does not drill is no copper
            continue
        if not pad.on(pour.layer):
            continue
        if mine and pad.net == pour.net:
            if _spoked(pad, pour):
                spoked.append(pad)
                cuts.add(pad.shape, gap)
            else:
                own.add(pad.shape, r)
        else:
            cuts.add(pad.shape, gap)
    for seg in board.segments:
        if seg.layer != pour.layer:
            continue
        if mine and seg.net == pour.net:
            own.add(seg.shape, r)
        else:
            cuts.add(seg.shape, gap)
    for at, size, _ in board.holes:
        if (at, size) not in plated:  # a plated hole is inside its pad's copper
            cuts.add(Shape((at,), size / 2.0), gap)
    for layers, area in board.keepouts:
        if layers is None or pour.layer in layers:
            cuts.add(area, r)
    for other in earlier:  # a pour of another net that pours first keeps all its outline
        if not (mine and other.net == pour.net):
            cuts.add(Shape(other.outline, filled=True), gap)
    if (rule := of(board)) is not None:        # the gap to the mains side, or from it to the rest
        copper = [(p.net, p.layers, p.shape) for p in board.pads if p.drilled or not p.via] + [(s.net, {s.layer}, s.shape) for s in board.segments]
        copper += [(p.net, {p.layer}, Shape(p.outline, filled=True)) for p in board.pours if p.net in rule.nets and pour.net not in rule.nets]
        for net, layers, shape in copper:
            asked = rule.asks(pour.net, net)
            if asked is not None and (asked[1] or layers is None or pour.layer in layers):
                cuts.add(shape, asked[0] + DIPTRACE_MARGIN_MM + r)
    board_edges = len(board.outline) > 2
    rims = [Shape((a, b)) for poly in ((pour.outline, board.outline) if board_edges else (pour.outline,))
            for a, b in zip(poly, poly[1:] + poly[:1])]
    for rim in rims:  # the copper edge reaches the outline: the pen centre keeps half a pen off it
        cuts.add(rim, r)
    spans: dict[int, list[Span]] = {}
    for k in range(last + 1):
        y = top - k * pitch
        keep = _inside(pour.outline, y)
        if board_edges:
            keep = _clip(keep, _inside(board.outline, y))
        found = _minus(keep, cuts.at.get(k, []))
        if found:
            spans[k] = found
    # islands: spans that overlap in neighbouring rows. DipTrace finds them on the exact outline
    # of where the pen goes, not on its hatch: a sliver no hatch line crosses still joins.
    parent: dict[tuple[int, int], tuple[int, int]] = {}

    def find(i: tuple[int, int]) -> tuple[int, int]:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for k, row in spans.items():
        above = spans.get(k - 1, [])
        j = 0
        for i, (lo, hi) in enumerate(row):
            parent[k, i] = (k, i)
            while j < len(above) and above[j][1] <= lo:
                j += 1
            for jj in range(j, len(above)):
                if above[jj][0] >= hi:
                    break
                parent[find((k, i))] = find((k - 1, jj))
    islands: dict[tuple[int, int], dict[int, list[Span]]] = defaultdict(lambda: defaultdict(list))
    for k, row in spans.items():
        for i, span in enumerate(row):
            islands[find((k, i))][k].append(span)
    # an island the net's own copper reaches, directly or by a spoke, is connected
    joined: set[tuple[int, int]] = set()
    for k, hits in own.at.items():
        for i, (lo, hi) in enumerate(spans.get(k, ())):
            if any(hlo < hi and lo < hhi for hlo, hhi in hits):
                joined.add(find((k, i)))

    def island_near(p: Point) -> tuple[int, int] | None:
        """The island whose copper covers the point: a pen centre within half a pen of it."""
        best: tuple[float, tuple[int, int]] | None = None
        for k in own.span(p[1] - r, p[1] + r):
            dy = top - k * pitch - p[1]
            for i, (lo, hi) in enumerate(spans.get(k, ())):
                d = math.hypot(max(lo - p[0], 0.0, p[0] - hi), dy)
                if d <= r and (best is None or d < best[0]):
                    best = (d, find((k, i)))
        return best[1] if best else None

    spokes: list[tuple[Shape, tuple[int, int]]] = []
    for pad in spoked:
        width = pour.spoke_width if pad.through or pad.via else pour.smd_spoke_width
        turn = pad.angle + (math.pi / 4.0 if "45" in pour.spoke else 0.0)
        for u in [(math.cos(turn + q * math.pi / 2.0), math.sin(turn + q * math.pi / 2.0)) for q in range(4)]:
            # a spoke runs to where the pen could go and stays where copper covers its end
            length = _reach(pad.shape, pad.at, u) + gap
            end = (pad.at[0] + u[0] * length, pad.at[1] + u[1] * length)
            island = island_near(end)
            if island is not None:
                spokes.append((Shape((pad.at, end), width / 2.0), island))
                joined.add(island)
    kept = {i for i, at in islands.items() if not (pour.drop_unconnected and i not in joined)
            and not (pour.drop_small and _small(at, r, pitch, pour.min_area))}
    number: dict[tuple[int, int], int] = {}
    rows: dict[int, list[tuple[float, float, int]]] = {}
    step, end = (1, 0.0) if every_row else (SUBROWS, HATCH_END_MM)
    for k in range(step, last + 1, step):
        row = [(lo + end, hi - end, number.setdefault(find((k, i)), len(number)))
               for i, (lo, hi) in enumerate(spans.get(k, ())) if find((k, i)) in kept and hi - lo > 2 * end]
        if row:
            rows[k // step - 1] = row
    return Fill(top - step * pitch, step * pitch, r, rows,
                [(spoke, number.setdefault(i, len(number))) for spoke, i in spokes if i in kept],
                pour.line_width)


def _small(rows: dict[int, list[Span]], r: float, pitch: float, least: float) -> bool:
    """Is the copper the pen lays along these rows under `least` mm2? DipTrace's MinimumArea is
    of the copper, not of where the pen goes: a 0.4 mm2 strip of pen centres is a kept island."""
    if sum(hi - lo for spans in rows.values() for lo, hi in spans) * pitch >= least:
        return False
    reach = math.ceil(r / pitch)
    total = 0.0
    for k in range(min(rows) - reach, max(rows) + reach + 1):
        laid = []
        for j in range(k - reach, k + reach + 1):
            d = (j - k) * pitch
            if j in rows and d * d < r * r:
                h = math.sqrt(r * r - d * d)
                laid += [(lo - h, hi + h) for lo, hi in rows[j]]
        laid.sort()
        end = -math.inf
        for lo, hi in laid:
            total += max(0.0, hi - max(lo, end)) * pitch
            end = max(end, hi)
    return total < least


def refill(board: Board, nets: set[str] | None = None) -> Board:
    """The board with the copper of every poured pour computed here, the pours of a layer in the
    order DipTrace pours them. `nets`: only the pours of these nets are poured again (a pour keeps
    clear of the outlines of those poured before it, not of their copper, so the others' fill is
    not needed); the rest keep the fill they have."""
    pours = list(board.pours)
    done: dict[int, list[Pour]] = defaultdict(list)
    for k in sorted(range(len(pours)), key=lambda k: (pours[k].priority, _area(pours[k]))):
        pour = pours[k]
        if pour.poured and len(pour.outline) > 2 and pour.layer in board.layers \
                and (nets is None or pour.net in nets):
            pours[k] = dataclasses.replace(pour, fill=pour_copper(board, pour, done[pour.layer]))
        if len(pour.outline) > 2:
            done[pour.layer].append(pour)
    return dataclasses.replace(board, pours=pours)


def _area(pour: Pour) -> float:
    return polygon_area(pour.outline) if len(pour.outline) > 2 else 0.0
