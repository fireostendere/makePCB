"""One reading of a board file that every board gate shares.

Conventions: a pad is rotated by its own ``Angle``, moved to its place in the pattern,
mirrored in X for a bottom-side component, rotated counter-clockwise by the component's
``Angle`` (radians) and moved to the component. The rotation sense was checked against
DipTrace 5.3's own PDF export of the reference board; the bottom-side mirror is the
convention of this repository's adapters and has no native sample here. A trace point
carries the layer and width of the segment that ends in it and the via that sits on it.
A marking offset is in board axes, it does not turn with the component.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

from .xml_load import Export, load_export
from .geom import Point, Shape, box_of, distance, point_in_polygon, rectangle, transform
from .text import HEIGHT_MM_PER_PT, block_size, marking_anchor, marking_size, text_corners

ELLIPSE_SIDES = 24  # a non-round ellipse pad becomes a polygon of this many sides
MIRROR_ATTRIBUTES = ("Mirror", "Mirrored", "TextMirror", "Flip", "HorzFlip")
DEFAULT_LINE_MM = 0.127  # a drawn shape without LineWidth


ARC_CHORD_DEG = 10.0     # an arc is read as chords of at most this turn: 0.4 % of its radius off the true line


def _arc(a: Point, m: Point, b: Point) -> list:
    """The arc from a through m to b as [its length, a, ..., b]; three points in a line are a straight run."""
    d = 2.0 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-9:
        return [math.dist(a, m) + math.dist(m, b), a, m, b]
    sq = [p[0] ** 2 + p[1] ** 2 for p in (a, m, b)]
    cx = (sq[0] * (m[1] - b[1]) + sq[1] * (b[1] - a[1]) + sq[2] * (a[1] - m[1])) / d
    cy = (sq[0] * (b[0] - m[0]) + sq[1] * (a[0] - b[0]) + sq[2] * (m[0] - a[0])) / d
    radius = math.dist(a, (cx, cy))
    start = math.atan2(a[1] - cy, a[0] - cx)
    turn = 1.0 if d > 0 else -1.0                      # counter-clockwise when a, m, b turn left
    sweep = ((math.atan2(b[1] - cy, b[0] - cx) - start) * turn) % math.tau
    steps = max(2, math.ceil(math.degrees(sweep) / ARC_CHORD_DEG))
    inner = [(cx + radius * math.cos(start + turn * sweep * k / steps),
              cy + radius * math.sin(start + turn * sweep * k / steps)) for k in range(1, steps)]
    return [radius * sweep, a, *inner, b]


def _f(element: ET.Element, name: str, default: float = 0.0) -> float:
    raw = element.get(name)
    if raw is None or raw == "":
        return default
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"<{element.tag} {name}> is not a finite number")
    return value


def _points(element: ET.Element) -> list[Point]:
    return [(_f(p, "X"), _f(p, "Y")) for p in element.findall("Points/Point")]



SPOKE_STYLES = {"0": "Direct", "1": "2 spoke 90", "2": "2 spoke", "3": "4 spoke 45", "4": "4 spoke"}


def _joint(element: ET.Element) -> str:
    """A pad's <CustomSpoke>: Type 2 is "none" (not joined), Type 1 the style of its Spoke (DipTrace XML 4.18.1.15.4.1)."""
    return "none" if element.get("Type") == "2" else SPOKE_STYLES.get(element.get("Spoke") or "", "4 spoke")

def _fill(element: ET.Element | None, line_width: float) -> Fill | None:
    """<Fill>: <L> holds "x1 y1 x2 y2 island" per hatch line, <S> "x1 y1 x2 y2 width island"
    per spoke, <P r="island"> "x y x y ..." the line round each island and round each hole in it
    (DipTrace 5.3; seen on boards it poured and saved itself). Every one of them is drawn with the
    pour's line width: the copper edge lies half a line outside the <P> line (a 2.0 mm pad, a
    0.35 mm clearance: its hole's <P> runs 1.454 mm from the pad's centre)."""
    if element is None:
        return None
    lines = [float(v) for v in (element.findtext("L") or "").split()]
    spokes = [float(v) for v in (element.findtext("S") or "").split()]
    if len(lines) < 5 or len(lines) % 5 or len(spokes) % 6:
        return None
    ys = sorted({lines[i + 1] for i in range(0, len(lines), 5)}, reverse=True)
    pitch = min((a - b for a, b in zip(ys, ys[1:], strict=False)), default=0.0)
    rows: dict[int, list[tuple[float, float, int]]] = {}
    for i in range(0, len(lines), 5):
        x0, y, x1, _, island = lines[i:i + 5]
        row = round((ys[0] - y) / pitch) if pitch > 0.0 else 0
        rows.setdefault(row, []).append((min(x0, x1), max(x0, x1), int(island)))
    outlines = []
    for ring in element.findall("P"):
        values = [float(v) for v in (ring.text or "").split()]
        points = list(zip(values[0::2], values[1::2], strict=False))
        if len(points) > 1:   # a closed ring repeats its first point; a piece of an outline does not
            outlines.append((tuple(points), int(float(ring.get("r") or -1))))
    return Fill(ys[0], pitch, max(line_width, pitch) / 2.0, rows,
                [(Shape(((spokes[i], spokes[i + 1]), (spokes[i + 2], spokes[i + 3])),
                        spokes[i + 4] / 2.0), int(spokes[i + 5]))
                 for i in range(0, len(spokes), 6)], line_width, outlines)


