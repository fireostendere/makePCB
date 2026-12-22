"""Read a .kicad_pcb as makePCB's Board, without KiCad. Y points up here and down in KiCad's file."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .board_reader import Board, Pad, Pour, Segment, rounded_rectangle
from .easyeda_pro import _arc, _rings
from .geom import Point, Shape, keyholed, merged, opened, polygon_area, signed_area, stroke, transform
from .native_readback import parse

MIL = 0.0254
CIRCLE = 48  # chords of a drawn circle


def _all(node: list[Any], *names: str) -> Iterator[list[Any]]:
    return (c for c in node if isinstance(c, list) and c and c[0] in names)


def _one(node: list[Any], name: str) -> list[Any]:
    """What stands behind `name` in its first record; [] without one."""
    return next((c[1:] for c in _all(node, name)), [])


def _one_list(node: list[Any], name: str) -> list[Any]:
    return next(_all(node, name), [])


def _at(values: list[Any]) -> Point:
    return float(values[0]), -float(values[1])


def _through(a: Point, m: Point, b: Point) -> float:
    """Radians the arc from a through m to b turns by, counter-clockwise positive; 0 on a line."""
    twice = (m[0] - a[0]) * (b[1] - a[1]) - (m[1] - a[1]) * (b[0] - a[0])
    if abs(twice) < 1e-12:
        return 0.0
    seen = ((a[0] - m[0]) * (b[0] - m[0]) + (a[1] - m[1]) * (b[1] - m[1])) / (math.dist(a, m) * math.dist(b, m))
    return math.copysign(2 * (math.pi - math.acos(max(-1.0, min(1.0, seen)))), twice)


def _bow(a: Point, m: Point, b: Point) -> list[Point]:
    """The chords of the arc from a through m to b, a whole circle where it ends as it began."""
    if math.dist(a, b) > 1e-6 or math.dist(a, m) < 1e-6:
        return _arc(a, b, _through(a, m, b))
    (x, y), r = ((a[0] + m[0]) / 2, (a[1] + m[1]) / 2), math.dist(a, m) / 2
    start = math.atan2(a[1] - y, a[0] - x)
    return [(x + r * math.cos(start + 2 * math.pi * i / CIRCLE), y + r * math.sin(start + 2 * math.pi * i / CIRCLE))
            for i in range(CIRCLE + 1)]


def _points(node: list[Any]) -> list[Point]:
    """The points of a (pts ...), its arcs as chords."""
    found: list[Point] = []
    for item in _one(node, "pts"):
        if item[0] == "xy":
            found.append(_at(item[1:]))
        elif item[0] == "arc":
            a, m, b = (_at(_one(item, k)) for k in ("start", "mid", "end"))
            found += _bow(a, m, b)
    return found


def drawn(node: list[Any]) -> tuple[list[Point], bool]:
    """Points of a gr_/fp_ figure in its own frame, and whether they close."""
    kind = str(node[0]).partition("_")[2]
    if kind == "line":
        return [_at(_one(node, "start")), _at(_one(node, "end"))], False
    if kind == "rect":
        (x0, y0), (x1, y1) = _at(_one(node, "start")), _at(_one(node, "end"))
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], True
    if kind == "circle":
        (x, y), rim = _at(_one(node, "center")), _at(_one(node, "end"))
        r = math.dist((x, y), rim)
        return [(x + r * math.cos(2 * math.pi * i / CIRCLE), y + r * math.sin(2 * math.pi * i / CIRCLE))
                for i in range(CIRCLE)], True
    if kind == "arc":
        a, m, b = (_at(_one(node, k)) for k in ("start", "mid", "end"))
        return _bow(a, m, b), False
    if kind == "poly":
        return _points(node), True
    if kind == "curve":
        (a, b, c, d) = _points(node)
        ts = [i / 24 for i in range(25)]
        return [tuple((1 - t) ** 3 * a[k] + 3 * (1 - t) ** 2 * t * b[k] + 3 * (1 - t) * t * t * c[k] + t ** 3 * d[k]
                      for k in (0, 1)) for t in ts], False  # type: ignore[misc]
    return [], False


def _land(pad: list[Any], what: str, holed: set[str]) -> tuple[list[Point], float]:
    """A pad's copper about its own centre, unturned: points and the radius they are swept with. One with holes is named
    in `holed`."""
    shape = pad[3]
    w, h = (float(v) for v in _one(pad, "size"))
    if shape == "circle":
        return [(0.0, 0.0)], w / 2  # KiCad reads the first size alone
    if shape == "oval":
        r, dx, dy = min(w, h) / 2, max(w - h, 0) / 2, max(h - w, 0) / 2
        return [(-dx, -dy), (dx, dy)] if dx or dy else [(0.0, 0.0)], r
    if shape == "rect":
        return rounded_rectangle(w, h, 0.0), 0.0
    if shape == "roundrect":
        r = min(w, h) * float((_one(pad, "roundrect_rratio") or [0.25])[0])
        cut = min(w, h) * float((_one(pad, "chamfer_ratio") or [0])[0])
        if not cut or not _one(pad, "chamfer"):
            return rounded_rectangle(w, h, r), 0.0
        corners = [("top_right", 1, 1), ("top_left", -1, 1), ("bottom_left", -1, -1), ("bottom_right", 1, -1)]
        found: list[Point] = []
        for name, sx, sy in corners:
            c = cut if name in _one(pad, "chamfer") else r
            ends = [(sx * w / 2, sy * (h / 2 - c)), (sx * (w / 2 - c), sy * h / 2)]
            found += ends if sx * sy > 0 else ends[::-1]
        return found, 0.0
    if shape == "trapezoid":
        dy, dx = (float(v) / 2 for v in _one(pad, "rect_delta") or (0, 0))
        return [(-w / 2 - dx, -h / 2 + dy), (w / 2 + dx, -h / 2 - dy), (w / 2 - dx, h / 2 + dy), (-w / 2 + dx, h / 2 - dy)], 0.0
    if shape == "custom":
        anchor = (_one(_one_list(pad, "options"), "anchor") or ["rect"])[0]
        shapes = [[rounded_rectangle(w, h, 0.0) if anchor == "rect" else
                   [(w / 2 * math.cos(math.pi * i / 24), w / 2 * math.sin(math.pi * i / 24)) for i in range(48)]]]
        for figure in _one(pad, "primitives"):
            points, closed = drawn(figure)
            pen = float((_one(figure, "width") or [0])[0]) / 2
            pen = pen if pen > 0.005 else 0.0  # what converters of libraries leave: a pen of 0.01 mm
            solid = closed and (str((_one(figure, "fill") or ["yes" if figure[0] == "gr_poly" or not pen else "no"])[0]) in ("yes", "solid"))
            shapes += [[points]] if solid else []
            shapes += [[stroke(a, b, pen)] for a, b in zip(points, points[1:] + points[:1] * closed)] if pen else []
        rings = sorted(merged(shapes), key=signed_area)
        # shortcut: a pad of several islands keeps the largest, write the others as copper when a real one has them
        if holes := [r for r in rings if signed_area(r) < -1e-6]:
            holed.add(what)
        return keyholed(rings[-1], holes), 0.0
    raise ValueError(f"{what}: a {shape} pad")


def read_board(path: Path) -> Board:
    data = path.read_bytes()
    tree = parse(data.decode("utf-8"))
    if tree[0] != "kicad_pcb":
        raise ValueError(f"{path} is not a KiCad board")
    named = [str(row[1]) for row in _one(tree, "layers") if isinstance(row, list) and str(row[1]).endswith(".Cu")]
    copper = [n for n in named if n != "B.Cu"] + ["B.Cu"]
    index = {name: i for i, name in enumerate(copper)}
    numbered = {int(n[1]): str(n[2]) for n in _all(tree, "net") if len(n) > 2}

    def net_of(node: list[Any]) -> str:
        value = _one(node, "net")
        if not value:
            return str((_one(node, "net_name") or [""])[0])
        return numbered.get(int(value[0]), "") if isinstance(value[-1], float) else str(value[-1])

    def layers_of(node: list[Any]) -> frozenset[int] | None:
        """Copper layers a record names; None for all of them."""
        names = [str(v) for v in _one(node, "layers") or _one(node, "layer")]
        if "*.Cu" in names:
            return None
        found = {index[n] for n in names if n in index} | ({0, len(copper) - 1} if "F&B.Cu" in names else set())
        return None if len(found) == len(copper) and len(copper) > 1 else frozenset(found)

    pads: list[Pad] = []
    holes: list[tuple[Point, float, str]] = []
    segments: list[Segment] = []
    pours: list[Pour] = []
    keepouts: list[tuple[frozenset[int] | None, Shape]] = []
    edges: list[list[Point]] = []
    parts: list[tuple[str, str]] = []
    footprints: dict[str, tuple[str, bool]] = {}
    odd: Counter[str] = Counter()
    footprint_copper: list[tuple[str, int, Shape]] = []  # part, copper layer, area
    custom: set[tuple[str, str]] = set()
    holed: set[str] = set()  # kinds of objects, and pads, with an area that has holes
    fills: list[tuple[str, int, tuple[Point, ...]]] = []  # poured copper: net, layer, outline

    def figure(node: list[Any], place: Any, owner: str) -> None:
        layers = layers_of(node)
        edge = "Edge.Cuts" in _one(node, "layer")
        if not edge and layers == frozenset():
            return
        points, closed = drawn(node)
        points = [place(p) for p in points]
        if len(points) < 2:
            return
        if edge:
            edges.append([(x / MIL, y / MIL) for x, y in (points + points[:1] if closed else points)])
            return
        stroke = _one_list(node, "stroke")
        width = float((_one(stroke, "width") or _one(node, "width") or [0])[0])
        solid = closed and str((_one(node, "fill") or ["no"])[0]) in ("yes", "solid")
        if solid and len(whole := opened(points)) != len(points):
            points = whole
            holed.add("copper shapes" if owner == "copper shape" else "copper in footprints")
        # what converters of drawings leave around an area is no pen
        shape = Shape(tuple(points if solid or not closed else points + points[:1]), 0.0 if solid and width <= 0.01 else width / 2, filled=solid)
        if owner != "copper shape":
            footprint_copper.extend((owner, layer, shape) for layer in (range(len(copper)) if layers is None else layers))
            return
        pads.append(Pad(owner, str(len(pads)), net_of(node) or None, layers, shape, shape.centre(), copper=True))

    def zone(node: list[Any]) -> None:
        layers, ban = layers_of(node), _one_list(node, "keepout")
        for piece in _all(node, "filled_polygon"):
            on = layers_of(piece) if _one(piece, "layer") else layers
            fills.extend((net_of(node), layer, tuple(_points(piece))) for layer in on or ())
        rings = [r for r in map(_points, _all(node, "polygon")) if len(r) > 2]
        for ring in [keyholed(rings[0], rings[1:]) if len(rings) > 1 else opened(rings[0])] if rings else ():  # the others are holes
            if len(ring) != len(rings[0]):
                holed.add("keep-outs" if ban else "pours")
            if ban:
                if _one(ban, "tracks") == ["not_allowed"] and layers != frozenset():
                    keepouts.append((layers, Shape(tuple(ring), filled=True)))
                continue
            for layer in sorted(range(len(copper)) if layers is None else layers):
                if _one_list(_one_list(node, "attr"), "teardrop"):
                    poured = list(_all(node, "filled_polygon"))  # its copper keeps clear of the neighbours, its outline does not
                    shape = Shape(tuple(_points(poured[0]) if len(poured) == 1 else ring), filled=True)
                    pads.append(Pad("copper shape", str(len(pads)), net_of(node) or None, frozenset({layer}), shape,
                                    shape.centre(), copper=True))
                    continue
                pours.append(Pour(net_of(node) or None, layer, bool(list(_all(node, "filled_polygon"))), "4 spoke",
                                  tuple(ring), priority=int((_one(node, "priority") or [0])[0]),
                                  clearance=float((_one(_one_list(node, "connect_pads"), "clearance") or [0])[0])))

    for node in _all(tree, "footprint", "module"):
        x, y, *turned = _one(node, "at")
        turn, at = math.radians(turned[0] if turned else 0.0), _at([x, y])
        texts = {str(p[1]): str(p[2]) for p in _all(node, "property")}
        texts |= {{"reference": "Reference", "value": "Value"}.get(str(t[1]), "-"): str(t[2]) for t in _all(node, "fp_text")
                  if t[1] in ("reference", "value")}
        refdes = texts.get("Reference", "")
        parts.append((refdes, texts.get("Value", "")))
        footprints[refdes] = (str(node[1]).rpartition(":")[2], _one(node, "layer") == ["B.Cu"])

        def place(p: Point, at: Point = at, turn: float = turn) -> Point:
            return transform(p, at=at, angle=turn)

        for pad in _all(node, "pad"):
            px, py, *own = _one(pad, "at")
            spot, angle = place(_at([px, py])), math.radians(own[0] if own else 0.0)
            drill = _one(pad, "drill")
            sizes = [v for v in drill if isinstance(v, float)]
            bore = min(sizes) if sizes else 0.0
            shift = _one(drill, "offset") or [0.0, 0.0]
            layers = layers_of(pad)
            what = f"{refdes}.{pad[1]}"
            if bore:
                holes.append((spot, bore, refdes))
            land, radius = _land(pad, what, holed)
            if pad[3] == "custom":
                custom.add((refdes, str(pad[1])))
            if not bore:  # a pad without a hole is where its copper is
                spot, shift = transform((shift[0], -shift[1]), at=spot, angle=angle), [0.0, 0.0]
            if pad[2] == "np_thru_hole" and max(_one(pad, "size")) <= max(sizes) + 1e-4:
                continue  # a hole without copper
            if layers == frozenset():
                if pad[2] == "np_thru_hole":
                    continue  # its size is the opening in the mask
                if not bore:
                    odd["pads without copper (paste or mask only)"] += 1
                    continue
                layers = None
            points = [transform(p, at=spot, angle=angle) for p in ((a + shift[0], b - shift[1]) for a, b in land)]
            number = str(int(pad[1])) if isinstance(pad[1], float) else str(pad[1])
            pads.append(Pad(refdes, number, net_of(pad) or None, None if bore else layers,
                            Shape(tuple(points), radius, filled=not radius), spot, bore, angle=angle))
        for item in _all(node, "fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve"):
            figure(item, place, refdes)
        for item in _all(node, "zone"):
            zone(item)
    for item in _all(tree, "gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve"):
        figure(item, lambda p: p, "copper shape")
    for item in _all(tree, "segment", "arc"):
        a, b, layer, width = _at(_one(item, "start")), _at(_one(item, "end")), index[_one(item, "layer")[0]], _one(item, "width")[0]
        if item[0] == "segment":
            segments.append(Segment(net_of(item), layer, width, a, b, len(segments)))
            continue
        sweep = _through(a, _at(_one(item, "mid")), b)
        chords, trace = _arc(a, b, sweep), len(segments)
        length = math.dist(a, b) / (2 * math.sin(abs(sweep) / 2)) * abs(sweep) if sweep else math.dist(a, b)
        segments += [Segment(net_of(item), layer, width, p, q, trace, True, length / (len(chords) - 1))
                     for p, q in zip(chords, chords[1:])]
    for item in _all(tree, "via"):
        at, size, bore = _at(_one(item, "at")), _one(item, "size")[0], _one(item, "drill")[0]
        ends = {index[n] for n in _one(item, "layers") if n in index}
        through = ends == {0, len(copper) - 1}
        pads.append(Pad("via", "", net_of(item) or None, None if through else frozenset(range(min(ends), max(ends) + 1)),
                        Shape((at,), size / 2), at, bore, via=True))
        holes.append((at, bore, "via"))
    for item in _all(tree, "zone"):
        zone(item)

    rings = [[(x * MIL, y * MIL) for x, y in ring] for ring in _rings(edges)]
    rings.sort(key=lambda r: abs(polygon_area(r)))
    outline = tuple(rings.pop()) if rings else ()
    return Board(path=path, source_sha256=hashlib.sha256(data).hexdigest(), outline=outline, layers=list(range(len(copper))),
                 layer_names=dict(enumerate(copper)), pads=pads, segments=segments, turns=[], pours=pours, texts=[], strokes=[],
                 holes=holes, ratlines=0, ratline_ends=[], clearances={}, silk_clearance=None, class_clearance=None,
                 stats={"odd": odd, "source": "KiCad", "footprint_copper": footprint_copper, "custom": custom, "fills": fills, "holed": holed,
                                        "cutouts": rings,
                                        "bottom_components": sum(under for _, under in footprints.values()),
                                        "arc_segments_as_chords": sum(s.arc for s in segments), "outline_arcs_as_chords": 0,
                                        "pad_shapes_as_rectangle": Counter()}, parts=parts, footprints=footprints,
                 keepouts=keepouts)