def _packed_fills(text: str | None) -> dict[str, ET.Element]:
    """<CopperPourFillsZ>, the form DipTrace 5 saves by default: the same fill as <CopperPourFills>,
    as base64 of a raw deflate stream of text lines. "F id" opens a pour; "L n" is followed by n
    hatch lines of five numbers, "S n" by n spokes of six, "P island n" by n points. Returns the
    <Fill> elements _fill() reads; a text that does not unpack gives none (the fill is computed)."""
    fills: dict[str, ET.Element] = {}
    try:
        lines = zlib.decompress(base64.b64decode((text or "").strip()), -15).decode().split("\n")
    except (ValueError, zlib.error):
        return fills
    fill = None
    for line in lines:
        kind, _, rest = line.partition(" ")
        if kind == "F":
            fill = fills[rest.strip()] = ET.Element("Fill", Id=rest.strip())
        elif fill is not None and kind in ("L", "S"):
            ET.SubElement(fill, kind).text = rest.partition(" ")[2]
        elif fill is not None and kind == "P":
            island, _, points = rest.partition(" ")
            ET.SubElement(fill, "P", r=island).text = points.partition(" ")[2]
    return fills


@dataclass
class Pad:
    owner: str  # RefDes; "via" for a via
    number: str
    net: str | None
    layers: frozenset[int] | None  # None: every copper layer
    shape: Shape
    at: Point
    hole: float = 0.0
    via: bool = False
    paste: tuple[Shape, ...] = ()  # stencil openings in board axes; () for none
    drilled: bool = True  # False: a via mark on a trace point where the layer does not change
    trace: int | None = None  # the trace a via sits on (None: a static via or a pad)
    internal: int = -1  # pads of one part with the same group are joined inside it (InternalConnection)
    angle: float = 0.0  # radians from the board's X axis to the pad's own (thermal spokes follow it)
    copper: bool = False  # a copper shape drawn on a copper layer (Layer="Signal/Plane"), no part's pad
    # the pad's own pour joint where it overrides the pour's (DipTrace <CustomSpokes>): copper layer (-1: every layer) ->
    # "none" (Type 2, never joined), or the spoke style of Type 1 ("Direct", "4 spoke", ...); a layer not named: the pour's
    pour_joints: dict[int, str] = field(default_factory=dict)

    # DipTrace MCP uses a conservative sharp-corner envelope for rounded rectangles.
    # Only routing uses that envelope; pours and acceptance see the real pad.
    routing_envelope: Shape | None = None

    @property
    def part(self) -> bool:
        """A pad of a part: not a via, not a drawn copper shape."""
        return not self.via and not self.copper

    @property
    def through(self) -> bool:
        return self.layers is None

    @property
    def label(self) -> str:
        if self.via:
            return f"via {self.net or 'no net'} ({self.at[0]:.2f}, {self.at[1]:.2f})"
        if self.copper:
            return f"copper shape #{self.number} {self.net or 'no net'}"
        return f"{self.owner} pad {self.number}"

    def on(self, layer: int) -> bool:
        return self.layers is None or layer in self.layers


@dataclass
class Segment:
    net: str
    layer: int
    width: float
    a: Point
    b: Point
    trace: int
    arc: bool = False
    arc_length: float | None = None

    @property
    def shape(self) -> Shape:
        return Shape((self.a, self.b) if self.a != self.b else (self.a,), self.width / 2.0)

    @property
    def length(self) -> float:
        return self.arc_length if self.arc_length is not None else math.dist(self.a, self.b)

    @property
    def label(self) -> str:
        return f"trace {self.net} #{self.trace}"


@dataclass
class Turn:
    """A trace point where the layer changes."""

    net: str
    at: Point
    trace: int
    has_via: bool


@dataclass
class Fill:
    """The copper DipTrace poured for one pour, as it saves it: hatch lines side by side, each
    with the number of the island it belongs to, and the spokes into thermally relieved pads."""

    top: float  # y of the first row of lines
    pitch: float
    half_line: float
    rows: dict[int, list[tuple[float, float, int]]]  # row -> (x from, x to, island)
    spokes: list[tuple[Shape, int]]
    line_width: float = 0.0  # the pour's line: every hatch line and island outline is this wide
    # (<P> line, island): a ring when it ends where it starts, else a piece of an outline
    outlines: list[tuple[tuple[Point, ...], int]] = field(default_factory=list)

    def island_at(self, p: Point) -> int | None:
        """The island whose copper covers the point."""
        if self.pitch <= 0.0:
            return None
        row = round((self.top - p[1]) / self.pitch)
        for near in (row, row - 1, row + 1):
            y = self.top - near * self.pitch
            if abs(p[1] - y) > self.half_line + 1e-6:
                continue
            for x0, x1, island in self.rows.get(near, ()):
                if x0 - self.half_line <= p[0] <= x1 + self.half_line:
                    return island
        return None

    def islands_of(self, shape: Shape, reach: float) -> set[int]:
        """Islands that cover a point of the shape or send a spoke into it."""
        found = {island for spoke, island in self.spokes
                 if spoke.box[0] - reach <= shape.box[2] and shape.box[0] <= spoke.box[2] + reach
                 and spoke.box[1] - reach <= shape.box[3] and shape.box[1] <= spoke.box[3] + reach
                 and distance(spoke, shape) <= reach}
        points = [shape.centre(), *shape.points]
        points += [((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0) for a, b in shape.edges()]
        return found | {i for i in map(self.island_at, points) if i is not None}


@dataclass
class Pour:
    net: str | None
    layer: int
    poured: bool
    spoke: str
    outline: tuple[Point, ...]
    fill: Fill | None = None  # None: the file does not hold the poured copper
    # What DipTrace pours by, from <CopperPour> (pour_fill.py makes the copper from these)
    priority: int = 0  # the pours of a layer pour lowest Priority first, then the smaller one
    clearance: float = 0.3  # to copper and holes of other nets
    line_width: float = 0.1  # the pen: no copper is narrower than this
    spoke_width: float = 0.3
    smd_spoke: str = ""  # what SMD pads join by: Spoke unless SMD_Separate="Y"
    smd_spoke_width: float = 0.3
    via_direct: bool = True  # vias join the copper directly, whatever Spoke says
    min_area: float = 0.0  # MinimumArea, mm2
    drop_small: bool = False  # IslandRegion: islands under min_area are taken away
    drop_unconnected: bool = False  # IslandConnection: islands no copper of the net reaches go


@dataclass
class BoardText:
    layer: str  # "Top Silk", "Bottom Assy", ...
    owner: str
    text: str
    shape: Shape  # the text box; one point when the place is unknown
    height: float | None  # visible height in mm
    angle: float
    mirrored: bool
    placed: bool  # False: DipTrace decides the place, the file does not hold it

    @property
    def label(self) -> str:
        return f'{self.owner} "{self.text}"' if self.owner != self.text else f'"{self.text}"'


@dataclass
class Board:
    path: Path
    source_sha256: str
    outline: tuple[Point, ...]
    layers: list[int]  # copper layer ids, top first
    layer_names: dict[int, str]
    pads: list[Pad]
    segments: list[Segment]
    turns: list[Turn]
    pours: list[Pour]
    texts: list[BoardText]
    strokes: list[tuple[str, Shape, str]]  # board-level silk and assembly graphics
    holes: list[tuple[Point, float, str]]  # centre, diameter, owner
    ratlines: int
    ratline_ends: list[tuple[Point, Point]]  # the two pad places of every ratline
    clearances: dict[int | None, dict[str, float]]  # layer (None: all) -> DRC values
    silk_clearance: float | None
    class_clearance: float | None
    stats: dict[str, Any]
    sizes: dict[int | None, dict[str, float]] = field(default_factory=dict)  # DRC/LaySizes
    parts: list[tuple[str, str]] = field(default_factory=list)  # (RefDes, Value), no vias
    # RefDes -> (pattern name, on the bottom side)
    footprints: dict[str, tuple[str, bool]] = field(default_factory=dict)
    # the file's differential pairs: (positive net, negative net, the gap DipTrace's DRC holds
    # between the two, DifClearance of the pair's class; 0 when it gives none)
    diff_pairs: list[tuple[str, str, float]] = field(default_factory=list)
    # keepouts on copper: (copper layers, None for all; the area), from <Shape Layer="* Keepout">
    keepouts: list[tuple[frozenset[int] | None, Shape]] = field(default_factory=list)
    # net -> (its DipTrace net class's name, the class's trace width: the width DipTrace and its router lay it at)
    net_classes: dict[str, tuple[str, float]] = field(default_factory=dict)
    # solder mask openings drawn on the board: (outer copper layer under the mask, the area), from
    # <Shape Layer="Top Mask"|"Bottom Mask">; pads' own openings are not in it
    mask_openings: list[tuple[int, Shape]] = field(default_factory=list)

    # Planes participate in DRC, connectivity and via clearance but are not trace targets.
    plane_layers: frozenset[int] = frozenset()
    # The XML can carry stricter limits than the reader's normalized aggregate
    # (e.g. several classes with the same maximum but different assignments).
    routing_policy_sha256: str = ""

    def layer_name(self, layer: int) -> str:
        return self.layer_names.get(layer) or f"layer {layer}"

    def silk_layer(self, layer_name: str) -> int | None:
        if not self.layers:
            return None
        return self.layers[-1] if layer_name.startswith("Bottom") else self.layers[0]


def _pad_shape(
    style: ET.Element | None, unknown: Counter[str]
) -> list[Point] | tuple[Point, Point, float]:
    """Local outline of a pad: a polygon, or (p, q, radius) for a round or obround one."""
    stack = style.find("MainStack") if style is not None else None
    if stack is None:
        unknown["no pad style"] += 1
        return [(-0.05, -0.05), (0.05, -0.05), (0.05, 0.05), (-0.05, 0.05)]
    w, h = _f(stack, "Width"), _f(stack, "Height")
    ox, oy = _f(stack, "XOff"), _f(stack, "YOff")
    kind = stack.get("Shape") or "?"
    if kind == "Polygon" and stack.find("Points") is not None:
        return [(x + ox, y + oy) for x, y in _points(stack)]
    if kind == "Obround" or (kind in ("Ellipse", "Round", "Circle") and abs(w - h) < 1e-9):
        r, half = min(w, h) / 2.0, abs(w - h) / 2.0
        along = (half, 0.0) if w >= h else (0.0, half)
        return ((ox - along[0], oy - along[1]), (ox + along[0], oy + along[1]), r)
    if kind in ("Ellipse", "Round", "Circle"):
        return [(ox + w / 2 * math.cos(2 * math.pi * i / ELLIPSE_SIDES),
                 oy + h / 2 * math.sin(2 * math.pi * i / ELLIPSE_SIDES))
                for i in range(ELLIPSE_SIDES)]
    if kind != "Rectangle":
        unknown[kind] += 1
    # Corner: the radius of a rounded rectangle in percent of its shorter side (a 2.24 x 2.22
    # land with Corner="11.2613" has the 0.25 mm corners of its IPC footprint)
    return rounded_rectangle(w, h, min(_f(stack, "Corner") / 100.0, 0.5) * min(w, h) if kind == "Rectangle" else 0.0, ox, oy)


def rounded_rectangle(w: float, h: float, r: float, ox: float = 0.0, oy: float = 0.0) -> list[Point]:
    """Outline of a rectangle round (ox, oy) with corners of radius r."""
    if r <= 1e-9:
        return [(ox - w / 2, oy - h / 2), (ox + w / 2, oy - h / 2), (ox + w / 2, oy + h / 2),
                (ox - w / 2, oy + h / 2)]
    ring: list[Point] = []
    for i, (sx, sy) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1))):
        cx, cy = ox + sx * (w / 2 - r), oy + sy * (h / 2 - r)
        start = math.pi + i * math.pi / 2  # each corner is a quarter turn, in five points
        turns = [start + k * math.pi / 8 for k in range(5)]
        ring += [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in turns]
    return ring


def _paste(
    style: ET.Element | None, local: list[Point] | tuple[Point, Point, float], side: str,
    shrink: float,
) -> list[list[Point] | tuple[Point, Point, float]]:
    """Stencil openings of an SMD pad in its own frame. <MaskPaste> on the pad style: "No
    Solder" none, "Segments" the <TopSegments>/<BotSegments> rectangles; otherwise the pad
    less the paste shrink (its CustomShrink, else the board's). Top/Bot is the side the pad
    sits on on the board: DipTrace 5.3 saves the segmented paste of the bottom-side FUSB302
    pads of the reference board under BotPaste."""
    masks = style.find("MaskPaste") if style is not None else None
    state = masks.get(f"{side}Paste") if masks is not None else None
    if state == "No Solder":
        return []
    if state == "Segments" and masks is not None:
        return [[(_f(i, "X1"), _f(i, "Y1")), (_f(i, "X2"), _f(i, "Y1")), (_f(i, "X2"), _f(i, "Y2")),
                 (_f(i, "X1"), _f(i, "Y2"))] for i in masks.findall(f"{side}Segments/Item")]
    if masks is not None and masks.get("CustomShrink"):
        shrink = _f(masks, "CustomShrink")
    if isinstance(local, tuple):
        return [(local[0], local[1], max(local[2] - shrink, 0.0))]
    if len(local) == 4:  # a rectangle, corners in order
        (x0, y0), (x1, y1) = local[0], local[2]
        sx, sy = math.copysign(shrink, x1 - x0), math.copysign(shrink, y1 - y0)
        return [[(x0 + sx, y0 + sy), (x1 - sx, y0 + sy), (x1 - sx, y1 - sy), (x0 + sx, y1 - sy)]]
    return [local]  # shortcut: rounded and polygon pads keep their own outline as the opening


def _stroke(element: ET.Element, place: Callable[[Point], Point]) -> Shape | None:
    """A drawn shape: a line or polyline as itself, a polygon as its area, a rectangle as its
    outline (DipTrace fills only FillRect), an obround (a pin-1 dot) as a capsule in its box,
    anything else (an arc, a filled rectangle) as its box, filled."""
    drawn = _points(element)
    if not drawn:
        return None
    # A line with no LineWidth is drawn 0.127 mm wide; a filled shape without one is its own size (DipTrace's own
    # PDF and DRC, 2026-12-08)
    kind = element.get("Type") or "?"
    width = _f(element, "LineWidth") if element.get("LineWidth") is not None or kind.startswith("Fill") \
        or kind == "Polygon" else DEFAULT_LINE_MM
    half = width / 2.0
    if kind in ("Line", "Polyline", "Polygon"):
        return Shape(tuple(place(p) for p in drawn), half, filled=kind == "Polygon")
    x0, y0, x1, y1 = box_of(drawn)
    if kind == "Rectangle":
        ring = rectangle((x0, y0, x1, y1)).points
        return Shape(tuple(place(p) for p in (*ring, ring[0])), half)
    if kind.endswith("Obround"):
        r, cx, cy = min(x1 - x0, y1 - y0) / 2.0, (x0 + x1) / 2.0, (y0 + y1) / 2.0
        ends = ((x0 + r, cy), (x1 - r, cy)) if x1 - x0 >= y1 - y0 else ((cx, y0 + r), (cx, y1 - r))
        return Shape(tuple(dict.fromkeys(place(p) for p in ends)), r + half)
    return Shape(tuple(place(p) for p in rectangle((x0, y0, x1, y1)).points), half, filled=True)


def _keepout(element: ET.Element, place: Callable[[Point], Point], under: bool,
             layers: list[int]) -> tuple[frozenset[int] | None, Shape] | None:
    """A keepout shape as an area: a line or polyline as itself, a polygon as its area,
    anything else (a rectangle, an obround) as its box."""
    layer, kind = element.get("Layer") or "", element.get("Type") or "?"
    drawn = _points(element)
    if not layers or not drawn or not layer.endswith("Keepout"):
        return None
    side = "Top" if layer.startswith("Top") else "Bottom" if layer.startswith("Bottom") else ""
    lay = element.get("LayId")
    if element.get("AllLayers") != "Y" and not side and lay is not None and int(lay) in layers:
        on = frozenset({int(lay)})   # a board's Route Keepout names its copper layer by LayId
    elif element.get("AllLayers") == "Y" or not side:  # a keepout of no named side keeps every layer
        on = None
    else:
        on = frozenset({layers[-1] if (side == "Bottom") != under else layers[0]})
    if kind not in ("Line", "Polyline", "Polygon"):
        drawn = list(rectangle(box_of(drawn)).points)
    return on, Shape(tuple(place(p) for p in drawn), _f(element, "LineWidth") / 2.0,
                     filled=kind not in ("Line", "Polyline"))


def _copper_shape(element: ET.Element, layers: list[int], nets: dict[str, str]) -> Pad | None:
    """Copper drawn on a copper layer (DipTrace: a board <Shape Layer="Signal/Plane" LayId=...>): a
    polygon or filled rectangle as its area, a line, polyline, rectangle or arc as a line of its
    width (an arc through its points), an obround as a capsule. Its net is NetId's; DipTrace may give
    none, and the shape then takes the net of the copper it touches."""
    drawn = _points(element)
    lay = element.get("LayId")
    if not drawn or not layers:
        return None
    on = None if element.get("AllLayers") == "Y" else frozenset({int(lay) if lay is not None else layers[0]})
    kind, half = element.get("Type") or "?", _f(element, "LineWidth") / 2.0
    if kind in ("Rectangle", "Arc"):
        corners = list(rectangle(box_of(drawn)).points) if kind == "Rectangle" else drawn
        shape = Shape(tuple(corners + corners[:1] if kind == "Rectangle" else corners), half)
    else:
        shape = _stroke(element, lambda p: p)
        if shape is None:
            return None
        if kind.startswith("Fill") and not kind.endswith("Obround"):
            shape = Shape(shape.points, shape.radius, filled=True)
    net = nets.get(element.get("NetId") or "") or None
    return Pad("copper shape", element.get("Id") or "?", net, on, shape, shape.centre(), copper=True)


def _flip_layer(layer: str) -> str:
    if layer.startswith("Top"):
        return "Bottom" + layer[3:]
    return "Top" + layer[6:] if layer.startswith("Bottom") else layer


def _mirrored(element: ET.Element) -> bool:
    return any(element.get(name) == "Y" for name in MIRROR_ATTRIBUTES)


def _text(element: ET.Element, layer: str, owner: str, place: Any, default_pt: float | None,
          extra_angle: float = 0.0) -> BoardText | None:
    lines = [t.text or "" for t in element.findall("TextLines/TextLine")]
    pts = _points(element)
    if not pts or not any(lines):
        return None
    points = _f(element, "FontSizeFloat") or _f(element, "FontSize") or default_pt
    size = block_size(lines, points or 0.0, _f(element, "LineSpacing", 1.0))
    if element.get("TextWidth"):
        size = (_f(element, "TextWidth"), size[1])  # DipTrace's own width of the block
    angle = _f(element, "Angle")
    corners = text_corners(pts[0], size, element.get("HorzAlign") or "Left",
                           element.get("VertAlign") or "Center", angle)
    return BoardText(layer, owner, " / ".join(lines), Shape(tuple(place(p) for p in corners),
                     filled=True), HEIGHT_MM_PER_PT * points if points else None,
                     angle + extra_angle, _mirrored(element), True)


def _routing_policy(board: ET.Element) -> str:
    """Keep class membership, actual settings and stack order through a CAD round trip.

    DRC results and calculated pour fills are invalidated by legitimate trace edits.
    Hash the inputs, not those outputs, XML indentation or attribute order.
    """
    def settings(node: ET.Element) -> tuple:
        attrs = sorted((k, v) for k, v in node.attrib.items() if k not in {"RegionsDone", "Selected"})
        return (node.tag, attrs, (node.text or "").strip(),
                [settings(child) for child in node if child.tag != "DRCDone"])

    blocks = [settings(node) for tag in ("BoardOutline", "CopperLayers", "LayerStackName", "LayerStackItems",
                                         "NetClasses", "ClassToClass", "DRC", "DifferentialPairs", "CopperPours",
                                         "MainLengthRule", "Settings/Routing", "Settings/JumperLayer", "Settings/StackLength")
              for node in board.findall(tag)]
    assignments = [(net.get("Id"), net.findtext("Name"), net.get("NetClass"), net.get("Locked"))
                   for net in board.findall("Nets/Net")]
    return hashlib.sha256(json.dumps([blocks, assignments], separators=(",", ":")).encode()).hexdigest()


def read_board(path: Path, *, export: Export | None = None) -> Board:
    from . import easyeda_pro  # it builds this module's Board
    if export is None and easyeda_pro.is_project(path):
        return easyeda_pro.read_board(path)
    if export is None:
        export = load_export(path)
    root = export.root
    board = root.find("Board")
    if board is None:
        raise ValueError(f"{path} has no <Board>: not a DipTrace board export")
    lays = board.findall("CopperLayers/Lay")
    layers = [int(lay.get("Id") or i) for i, lay in enumerate(lays)]
    layer_names = {int(lay.get("Id") or i): lay.findtext("Name") or ""
                   for i, lay in enumerate(lays)}
    if len(layers) >= 1 and not layer_names[layers[0]]:
        layer_names[layers[0]] = "Top"
    if len(layers) >= 2 and not layer_names[layers[-1]]:
        layer_names[layers[-1]] = "Bottom"
    nets = {n.get("Id") or "": n.findtext("Name") or "" for n in board.findall("Nets/Net")}
    via_styles = {v.get("Id") or "": (_f(v, "Size"), _f(v, "HoleSize"))
                  for v in board.findall("ViaStyles/ViaStyle")}
    # DipTrace exports the pattern library either next to the component
    # library (4.x) or within it (5.x). Missing it silently loses every pad.
    libraries = root.findall("Library") + root.findall("Library/Library")
    pad_styles = {s.get("Name") or "": s for lib in libraries for s in lib.findall("PadStyles/PadStyle")}
    patterns = {p.get("PatternStyle") or "": p for lib in libraries for p in lib.findall("Patterns/Pattern")}
    markings = board.find("Settings/Markings")
    default_pt = float(markings.findtext("FontSizeFloat") or 0) if markings is not None else 0.0
    paste_shrink = float(board.findtext("Settings/PasteMaskShrink") or 0)
    unknown: Counter[str] = Counter()
    stats: dict[str, Any] = {}
    pads: list[Pad] = []
    holes: list[tuple[Point, float, str]] = []
    texts: list[BoardText] = []
    strokes: list[tuple[str, Shape, str]] = []
    keepouts: list[tuple[frozenset[int] | None, Shape]] = []
    mask_openings: list[tuple[int, Shape]] = []
    bottom = components = 0
    parts: list[tuple[str, str]] = []
    footprints: dict[str, tuple[str, bool]] = {}

    def via(net: str | None, at: Point, style: str | None) -> Pad:
        size, hole = via_styles.get(style or "", (0.0, 0.0))
        return Pad("via", "", net, None, Shape((at,), size / 2.0), at, hole, via=True)

    pad_at: dict[tuple[str, str], Point] = {}  # (component Id, pad Id): what a ratline names its ends by
    for comp in board.findall("Components/Component"):
        at = (_f(comp, "X"), _f(comp, "Y"))
        pad_nets = {p.get("Id") or "": nets.get(p.get("NetId") or "") or None
                    for p in comp.findall("Pads/Pad")}
        internal = {p.get("Id") or "": int(p.get("InternalConnection") or -1)
                    for p in comp.findall("Pads/Pad")}
        joints = {p.get("Id") or "": {int(c.get("Lay") or -1): _joint(c) for c in p.findall("CustomSpokes/CustomSpoke")
                                      if c.get("Type") in ("1", "2")}
                  for p in comp.findall("Pads/Pad")}
        if comp.get("Type") == "Via":
            pads.append(via(next(iter(pad_nets.values()), None), at, comp.get("ViaStyle")))
            pad_at.update(((comp.get("Id") or "", pad), at) for pad in pad_nets)
            continue
        components += 1
        refdes = comp.findtext("RefDes") or f"component {comp.get('Id')}"
        parts.append((refdes, comp.findtext("Value") or ""))
        pattern = patterns.get(comp.get("PatternStyle") or "")
        under = comp.get("Side") == "Bottom"
        bottom += under
        footprints[refdes] = ((pattern.findtext("Name") or "") if pattern is not None else "", under)
        angle = _f(comp, "Angle")

        def place(p: Point, at: Point = at, angle: float = angle, under: bool = under) -> Point:
            return transform(p, at=at, angle=angle, flip_x=under)

        if pattern is None:
            unknown["component without pattern"] += 1
        for pad in pattern.findall("Pads/Pad") if pattern is not None else []:
            style = pad_styles.get(pad.get("Style") or "")
            spot, turn = (_f(pad, "X"), _f(pad, "Y")), _f(pad, "Angle")
            local = _pad_shape(style, unknown)

            def board_shape(local: list[Point] | tuple[Point, Point, float],
                            spot: Point = spot, turn: float = turn,
                            place: Callable[[Point], Point] = place) -> Shape:
                if isinstance(local, tuple):
                    return Shape(tuple(dict.fromkeys(
                        place(transform(p, at=spot, angle=turn)) for p in local[:2])), local[2])
                return Shape(tuple(place(transform(p, at=spot, angle=turn)) for p in local),
                             filled=True)

            shape = board_shape(local)
            stack = style.find("MainStack") if style is not None else None
            envelope = None
            if (stack is not None and stack.get("Shape") == "Rectangle" and _f(stack, "Corner") > 0
                    and isinstance(local, list)):
                envelope = board_shape(list(rectangle(box_of(local)).points))
            through = style is not None and style.get("Type") == "Through"
            on_bottom = under != (pad.get("Side") == "Bottom")
            side = layers[-1] if on_bottom and layers else layers[0] if layers else 0
            centre = place(spot)
            hole = _f(style, "Hole") if style is not None and through else 0.0
            paste = () if through else tuple(
                board_shape(o) for o in _paste(style, local, "Bot" if on_bottom else "Top",
                                               paste_shrink))
            pads.append(Pad(refdes, pad.findtext("Number") or pad.get("Id") or "",
                            pad_nets.get(pad.get("Id") or ""),
                            None if through else frozenset({side}), shape, centre, hole,
                            paste=paste, internal=internal.get(pad.get("Id") or "", -1),
                            angle=angle - turn if under else angle + turn, routing_envelope=envelope,
                            pour_joints=joints.get(pad.get("Id") or "", {})))
            pad_at[comp.get("Id") or "", pad.get("Id") or ""] = centre
            if hole:
                holes.append((centre, hole, refdes))
        for hole_el in pattern.findall("Holes/Hole") if pattern is not None else []:
            holes.append((place((_f(hole_el, "X"), _f(hole_el, "Y"))),
                          _f(hole_el, "HoleDiam") or _f(hole_el, "Diam"), refdes))
        for shape_el in pattern.findall("Shapes/Shape") if pattern is not None else []:
            layer = shape_el.get("Layer") or ""
            if (keepout := _keepout(shape_el, place, under, layers)) is not None:
                keepouts.append(keepout)
            if "Silk" not in layer and "Assy" not in layer:
                continue
            if shape_el.get("Type") == "Text":
                found = _text(shape_el, _flip_layer(layer) if under else layer, refdes, place,
                              default_pt, angle)
                if found is not None:
                    texts.append(found)
            elif (stroke := _stroke(shape_el, place)) is not None:  # a polarity mark, a body outline
                side = _flip_layer(layer) if under else layer
                strokes.append((side, stroke, f"{refdes} {side} "
                                f"{(shape_el.get('Type') or '?').lower()} #{shape_el.get('Id')}"))
        points = (_f(comp, "MarkingFontSizeFloat") if comp.get("CustomMarkingFont") == "Y"
                  else 0.0) or default_pt
        shown = {"RefDes": refdes, "Value": comp.findtext("Value") or "",
                 "Name": comp.findtext("Name") or "",
                 "Pattern": pattern.findtext("Name") or "" if pattern is not None else ""}
        for tag, value in shown.items():
            for kind in ("Silk", "Assy"):
                mark = comp.find(f"{tag}Marking/{kind}")
                glob = markings.find(tag + "Global") if markings is not None else None
                show = mark.get("Show") if mark is not None else None
                if show in (None, "Common"):
                    show = glob.get(kind + "Show") if glob is not None else None
                if mark is None or show != "Show" or not value:
                    continue
                layer = f"{'Bottom' if under else 'Top'} {kind}"
                placed = mark.get("Align") == "Position"
                size = marking_size(value, points or 0.0)
                # DipTrace draws a positioned marking at its offset in the board's frame and its letters at
                # the marking's own angle, whatever the part's angle (its own PDF of Rev I run-m27: 149 of
                # 149 texts, 90 of them on turned parts, 0.0-0.6 mm off; the part's frame was 2-13 mm off);
                # Vert="Bottom" is the font's descent line, text.MARK_DESCENT_MM_PER_PT under the letters' middle
                spin, vert = _f(mark, "Angle"), mark.get("Vert") or "Center"
                anchor = (at[0] + _f(mark, "X"), at[1] + _f(mark, "Y"))
                if vert == "Bottom":  # Top is measured on a schematic only, so it keeps the plain box here
                    anchor, vert = marking_anchor(anchor, vert, points or 0.0, spin), "Center"
                corners = text_corners(anchor, size, mark.get("Horz") or "Center", vert,
                                       spin) if placed else [at]
                texts.append(BoardText(layer, refdes, value, Shape(tuple(corners), filled=placed),
                                       HEIGHT_MM_PER_PT * points if points else None,
                                       spin, _mirrored(mark), placed))

    segments: list[Segment] = []
    turns: list[Turn] = []
    arcs = trace_vias = 0
    trace_id = 0
    end_vias: list[tuple[Pad, int]] = []  # a via mark on a trace end, and that end's layer
    for net in board.findall("Nets/Net"):
        name = net.findtext("Name") or ""
        for trace in net.findall("Traces/Trace"):
            pts = trace.findall("Points/Point")
            last_layer: int | None = None
            for i, point in enumerate(pts):
                here = (_f(point, "X"), _f(point, "Y"))
                on_via = point.get("ViaStyle") not in (None, "-1")
                if on_via:
                    trace_vias += 1
                    pads.append(via(name, here, point.get("ViaStyle")))
                    pads[-1].trace = trace_id
                    if 0 < i < len(pts) - 1:
                        # DipTrace drills only where the trace changes layer
                        pads[-1].drilled = (point.get("Lay") or "0") != (pts[i + 1].get("Lay") or "0")
                    elif len(pts) > 1:      # an end: decided below, once every pad and trace is read
                        end_layer = int((pts[1] if i == 0 else point).get("Lay") or 0)
                        end_vias.append((pads[-1], end_layer))
                if i == 0:
                    continue
                copper = int(point.get("Lay") or pts[i - 1].get("Lay") or 0)
                previous = pts[i - 1]
                start = (_f(previous, "X"), _f(previous, "Y"))
                if last_layer is not None and copper != last_layer:
                    turns.append(Turn(name, start, trace_id,
                                      previous.get("ViaStyle") not in (None, "-1")))
                last_layer = copper
                width = _f(point, "Width") or _f(trace, "Width")
                if i > 1 and previous.get("Arc") == "Y":
                    continue                # the end of an arc: laid with its middle point
                arc = point.get("Arc") == "Y"
                arcs += arc
                if arc and i + 1 < len(pts):
                    # DipTrace: an Arc="Y" point is the middle of a circular arc from the point before it to
                    # the one after. Short chords of it, each with its share of the arc's length.
                    chords = _arc(start, here, (_f(pts[i + 1], "X"), _f(pts[i + 1], "Y")))
                    share = chords[0] / (len(chords) - 2)
                    segments.extend(Segment(name, copper, width, a, b, trace_id, True, share)
                                    for a, b in pairwise(chords[1:]))
                    continue
                segments.append(Segment(name, copper, width, start, here, trace_id, arc))
            trace_id += 1
    fills = {f.get("Id"): f for f in board.findall("CopperPourFills/Fill")}
    fills.update(_packed_fills(board.findtext("CopperPourFillsZ")))
    pours = []
    for p in board.findall("CopperPours/CopperPour"):
        spoke, smd = p.get("Spoke") or "", p.get("SMD_Separate") == "Y"
        pours.append(Pour(
            nets.get(p.get("NetId") or "") or None, int(p.get("Lay") or 0), p.get("Poured") == "Y",
            spoke, tuple(_points(p)), _fill(fills.get(p.get("Id")), _f(p, "LineWidth", 0.1)),
            int(_f(p, "Priority")), _f(p, "Clearance", 0.3), _f(p, "LineWidth", 0.1),
            _f(p, "SpokeWidth", 0.3), (p.get("SMD_Spoke") or "") if smd else spoke,
            _f(p, "SMD_SpokeWidth" if smd else "SpokeWidth", 0.3), p.get("ViaDirect") != "N",
            _f(p, "MinimumArea"), p.get("IslandRegion") == "Y", p.get("IslandConnection") == "Y"))
    # A via mark on a trace end is drilled when copper of its net on another layer meets it there:
    # an SMD pad or another trace's end. A pour of its net is not enough: DipTrace drills no via on
    # an end that only lies in such a pour (seven on the KVM board, other nets' copper poured right
    # over them). A mark on an end that meets nothing on another layer is kept in the file and
    # drawn by DipTrace as no via; a tap to a plane needs a static via.
    smd = [p for p in pads if not p.via and p.layers is not None and p.net]
    ends_at: dict[tuple[str, float, float], set[int]] = {}
    for seg in segments:
        for q in (seg.a, seg.b):
            ends_at.setdefault((seg.net, round(q[0], 4), round(q[1], 4)), set()).add(seg.layer)
    for mark, layer in end_vias:
        here = Shape((mark.at,), 0.0)
        on_pad = any(p.net == mark.net and layer not in (p.layers or ()) and
                     distance(here, p.shape) <= 0.0 for p in smd)
        meets = ends_at.get((mark.net or "", round(mark.at[0], 4), round(mark.at[1], 4)), set())
        mark.drilled = on_pad or bool(meets - {layer})
    stats["via_marks_not_drilled"] = sum(not p.drilled for p in pads if p.via)
    drawn_copper = 0
    for shape_el in board.findall("Shapes/Shape"):
        layer, kind = shape_el.get("Layer") or "", shape_el.get("Type") or "?"
        if (keepout := _keepout(shape_el, lambda p: p, False, layers)) is not None:
            keepouts.append(keepout)
        if layer in ("Top Mask", "Bottom Mask") and layers and (drawn := _points(shape_el)):
            if kind != "Polygon":
                drawn = list(rectangle(box_of(drawn)).points)
            mask_openings.append((layers[0] if layer == "Top Mask" else layers[-1], Shape(tuple(drawn), filled=True)))
            continue
        if layer == "Signal/Plane" and (copper := _copper_shape(shape_el, layers, nets)) is not None:
            pads.append(copper)
            drawn_copper += 1
            continue
        if "Silk" not in layer and "Assy" not in layer:
            continue
        label = f"{layer} {kind.lower()} #{shape_el.get('Id')}"
        if kind == "Text":
            found = _text(shape_el, layer, "board text", lambda p: p, default_pt)
            if found is not None:
                texts.append(found)
            continue
        stroke = _stroke(shape_el, lambda p: p)
        if stroke is not None:
            strokes.append((layer, stroke, label))

    for shape in (p for p in pads if p.copper and p.net is None):
        near = [q.net for q in pads if q.net and not q.copper and (q.layers is None or shape.layers is None
                or q.layers & shape.layers) and distance(q.shape, shape.shape) <= 0.0]
        near += [g.net for g in segments if (shape.layers is None or g.layer in shape.layers)
                 and distance(g.shape, shape.shape) <= 0.0]
        shape.net = near[0] if near else None   # a short to a second net is PCB-CLEARANCE's
    stats["copper_shapes"] = drawn_copper
    outline_el = board.find("BoardOutline")
    outline = tuple(_points(outline_el)) if outline_el is not None else ()
    curved = sum(p.get("Arc") == "Y" for p in board.findall("BoardOutline/Points/Point"))
    drc = board.find("DRC")
    clearances = _per_layer(drc, "LayClearances/LayClearance")
    sizes = _per_layer(drc, "LaySizes/LaySize")
    # a net class's clearance counts only when the class asks DipTrace's DRC to check it
    checked = [c for c in board.findall("NetClasses/NetClass") if c.get("PerformDRC") != "N"]
    class_values = [_f(c, "Clearance") for k in checked for c in k.findall(".//*[@Clearance]")]
    class_values += [_f(k, "Clearance") for k in checked if k.get("Clearance")]
    # DipTrace's DRC holds a pair's DifClearance between its two nets even in a class that does
    # not ask for DRC (PerformDRC="N"): the KVM board's SuperSpeed via 0.17 mm from its partner
    gap = {k.get("Id"): max([_f(c, "DifClearance") for c in k.findall(".//*[@DifClearance]")],
                            default=0.0) for k in board.findall("NetClasses/NetClass")}
    diff_pairs = [(nets[pos], nets[neg], gap.get(pair.get("NetClass"), 0.0))
                  for pair in board.findall("DifferentialPairs/DifferentialPair")
                  if (pos := pair.get("PosNet") or "") in nets
                  and (neg := pair.get("NegNet") or "") in nets]
    classes = {k.get("Id"): (k.findtext("Name") or "", _f(k.find(".//LayProperty"), "Width")
                             if k.find(".//LayProperty") is not None else 0.0)
               for k in board.findall("NetClasses/NetClass")}
    net_classes = {n.findtext("Name") or "": classes[n.get("NetClass")]
                   for n in board.findall("Nets/Net") if n.get("NetClass") in classes}
    ratlines = board.find("Ratlines")
    # DipTrace saves the result of its last DRC with the board: the flag, and one record per error
    errors = board.find("DesignErrors")
    stats["drc_done"] = board.findtext("DRC/DRCDone") == "Y"
    stats["design_errors"] = len(errors) if errors is not None else 0
    stats.update(
        components=components, pads=sum(not p.via for p in pads),
        vias=sum(p.via for p in pads), vias_on_traces=trace_vias, segments=len(segments),
        bottom_components=bottom, arc_segments_as_chords=arcs, outline_arcs_as_chords=curved,
        pad_shapes_as_rectangle=dict(sorted(unknown.items())),
    )
    return Board(
        path=path, source_sha256=export.sha256, outline=outline, layers=layers, layer_names=layer_names, pads=pads,
        segments=segments, turns=turns, pours=pours, texts=texts, strokes=strokes, holes=holes,
        ratlines=len(ratlines) if ratlines is not None else 0,
        # by the pads it names: DipTrace keeps a hidden ratline's X, Y as they were before its part was moved
        ratline_ends=[(pad_at.get((line.get("Comp1") or "", line.get("Pad1") or ""), (_f(line, "X1"), _f(line, "Y1"))),
                       pad_at.get((line.get("Comp2") or "", line.get("Pad2") or ""), (_f(line, "X2"), _f(line, "Y2"))))
                      for line in (ratlines if ratlines is not None else ())],
        clearances=clearances, plane_layers=frozenset(k for k, lay in zip(layers, lays) if lay.get("Type") == "Plane"),
        silk_clearance=_f(drc, "SilkClearance") if drc is not None and drc.get("SilkClearance")
        else None,
        class_clearance=max(class_values) if class_values else None, stats=stats,
        sizes=sizes, parts=parts, diff_pairs=diff_pairs, keepouts=keepouts, footprints=footprints,
        mask_openings=mask_openings, routing_policy_sha256=_routing_policy(board), net_classes=net_classes,
    )


def _per_layer(drc: ET.Element | None, path: str) -> dict[int | None, dict[str, float]]:
    """DRC values per copper layer; key None when the DRC applies one set to all layers."""
    found: dict[int | None, dict[str, float]] = {}
    for item in drc.findall(path) if drc is not None else []:
        values = {k: float(v) for k, v in item.attrib.items() if k != "Lay" and _number(v)}
        values.update({c.tag: float(c.text or "") for c in item.findall("ClearanceDetails/*")
                       if _number(c.text)})
        # DipTrace 5.3 writes the details as attributes of one <ClearanceDetails/> element
        for details in item.findall("ClearanceDetails"):
            values.update({k: float(v) for k, v in details.attrib.items() if _number(v)})
        key = None if drc is not None and drc.get("AllLayers") == "Y" else int(item.get("Lay") or 0)
        found[key] = values
    return found


def _number(raw: str | None) -> bool:
    """A rule value; a NaN or infinite rule would pass every comparison, so it stops the read."""
    try:
        value = float(raw) if raw is not None else None
    except ValueError:
        return False
    if value is not None and not math.isfinite(value):
        raise ValueError(f"DRC value {raw!r} is not a finite number")
    return value is not None
