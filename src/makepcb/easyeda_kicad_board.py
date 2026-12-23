"""A board of an EasyEDA Pro project as a KiCad board, with its library of footprints and its design rules.

EasyEDA counts mil with Y up, KiCad mm with Y down. A part on the lower side is its footprint mirrored in Y and then
turned, in both; KiCad writes the mirrored footprint down, and the angles of its pads and texts as seen on the board.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from .easyeda_kicad_sheets import PAPERS, Names, Placed, escaped, named_fields, num, number, quoted, switched_off, xy
from .easyeda_pro import (
    BOTTOM,
    FLIP,
    MIL,
    MULTI,
    ORIGINS,
    OUTLINE,
    TOP,
    Project,
    Rows,
    _attrs,
    _pad_outline,
    _path,
    board_rows,
    copper_layers,
    paths_of,
    runs_of,
)
from .geom import Point, Shape, box_of, distance, keyholed, point_in_polygon, point_segment_distance, polygon_area, transform

LAYERS = {3: "F.SilkS", 4: "B.SilkS", 5: "F.Mask", 6: "B.Mask", 7: "F.Paste", 8: "B.Paste", 9: "F.Fab", 10: "B.Fab", OUTLINE: "Edge.Cuts",
          13: "Dwgs.User", 14: "Eco2.User", 48: "F.Fab", 49: "F.Fab", 50: "User.1", 51: "User.2",
          **{71 + i: f"User.{3 + i}" for i in range(7)}}
UNDER = {"F.Fab": "B.Fab"}  # what EasyEDA has one layer for, on the lower side
KICAD_LAYERS = [(32, "B.Adhes"), (33, "F.Adhes"), (34, "B.Paste"), (35, "F.Paste"), (36, "B.SilkS"), (37, "F.SilkS"), (38, "B.Mask"),
                (39, "F.Mask"), (40, "Dwgs.User"), (41, "Cmts.User"), (42, "Eco1.User"), (43, "Eco2.User"), (44, "Edge.Cuts"),
                (45, "Margin"), (46, "B.CrtYd"), (47, "F.CrtYd"), (48, "B.Fab"), (49, "F.Fab"), *((49 + i, f"User.{i}") for i in range(1, 10))]
CLOSED = -1000  # mil: an opening shrunk by so much is none
SCRAP = 0.002 / MIL  # shorter pieces of an edge KiCad calls broken; it joins ends 0.01 mm apart
GAP = 0.1 / MIL  # ends of the board's outline so near each other are meant to meet
FINE = 0.005 / MIL  # how far a chord may lie off its arc
KINDS = {"1": "SAFE", "2": "OTHER", "3": "TRACK", "4": "BLIND", "5": "RADIUS", "6": "PLANE", "7": "COPPER", "8": "PASTE", "9": "SOLDER",
         "10": "DIFFER_ENTAIL", "11": "NET_LENGTH"}
# the rows of the table of clearances: track, SMD pad, plated pad, two kinds of test points, via, fill, pour, cut-out, line,
# text, outline, hole. Older tables have fewer: where the row is there
OLD_TABLES = {10: [0, 1, 2, 1, 2, 3, 4, None, 5, 6, 7, 8, 9], 8: [0, 1, 2, 1, 2, 3, 3, None, 4, 5, 6, 7, 3]}
COPPER_KINDS = {0: "Type == 'Track'", 1: "Pad_Type == 'SMD'", 2: "Pad_Type == 'Through-hole'", 5: "Type == 'Via'", 6: "Type == 'Graphic'",
                7: "Type == 'Zone'"}
POURS, EDGE, HOLE = 7, 11, 12

Place = Callable[[Point], Point]


def middle(a: Point, b: Point, turn: float) -> Point:
    """The point half way along the arc from a to b that turns by so many degrees, counter-clockwise positive."""
    rise = math.tan(math.radians(turn) / 4) / 2
    return (a[0] + b[0]) / 2 + (b[1] - a[1]) * rise, (a[1] + b[1]) / 2 - (b[0] - a[0]) * rise


def flat(raw: list[Any]) -> list[Point]:
    """A closed path as a polygon, no chord farther than 0.005 mm off its arc."""
    found: list[Point] = []
    for a, b, turn in runs_of(raw):
        found.append(a)
        if turn:
            sweep, r = math.radians(turn), math.dist(a, b) / 2 / abs(math.sin(math.radians(turn) / 2) or 1e-9)
            steps = math.ceil(abs(sweep) / (2 * math.acos(max(0.0, 1 - FINE / max(r, FINE)))))
            (x, y), (mx, my) = a, middle(a, b, turn)
            # the centre lies on the line from the middle of the arc through the middle of its chord
            cx, cy = (a[0] + b[0]) / 2 - mx, (a[1] + b[1]) / 2 - my
            long = math.hypot(cx, cy) or 1e-9
            c = mx + cx / long * r, my + cy / long * r
            found += [transform((x - c[0], y - c[1]), at=c, angle=sweep * i / steps) for i in range(1, steps)]
    return found


def smooth(runs: list[tuple[Point, Point, float]]) -> list[tuple[Point, Point, float]]:
    """A path without its scraps, still in one piece."""
    kept: list[tuple[Point, Point, float]] = []
    before = None
    for a, b, turn in runs:
        start = kept[-1][1] if kept and a == before else a
        before = b
        if math.dist(start, b) >= SCRAP:
            kept.append((start, b, turn))
    return kept


def islands(rings: list[list[Point]]) -> list[tuple[list[Point], list[list[Point]]]]:
    """Outlines with their holes, however the rings are listed: what lies in an odd number of others is a hole."""
    ordered = sorted((r for r in rings if len(r) > 2 and polygon_area(r)), key=lambda r: -abs(polygon_area(r)))
    around = [[j for j in range(i) if point_in_polygon(ring[0], ordered[j])] for i, ring in enumerate(ordered)]
    return [(ring, [ordered[j] for j in range(i + 1, len(ordered)) if len(around[j]) == len(around[i]) + 1 and i in around[j]])
            for i, ring in enumerate(ordered) if len(around[i]) % 2 == 0]


@dataclass
class Rules:
    """The design rules of a board in mil, the default of each kind first: kind -> name -> values."""
    tables: dict[str, dict[str, dict[str, Any]]] = field(default_factory=lambda: defaultdict(dict))
    nets: dict[str, dict[str, str]] = field(default_factory=dict)  # net -> kind -> the rule it has

    @classmethod
    def of(cls, project: Project, key: str, rows: Rows) -> Rules:
        found, items = cls(), []
        if key in project.records:
            for (kind, ident), (_, f) in project.records[key][1].items():
                if kind == "RULE":
                    _, sort, name = json.loads(ident)
                    items.append((f.get("ruleState") == "DEFAULT", sort, name, _new(sort, f.get("ruleContext") or {})))
                elif kind == "RULE_SELECTOR":
                    what, name = json.loads(ident)[1][:2]
                    if what == "NET" and name and f.get("ruleKeyValue"):
                        found.nets[name] = dict(f["ruleKeyValue"])
        else:
            gap = next((r[4][1] for r in rows if r[0] == "RULE" and r[1] == "7" and r[3]), 10)
            for r in rows:
                if r[0] == "RULE" and r[1] in KINDS:
                    items.append((bool(r[3]), KINDS[r[1]], r[2], _old(KINDS[r[1]], r[4], gap)))
                elif r[0] == "RULE_SELECTOR" and r[1][0] == "NET" and r[1][1] and r[3]:
                    found.nets[r[1][1]] = {KINDS.get(k, k): v for k, v in r[3].items()}
        for _, sort, name, values in sorted(items, key=lambda i: not i[0]):
            found.tables[sort].setdefault(name, values)
        return found

    def get(self, sort: str, name: str | None = None) -> dict[str, Any]:
        table = self.tables.get(sort) or {}
        return table.get(name or "") or next(iter(table.values()), {})

    def gap(self, a: int, b: int, name: str | None = None) -> float:
        rows = self.get("SAFE", name).get("rows") or []
        places = OLD_TABLES.get(len(rows), list(range(13)))
        i, j = places[a], places[b]
        if i is None or j is None:
            return float(self.get("SAFE", name).get("pour") or 0.0)
        return float(rows[max(i, j)][min(i, j)]) if max(i, j) < len(rows) else 6.0


def _new(sort: str, c: dict[str, Any]) -> dict[str, Any]:
    first = lambda key: ((c.get(key) or {}).get("content") or [{}])[0]  # noqa: E731
    if sort == "SAFE":
        return {"rows": (c.get("safeSpacing") or [{}])[0].get("content")}
    if sort == "OTHER":
        return {"hole": c.get("holeClearance")}
    if sort == "TRACK":
        return {k: first("track").get(w) for k, w in (("min", "stroMin"), ("def", "stroDef"), ("max", "stroMax"))}
    if sort == "RADIUS":
        return {"min": c.get("minRadius"), "def": c.get("defRadius"), "min_hole": c.get("minInner"), "hole": c.get("defInner")}
    if sort == "COPPER":
        return {"smd": first("sglPad").get("connType") == "DIRECT", "plated": first("mulPad").get("connType") == "DIRECT",
                "spoke": first("mulPad").get("spoWidth"), "gap": first("mulPad").get("spoSpac")}
    if sort == "SOLDER":
        return {"pad": c.get("padTopExpan"), "via": c.get("viaTopExpan")}
    if sort == "PASTE":
        return {"pad": c.get("padTopExpan")}
    if sort == "DIFFER_ENTAIL":
        return {"width": first("stroWidth").get("stroDef"), "gap": first("spacing").get("spacDef")}
    return {}


def _old(sort: str, v: list[Any], gap: float) -> dict[str, Any]:
    if sort == "SAFE":
        return {"rows": v[1], "pour": gap}
    if sort == "OTHER":
        return {"hole": v[3] if len(v) > 3 else 11.8}
    if sort == "TRACK":
        return dict(zip(("min", "def", "max"), v[1:]))
    if sort == "RADIUS":
        return {"min": v[1], "def": v[2], "min_hole": v[4], "hole": v[5]}
    if sort == "COPPER":
        return {"smd": str(v[3]) == "1", "plated": str(v[8]) == "1", "spoke": v[9], "gap": v[10]}
    if sort == "SOLDER":
        return {"pad": v[1], "via": v[3]}
    if sort == "PASTE":
        return {"pad": v[1]}
    if sort == "DIFFER_ENTAIL":
        return {"width": v[2], "gap": v[5]}
    return {}


class Written:
    """The board being written; what the comparison has to know of it stays in its fields."""

    def __init__(self, project: Project, key: str, title: str, uid: Callable[[object], str], parts: dict[str, Placed],
                 on_sheets: dict[tuple[str, str], str], footprint_name: Callable[[str], str], changed: Counter[str], lost: Counter[str]) -> None:
        self.project, self.key, self.title, self.uid, self.parts = project, key, title, uid, parts
        self.footprint_name, self.changed, self.lost = footprint_name, changed, lost
        self.rows, self.own = board_rows(project, key)
        self.by_kind: dict[str, Rows] = defaultdict(list)
        for row in self.rows:
            self.by_kind[row[0]].append(row)
        # KiCad keeps one of two areas that are the same
        self.by_kind["FILL"] = list({repr(r[3:5] + r[7:]): r for r in self.by_kind["FILL"]}.values())
        self.titles = {r[1]: str(r[3]) for r in self.by_kind["LAYER"]}
        if planes := [r[3] for r in self.by_kind["LAYER"] if r[2] == "PLANE" and r[4] & 1]:
            raise ValueError(f"the board has inner planes drawn as negatives ({', '.join(planes)}), which KiCad has not: in EasyEDA make them "
                             "signal layers with a pour first")
        self.index, self.copper_names = copper_layers(self.by_kind["LAYER"])
        self.copper = {layer: "F.Cu" if layer == TOP else "B.Cu" if layer == BOTTOM else f"In{i}.Cu" for layer, i in self.index.items()}
        self.rules = Rules.of(project, key, self.rows)
        self.attrs = _attrs(self.rows)
        self.refs = {str(r[1]): str(self.attrs.get(r[1], {}).get("Designator") or "") for r in self.by_kind["COMPONENT"]}
        self.on_sheets = on_sheets
        self.nets = self.renamed()
        self.wired = {self.nets[str(r[3])] for kind in ("LINE", "ARC", "VIA", "FILL", "POUR") for r in self.by_kind[kind] if r[3]}  # by copper of their own
        self.numbers = {"": 0}
        self.extra_pads: list[tuple[str, str, str, Point, float, float]] = []  # vias of footprints: ref, number, net, spot, hole, size
        self.homes: list[str | None] = []  # for each area or line of copper in the footprints, the pad it is a part of
        self.board_refs: set[str] = set()  # footprints this makes for pads and holes of the board itself
        self.library: dict[str, str] = {}
        self.frame()

    # ---- frame and names

    def frame(self) -> None:
        spots = [p for r in self.by_kind["POLY"] if r[4] == OUTLINE for p in flat(r[6]) + [b for _, b, _ in runs_of(r[6])]]
        spots += [p for kind in ("LINE", "ARC") for r in self.by_kind[kind] if r[4] == OUTLINE or not spots for p in ((r[5], r[6]), (r[7], r[8]))]
        spots = spots or [(r[4], r[5]) for r in self.by_kind["COMPONENT"]] or [(0.0, 0.0)]
        x0, y0, x1, y1 = (v * MIL for v in box_of(spots))
        w, h = x1 - x0 + 60, y1 - y0 + 60
        self.paper = min(((n, s) for n, s in PAPERS.items() if s[0] >= w and s[1] >= h), key=lambda n: n[1][0], default=("User", (w, h)))
        canvas = next(iter(self.by_kind["CANVAS"]), ["CANVAS", 0, 0, "mm"])
        step = 1.0 if str(canvas[3] if len(canvas) > 3 else "mm") == "mm" else 2.54
        self.dx = round((self.paper[1][0] / 2 - (x0 + x1) / 2) / step) * step
        self.dy = round((self.paper[1][1] / 2 + (y0 + y1) / 2) / step) * step
        self.origin = self.spot((number(canvas[1]), number(canvas[2])))

    def spot(self, p: Point) -> Point:
        return p[0] * MIL + self.dx, self.dy - p[1] * MIL

    def renamed(self) -> dict[str, str]:
        """The board's nets by KiCad's names: it names a net without a name after its pins."""
        votes: dict[str, Counter[str]] = defaultdict(Counter)
        for _, cid, pad, net, *_ in self.by_kind["PAD_NET"]:
            name = self.on_sheets.get((self.refs.get(str(cid), ""), str(pad)))
            if net and name and not name.startswith("unconnected-("):
                votes[net][name] += 1
        mine = {str(r[3]) for kind in ("PAD_NET", "LINE", "ARC", "VIA", "FILL", "POUR", "PAD") for r in self.by_kind[kind] if r[3]}
        mine |= {str(r[2]) for r in self.by_kind["TEARDROP"] if r[2]}
        found = {net: escaped(net) for net in mine if escaped(net) in votes[net]}
        taken = set(found.values())
        for net, count in sorted(votes.items(), key=lambda v: -v[1].total()):
            name = count.most_common(1)[0][0] if count else ""
            if net not in found and name and name not in taken:
                found[net] = name
                taken.add(name)
        for net in sorted(mine - found.keys()):
            name = escaped(net)
            while name in taken:
                name += "_"
            found[net] = name
            taken.add(name)
        return found

    def net(self, name: str) -> str:
        return f"(net {self.numbers.setdefault(name, len(self.numbers))})"

    def layer(self, number: int, under: bool = False) -> str:
        """KiCad's name of a layer; "" for one it has not."""
        number = FLIP.get(number, number) if under else number
        if number in self.copper:
            return self.copper[number]
        name = LAYERS.get(number, "")
        return UNDER.get(name, name) if under and number not in FLIP else name

    # ---- figures, the same on the board and in a footprint

    def pts(self, raw: list[Any], place: Place) -> str:
        words, runs = [], runs_of(raw)
        for i, (a, b, turn) in enumerate(runs):
            if turn:
                words.append(f"(arc {xy('start', place(a))} {xy('mid', place(middle(a, b, turn)))} {xy('end', place(b))})")
            elif not i or not runs[i - 1][2]:
                words.append(xy("xy", place(a)))
        if runs and math.dist(runs[-1][1], runs[0][0]) > 1e-6 and not runs[-1][2]:
            words.append(xy("xy", place(runs[-1][1])))
        return f"(pts {' '.join(words)})"

    def figures(self, row: list[Any], place: Place, word: str, under: bool, turn: float, key: object) -> list[str]:
        """`word` is gr or fp; `turn` is the part's."""
        kind = row[0]
        number_ = row[3] if kind in ("STRING", "IMAGE", "DIMENSION") else row[4]
        layer, found = self.layer(number_, under), []
        end = lambda i=0: f'(layer "{layer}") (uuid {quoted(self.uid((key, row[1], i)))}))'  # noqa: E731
        if not layer:
            self.lost[f"figures on the layer {self.titles.get(number_, number_)}"] += 1
            return []
        net = f" {self.net(self.nets.get(row[3], ''))}" if word == "gr" and layer.endswith(".Cu") and kind == "FILL" and row[3] else ""

        def area(paths: list[list[Any]], i: int = 0) -> None:
            head = f"({word}_poly"
            style = "(stroke (width 0) (type solid)) (fill solid)"
            if len(paths) == 1:
                raw = paths[0]
                if raw and raw[0] == "CIRCLE":
                    c, rim = place((raw[1], raw[2])), place((raw[1] + raw[3], raw[2]))
                    found.append(f"({word}_circle {xy('center', c)} {xy('end', rim)} {style}{net} {end(i)}")
                elif len(flat(raw)) > 2:
                    found.append(f"{head} {self.pts(raw, place)} {style}{net} {end(i)}")
                return
            for ring, holes in islands([flat(p) for p in paths]):
                points = keyholed(ring, holes) if holes else ring
                found.append(f"{head} (pts {' '.join(xy('xy', place(p)) for p in points)}) {style}{net} {end((i, len(found)))}")

        def lines(raw: list[Any], width: float) -> None:
            pen = f"(stroke (width {num(max(width * MIL, 0.0) or 0.1)}) (type solid))"
            if raw and raw[0] == "CIRCLE":
                c, rim = place((raw[1], raw[2])), place((raw[1] + raw[3], raw[2]))
                found.append(f"({word}_circle {xy('center', c)} {xy('end', rim)} {pen} (fill none) {end()}")
                return
            for i, (a, b, sweep) in enumerate(smooth(runs_of(raw)) if layer == "Edge.Cuts" else runs_of(raw)):
                found.append(f"({word}_arc {xy('start', place(a))} {xy('mid', place(middle(a, b, sweep)))} {xy('end', place(b))} {pen} {end(i)}"
                             if sweep else f"({word}_line {xy('start', place(a))} {xy('end', place(b))} {pen} {end(i)}")

        if kind == "POLY":
            lines(row[6], row[5] or 0.0)
        elif kind == "LINE":
            lines([row[5], row[6], "L", row[7], row[8]], row[9] or 0.0)
        elif kind == "ARC":
            lines([row[5], row[6], "ARC", row[9], row[7], row[8]], row[10] or 0.0)
        elif kind == "FILL":
            area(paths_of(row))
        elif kind == "IMAGE":
            rings = [flat(p) for p in (row[10] if row[10] and isinstance(row[10][0], list) else [row[10]])]
            spots = [p for ring in rings for p in ring]
            if not spots:
                return []
            x0, y0, x1, y1 = box_of(spots)
            sx, sy = row[6] / ((x1 - x0) or 1.0), row[7] / ((y1 - y0) or 1.0)
            angle, flip = math.radians(number(row[8])), bool(row[9])
            fit = lambda p: transform(((p[0] - x0) * sx, (p[1] - y1) * sy), at=(row[4], row[5]), angle=angle, flip_x=flip)  # noqa: E731
            for ring, holes in islands([[fit(p) for p in ring] for ring in rings]):
                points = keyholed(ring, holes) if holes else ring
                found.append(f"({word}_poly (pts {' '.join(xy('xy', place(p)) for p in points)}) (stroke (width 0) (type solid)) (fill solid) "
                             f"{end(len(found))}")
        elif kind == "DIMENSION":
            c = row[8]
            if row[2] != "LENGTH" or len(c) < 8:
                self.lost["dimensions that are not of a length"] += 1
                return []
            lines([c[0], c[1], "L", *c[2:8]], row[5] or 6.0)
            long, (a, b) = math.dist(c[2:4], c[4:6]), (tuple(c[2:4]), tuple(c[4:6]))
            shown = {"mm": long * MIL, "cm": long * MIL / 10, "inch": long / 1000, "mil": long}.get(row[4], long * MIL)
            lean = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180
            found.append(self.text("gr_text", f"{shown:.{int(row[6] or 0)}f}{row[4]}", place(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)),
                                   60.0, 6.0, 6, lean, False, layer, (key, row[1], "text")))
            self.changed["dimensions, now lines and a text"] += 1
        elif kind == "STRING" and str(row[6] or "").strip():
            mirrored = (number_ in FLIP and number_ % 2 == 0) != bool(row[16])
            if number_ == BOTTOM:
                mirrored = not row[16]
            elif number_ == TOP:
                mirrored = bool(row[16])
            angle = -number(row[13]) if mirrored else number(row[13])
            if under:
                mirrored, angle = not mirrored, 180 - angle
            found.append(self.text(f"{word}_text" + (" user" if word == "fp" else ""), str(row[6]), place((row[4], row[5])), row[8], row[9],
                                   row[12], angle + turn, mirrored, layer, (key, row[1]), knockout=bool(row[14])))
        return found

    def text(self, head: str, text: str, at: Point, size: Any, stroke: Any, origin: Any, angle: float, mirrored: bool, layer: str,
             key: object, hide: bool = False, knockout: bool = False) -> str:
        across, up = ORIGINS[(int(origin or 5) - 1) % 9].split("_")
        words = [w.lower() for w in (across, up) if w not in ("CENTER", "MIDDLE")] + ["mirror"] * mirrored
        justify = " ".join(words)
        height = number(size, 45.0) or 45.0
        pen = min(number(stroke, 6.0) or 6.0, height * 0.7 / 4)
        return (f"({head} {quoted(text)} (at {num(at[0])} {num(at[1])} {num(angle % 360)}){'' if head == 'gr_text' else ' (unlocked yes)'} "
                f'(layer "{layer}"{" knockout" if knockout else ""}){" (hide yes)" if hide else ""} (uuid {quoted(self.uid((key, "text")))}) '
                f"(effects (font (size {num(height * 0.7 * MIL)} {num(height * 0.6 * MIL)}) (thickness {num(pen * MIL)}))"
                f"{f' (justify {justify})' if words else ''}))")

    # ---- pads

    def pad(self, row: list[Any], origin: Point, turn: float, under: bool, net: str, ref: str, key: object) -> str:
        side, own = -1.0 if under else 1.0, number(row[8])
        layer = FLIP.get(row[4], row[4]) if under else row[4]
        shape, hole = row[10] or ["?"], row[9]
        kind, name = str(shape[0]), str(row[5] or "")
        local = lambda p: ((p[0] - origin[0]) * MIL, -side * (p[1] - origin[1]) * MIL)  # noqa: E731
        drill = [number(hole[1]), number(hole[2])] if hole else [0.0, 0.0]
        shift = (number(row[12]), number(row[13])) if min(drill) and len(row) > 13 else (0.0, 0.0)
        at = transform(shift, at=(row[6], row[7]), angle=math.radians(own))
        angle, extra, size = turn + side * own, "", ""
        if kind == "POLY" or kind in ("ELLIPSE", "ROUND") and abs(shape[1] - shape[2]) > 1e-6:
            if kind == "POLY":
                raw, ring = shape[1], flat(shape[1])
            else:  # an oval of unequal sides, turned about its own centre
                ring = [transform(p, at=(row[6], row[7]), angle=math.radians(own)) for p in _pad_outline(shape, Counter())]  # type: ignore[union-attr]
                raw = [c for p in ring for c in p]
            if len(ring) < 3:
                raise ValueError(f"{ref}.{name}: a drawn pad without an area")
            room = _room(at, ring)
            if room < 0.4 and not min(drill):  # KiCad's pad holds on to a point of its own copper
                at = _roomiest(ring, at)
                room = _room(at, ring)
            here, angle, word = local(at), turn, "custom"
            size = num(max(2 * room * MIL * 0.98, 0.01))
            size = f"{size} {size}"
            points = self.pts(raw, lambda p: (local(p)[0] - here[0], local(p)[1] - here[1]))
            extra = f" (options (clearance outline) (anchor circle)) (primitives (gr_poly {points} (width 0) (fill yes)))"
        elif kind in ("RECT", "OVAL", "ELLIPSE", "ROUND"):
            w, h = float(shape[1]), float(shape[2])
            ratio = min(number(shape[3] if len(shape) > 3 else 0), 100.0) / 200 if kind == "RECT" else 0.0
            word = ("roundrect" if ratio else "rect") if kind == "RECT" else "circle" if abs(w - h) < 1e-6 else "oval"
            size = f"{num(w * MIL)} {num(h * MIL)}"
            extra = f" (roundrect_rratio {num(ratio)})" if ratio else ""
        else:
            raise ValueError(f"{ref}.{name}: a pad of the shape {kind}, which this does not know")
        if row[11]:
            self.lost["pads whose shape differs from layer to layer: the shape of the first layer stands on all"] += 1
        plated = len(row) <= 15 or bool(row[15]) or bool(net)
        openings = [None if len(row) <= 17 + i else row[17 + i] for i in range(4)]  # mask above and below, paste above and below
        if under:
            openings = [openings[i] for i in (1, 0, 3, 2)]
        shut = [v is not None and v <= CLOSED for v in openings]
        bore = ""
        if min(drill):
            long = drill[::-1] if len(row) > 14 and round(number(row[14]) / 90) % 2 else drill
            off = f" (offset {num(-shift[0] * MIL)} {num(side * shift[1] * MIL)})" if any(shift) else ""
            bore = f" (drill {num(long[0] * MIL)}{off})" if abs(long[0] - long[1]) < 1e-6 else f" (drill oval {num(long[0] * MIL)} {num(long[1] * MIL)}{off})"
            sort = "thru_hole" if plated else "np_thru_hole"
            layers = ["*.Cu", *(["*.Mask"] if not any(shut[:2]) else [n for n, s in (("F.Mask", shut[0]), ("B.Mask", shut[1])) if not s])]
        else:
            sort = "smd"
            sides = [i for i, one in enumerate((TOP, BOTTOM)) if layer in (one, MULTI)]
            layers = [self.copper[layer]] if layer in self.copper else ["*.Cu"] if layer == MULTI else []
            layers += [f"{'FB'[i]}.{what}" for i in sides for what, s in (("Paste", shut[2 + i]), ("Mask", shut[i])) if not s]
        given = [v for v, s in zip(openings, shut) if v is not None and not s]
        usual = number(self.rules.get("SOLDER").get("pad"), 2.0), number(self.rules.get("PASTE").get("pad"))
        margins = ""
        for word_, pair, common in (("solder_mask_margin", (0, 1), usual[0]), ("solder_paste_margin", (2, 3), usual[1])):
            values = [openings[i] for i in pair if openings[i] is not None and not shut[i]]
            if values and given and abs(max(values) - common) > 1e-4:
                margins += f" ({word_} {num(max(values) * MIL)})"
        here = local(at)
        return (f"(pad {quoted(name)} {sort} {word} (at {num(here[0])} {num(here[1])} {num(angle % 360)}) (size {size}){bore} "
                f"(layers {' '.join(quoted(n) for n in layers)}){extra if word == 'roundrect' else ''}"
                f"{f' {self.net(net)[:-1]} {quoted(net)})' if net and sort != 'np_thru_hole' else ''}{margins}"
                f"{extra if word == 'custom' else ''} (uuid {quoted(self.uid((key, 'pad', row[1])))}))")

    def copper_of_pad(self, row: list[Any], home: str, origin: Point, turn: float, under: bool, net: str, key: object) -> str:
        """Copper drawn in a footprint on one of its pads: one more pad of that number, or KiCad sees a short circuit."""
        side = -1.0 if under else 1.0
        local = lambda p: ((p[0] - origin[0]) * MIL, -side * (p[1] - origin[1]) * MIL)  # noqa: E731
        if row[0] == "FILL":
            ring = flat(paths_of(row)[0])
            at = _roomiest(ring, ring[0])
            size = max(2 * _room(at, ring) * MIL * 0.98, 0.01)
        else:
            at, size = runs_of(row[6])[0][0], max((row[5] or 0.0) * MIL, 0.01)
        here = local(at)
        place = lambda p: (local(p)[0] - here[0], local(p)[1] - here[1])  # noqa: E731
        if row[0] == "FILL":
            parts = [f"(gr_poly {self.pts(paths_of(row)[0], place)} (width 0) (fill yes))"]
            if len(paths_of(row)) > 1:
                parts = [f"(gr_poly (pts {' '.join(xy('xy', place(p)) for p in (keyholed(r, holes) if holes else r))}) (width 0) (fill yes))"
                         for r, holes in islands([flat(p) for p in paths_of(row)])]
        else:
            parts = [f"(gr_arc {xy('start', place(a))} {xy('mid', place(middle(a, b, sweep)))} {xy('end', place(b))} (width {num(size)}))" if sweep else
                     f"(gr_line {xy('start', place(a))} {xy('end', place(b))} (width {num(size)}))" for a, b, sweep in runs_of(row[6])]
        return (f"(pad {quoted(home)} smd custom (at {num(here[0])} {num(here[1])} {num(turn % 360)}) (size {num(size)} {num(size)}) "
                f"(layers {quoted(self.layer(row[4], under))}){f' {self.net(net)[:-1]} {quoted(net)})' if net else ''} "
                f"(options (clearance outline) (anchor circle)) (primitives {' '.join(parts)}) (uuid {quoted(self.uid((key, 'copper', row[1])))}))")

    # ---- footprints

    def homes_of(self, source: Rows) -> tuple[dict[str, str], list[set[str]]]:
        """Copper drawn in a footprint -> the number of the pads it touches, itself or through other copper, if they have
        but one; and the numbers that such copper joins."""
        touching = lambda a, b: a[0] & b[0] and distance(a[1], b[1]) < 0.01  # noqa: E731
        pads, drawn = [], []
        for row in source:
            if row[0] == "PAD":
                land, own = _pad_outline(row[10], Counter()), math.radians(number(row[8]))
                about = lambda p, row=row, own=own: p if row[10][0] == "POLY" else transform(p, at=(row[6], row[7]), angle=own)  # noqa: E731
                shape = Shape(tuple(about(p) for p in land[:2]), land[2]) if isinstance(land, tuple) else \
                    Shape(tuple(about(p) for p in land), filled=True)
                pads.append(({TOP, BOTTOM} if row[4] == MULTI else {row[4]}, shape, str(row[5])))
            elif row[0] == "FILL" and row[4] in (TOP, BOTTOM) and paths_of(row) and len(flat(paths_of(row)[0])) > 2:
                drawn.append(({row[4]}, Shape(tuple(flat(paths_of(row)[0])), filled=True), str(row[1])))
            elif row[0] == "POLY" and row[4] in (TOP, BOTTOM) and runs_of(row[6]):
                drawn.append(({row[4]}, Shape(tuple(_path(row[6])[0]), (row[5] or 0.0) / 2), str(row[1])))
        found: dict[str, set[str]] = {ident: {p[2] for p in pads if touching(p, (on, shape))} for on, shape, ident in drawn}
        for _ in drawn:
            for on, shape, ident in drawn:
                for other_on, other, name in drawn:
                    if name != ident and found[name] - found[ident] and touching((on, shape), (other_on, other)):
                        found[ident] |= found[name]
        ties: list[set[str]] = []
        for homes in (h for h in found.values() if len(h) > 1):
            joined = [t for t in ties if t & homes]
            ties = [t for t in ties if not t & homes] + [homes.union(*joined)]
        return {ident: next(iter(homes)) for ident, homes in found.items() if len(homes) == 1}, ties

    def footprint(self, source: Rows, turn: float, under: bool, ref: str, net_of: Callable[[str], str], key: object) -> tuple[list[str], str]:
        """What stands in a footprint, for one on the board or, unturned, for the library; and its kind."""
        origin = next(((number(r[1]), number(r[2])) for r in source if r[0] == "CANVAS"), (0.0, 0.0))
        side = -1.0 if under else 1.0
        place = lambda p: ((p[0] - origin[0]) * MIL, -side * (p[1] - origin[1]) * MIL)  # noqa: E731
        homes, ties = self.homes_of(source)
        found, pads = [], [r for r in source if r[0] == "PAD"]
        if ties:
            found.append(f"(net_tie_pad_groups {' '.join(quoted(', '.join(sorted(t))) for t in ties)})")
        idle = Counter[str]()
        for row in source:
            if row[0] == "PAD":
                net = net_of(str(row[5]))
                if net.startswith("unconnected-(") and net not in self.wired:  # several pads of one number: KiCad gives each a net, not to be joined
                    idle[net] += 1
                    net += f"_{idle[net] - 1}" if idle[net] > 1 else ""
                found.append(self.pad(row, origin, turn, under, net, ref, key))
            elif row[0] == "VIA":  # a part of the pad it lies in
                home = next((str(p[5]) for p in pads if _within((row[5], row[6]), p)), "")
                as_pad = ["PAD", row[1], 0, "", MULTI, home, row[5], row[6], 0, ["ROUND", row[7], row[7]], ["ELLIPSE", row[8], row[8]], [], 0, 0, 0, 1, 0,
                          CLOSED, CLOSED]
                found.append(self.pad(as_pad, origin, turn, under, net_of(home), ref, key))
            elif row[0] in ("FILL", "POLY") and str(row[1]) in homes and row[4] in (TOP, BOTTOM):
                found.append(self.copper_of_pad(row, homes[str(row[1])], origin, turn, under, net_of(homes[str(row[1])]), key))
            elif row[0] == "FILL" and row[4] == MULTI and paths_of(row) and paths_of(row)[0][0] == "CIRCLE":
                _, x, y, r = paths_of(row)[0][:4]
                x, y = place((x, y))
                found.append(f'(pad "" np_thru_hole circle (at {num(x)} {num(y)}) (size {num(2 * r * MIL)} {num(2 * r * MIL)}) '
                             f'(drill {num(2 * r * MIL)}) (layers "*.Cu" "*.Mask") (uuid {quoted(self.uid((key, row[1])))}))')
            elif row[0] == "FILL" and row[4] == MULTI and paths_of(row):
                found += self.figures(["POLY", row[1], 0, "", OUTLINE, 4.0, paths_of(row)[0]], place, "fp", under, turn, key)
            elif row[0] == "REGION":
                found += self.region(row, place, under, key)
            elif row[0] in ("POLY", "LINE", "ARC", "FILL", "STRING", "IMAGE"):
                found += self.figures(row, place, "fp", under, turn, key)
        drilled = any(r[9] and min(number(r[9][1]), number(r[9][2])) for r in pads)
        return found, "through_hole" if drilled else "smd"

    def component(self, row: list[Any]) -> str:
        cid, (x, y), turn, under = str(row[1]), (row[4], row[5]), number(row[6]), row[3] == BOTTOM
        mine = self.attrs.get(row[1], {})
        device = self.project.devices.get(str(mine.get("Device") or ""), {})
        ref, uuid = self.refs[cid], str(mine.get("Footprint") or device.get("Footprint") or "")
        source = self.own.get(cid) or self.project.footprints.get(uuid)
        placed = self.parts.get(ref) if ref else None
        name = placed.fields["Footprint"].rpartition(":")[2] if placed and placed.fields["Footprint"] else self.footprint_name(uuid)
        if source is None:
            self.lost["footprints that the project does not hold: their parts have no pads"] += 1
        elif name not in self.library and (kept := self.project.footprints.get(uuid) or source) and not (placed and uuid not in self.project.footprints):
            self.library[name] = self.library_text(name, kept)
        for r in source or ():
            if r[0] == "VIA":
                centre = next(((number(c[1]), number(c[2])) for c in source if c[0] == "CANVAS"), (0.0, 0.0))
                home = next((str(p[5]) for p in source if p[0] == "PAD" and _within((r[5], r[6]), p)), "")
                spot = transform((r[5] - centre[0], r[6] - centre[1]), at=(x, y), angle=math.radians(turn), flip_y=under)
                self.extra_pads.append((ref, home, "", spot, r[7], r[8]))
        homes, _ = self.homes_of(source or [])
        self.homes += [homes.get(str(r[1])) for r in source or () if r[4:5] and r[4] in (TOP, BOTTOM) and (
            r[0] == "FILL" and len(r) > 7 and r[7] or r[0] == "POLY" and len(_path(r[6])[0]) >= 2)]
        if cid in self.own:
            self.changed["parts whose footprint is changed on this board alone: they differ from the library as they did"] += 1
        nets = {str(r[2]): str(r[3] or "") for r in self.by_kind["PAD_NET"] if str(r[1]) == cid} if source else {}

        def net_of(pad: str) -> str:
            if net := nets.get(pad):
                return self.nets[net]
            idle = self.on_sheets.get((ref, pad), "")
            return idle if idle.startswith("unconnected-(") else ""

        items, kind = self.footprint(source or [], turn, under, ref, net_of, cid)
        fields = dict(placed.fields) if placed else named_fields(self.project, mine, device, self.title, name)
        at = self.spot((x, y))
        shown = {r[7]: r for r in self.by_kind["ATTR"] if str(r[3]) == cid}
        texts, side = [], "B" if under else "F"
        for i, (field_, value) in enumerate([("Reference", ref), *fields.items()]):
            mark = shown.get("Designator" if field_ == "Reference" else field_)
            seen = mark is not None and mark[10] and mark[5] is not None and self.layer(mark[4])
            if seen and mark is not None:
                spot = transform((mark[5] - x, mark[6] - y), angle=math.radians(-turn))
                mirrored = (mark[4] in (4, 6, 8, 10, BOTTOM)) != bool(mark[20] if len(mark) > 20 else 0)
                angle = -number(mark[17]) if mirrored else number(mark[17])
                texts.append(self.text(f"property {quoted(field_)}", value, (spot[0] * MIL, -spot[1] * MIL), mark[12], mark[13], mark[16], angle,
                                       mirrored, self.layer(mark[4]), (cid, field_), knockout=bool(mark[18])))
            else:
                texts.append(f'(property {quoted(field_)} {quoted(value)} (at 0 0 {num(turn % 360)}) (unlocked yes) (layer "{side}.{"SilkS" if not i else "Fab"}") '
                             f"(hide yes) (uuid {quoted(self.uid((cid, field_)))}) (effects (font (size 1 1) (thickness 0.15)){' (justify mirror)' if under else ''}))")
        in_bom = placed.in_bom if placed else not switched_off(mine, device, "Add into BOM")
        words = [kind, *(["board_only"] if placed is None else []), *([] if in_bom else ["exclude_from_bom"])]
        # KiCad's board leaves the root's own id out of the path
        where = f'(path {quoted("/" + placed.path.split("/", 2)[2])}) (sheetname {quoted("/" if placed.path.count("/") == 2 else f"/{placed.sheet}/")}) ' \
                f"(sheetfile {quoted(placed.file + '.kicad_sch')})" if placed else ""
        return "\n  ".join([f'(footprint {quoted(f"{self.title}:{name}")} (layer "{side}.Cu") (uuid {quoted(self.uid(cid))}) '
                            f"(at {num(at[0])} {num(at[1])} {num(turn % 360)})", *texts, where, f"(attr {' '.join(words)})", *items]) + ")"

    def library_text(self, name: str, source: Rows) -> str:
        items, kind = self.footprint(source, 0.0, False, "", lambda _: "", "")
        hidden = "(hide yes) (effects (font (size 1 1) (thickness 0.15)))"
        return "\n ".join([f'(footprint {quoted(name)} (version 20240108) (generator "makepcb") (layer "F.Cu")',
                            f'(property "Reference" "REF**" (at 0 0 0) (layer "F.SilkS") {hidden})',
                            f'(property "Value" {quoted(name)} (at 0 0 0) (layer "F.Fab") {hidden})', f"(attr {kind})", *items]) + ")\n"

    def lone(self, item: str, at: Point, what: str, key: object, nth: str) -> str:
        """A footprint of one pad or hole, for what EasyEDA lets lie on the board itself."""
        self.board_refs.add(nth)
        x, y = self.spot(at)
        hidden = '(hide yes) (effects (font (size 1 1) (thickness 0.15)))'
        return (f'(footprint {quoted(what)} (layer "F.Cu") (uuid {quoted(self.uid(("lone", key)))}) (at {num(x)} {num(y)}) '
                f'(property "Reference" {quoted(nth)} (at 0 0 0) (layer "F.SilkS") {hidden}) '
                f'(property "Value" {quoted(what)} (at 0 0 0) (layer "F.Fab") {hidden}) (attr board_only exclude_from_pos_files exclude_from_bom) {item})')

    # ---- areas

    def region(self, row: list[Any], place: Place, under: bool, key: object) -> list[str]:
        bans = {str(b) for b in row[5] or ()}
        if not bans or not row[6] or len(flat(row[6][0])) < 3:
            self.lost["areas that keep nothing out"] += 1
            return []
        layer = '(layers "*.Cu")' if row[3] == MULTI else f'(layer "{self.layer(row[3], under)}")'
        if '""' in layer or row[3] not in self.index and row[3] != MULTI:
            self.lost["keep-out areas on layers without copper"] += 1
            return []
        ban = lambda *words: "not_allowed" if bans & set(words) else "allowed"  # noqa: E731
        return [f'(zone (net 0) (net_name "") {layer} (uuid {quoted(self.uid((key, row[1])))}) (hatch edge 0.5) (connect_pads (clearance 0)) '
                f"(min_thickness 0.25) (keepout (tracks {ban('1', '5')}) (vias {ban('1', '5', 'VIA')}) (pads allowed) "
                f"(copperpour {ban('1', '7', 'COPPER')}) (footprints {ban('2')})) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
                f"(polygon {self.pts(row[6][0], place)}))"]

    def edges(self) -> list[str]:
        """The board's outline. KiCad wants it closed: ends that miss each other by a little are joined."""
        runs = [(run, row[5]) for row in self.by_kind["POLY"] if row[4] == OUTLINE and row[6][:1] != ["CIRCLE"] for run in smooth(runs_of(row[6]))]
        runs += [(((r[5], r[6]), (r[7], r[8]), r[9] if r[0] == "ARC" else 0.0), r[10] if r[0] == "ARC" else r[9])
                 for r in self.by_kind["LINE"] + self.by_kind["ARC"] if r[4] == OUTLINE]
        runs = [(run, width) for run, width in runs if math.dist(run[0], run[1]) >= SCRAP]
        ends = [(p, i) for i, (run, _) in enumerate(runs) for p in run[:2]]
        loose = [(p, i) for p, i in ends if not any(j != i and math.dist(p, q) * MIL < 0.005 for q, j in ends)]
        while loose:
            p, i = loose.pop()
            near = min((e for e in loose if e[1] != i), key=lambda e: math.dist(p, e[0]), default=None)
            if near and math.dist(p, near[0]) < GAP:
                loose.remove(near)
                runs.append(((p, near[0], 0.0), runs[i][1]))
                self.changed["gaps of less than 0.1 mm in the board's outline, closed"] += 1
        found = []
        for i, ((a, b, turn), width) in enumerate(runs):
            mid = f" {xy('mid', self.spot(middle(a, b, turn)))}" if turn else ""
            found.append(f"(gr_{'arc' if turn else 'line'} {xy('start', self.spot(a))}{mid} {xy('end', self.spot(b))} (stroke (width {num((width or 4.0) * MIL)}) "
                         f'(type solid)) (layer "Edge.Cuts") (uuid {quoted(self.uid(("edge", i)))}))')
        return found

    def pours(self) -> list[str]:
        found, rule = [], self.rules.get("COPPER")
        last = max((int(r[7] or 0) for r in self.by_kind["POUR"]), default=0)
        gap = max((self.rules.gap(POURS, k) for k in COPPER_KINDS), default=10.0) * MIL
        for row in self.by_kind["POUR"]:
            paths = [p for p in row[8] or [] if len(flat(p)) > 2]
            if row[4] not in self.index or not paths:
                self.lost["pours on layers without copper"] += 1
                continue
            thin = min(max(number(row[5]) * MIL, 0.1), 0.3)
            joined = "yes " if rule.get("smd") and rule.get("plated") else "thru_hole_only " if rule.get("smd") else ""
            if rule.get("plated") and not rule.get("smd"):
                self.changed["pours that join plated pads solidly and SMD pads by spokes: spokes for both"] += 1
            if len(row) > 9 and row[9] and row[9][0] not in (None, "SOLID"):
                self.changed["pours drawn as a grid, solid here"] += 1
            name = self.nets.get(row[3], "") if row[3] else ""
            polygons = " ".join(f"(polygon {self.pts(p, self.spot)})" for p in paths)
            found.append(
                f'(zone {self.net(name)} (net_name {quoted(name)}) (layer "{self.copper[row[4]]}") (uuid {quoted(self.uid(row[1]))}) '
                f"(name {quoted(row[6] or '')}) (hatch edge 0.5) (priority {last - int(row[7] or 0)}) (connect_pads {joined}(clearance {num(gap)})) "
                f"(min_thickness {num(thin)}) (fill yes (thermal_gap {num(max(number(rule.get('gap'), 10.0) * MIL, 0.05))}) "
                f"(thermal_bridge_width {num(max(number(rule.get('spoke'), 10.0) * MIL, thin))}) "
                f"(island_removal_mode {1 if len(row) > 10 and row[10] else 0})) {polygons})")
        return found

    # ---- the board

    def text_of(self) -> str:
        spans = {b[0]: (b[1], b[2]) for r in self.by_kind["RULE"] if r[1] == "4" for b in r[4] or [] if isinstance(b, list) and len(b) > 2}
        body = [self.component(row) for row in self.by_kind["COMPONENT"]]
        used = {ref for ref in self.refs.values()}
        fresh = lambda letter: next(n for i in range(1, 10 ** 6) if (n := f"{letter}{i}") not in used and not used.add(n))  # type: ignore[func-returns-value] # noqa: E731
        for row in self.by_kind["PAD"]:
            ref = fresh("PAD")
            body.append(self.lone(self.pad(row, (row[6], row[7]), 0.0, False, self.nets.get(row[3], "") if row[3] else "", ref, ("board", row[1])),
                                  (row[6], row[7]), "Pad", row[1], ref))
            self.changed["pads that lie on the board itself, each a footprint here"] += 1
        for row in self.by_kind["FILL"]:
            if row[4] != MULTI or not paths_of(row):
                body += self.figures(row, self.spot, "gr", False, 0.0, "board")
            elif paths_of(row)[0][0] == "CIRCLE":
                _, x, y, r = paths_of(row)[0][:4]
                size = num(2 * r * MIL)
                body.append(self.lone(f'(pad "" np_thru_hole circle (at 0 0) (size {size} {size}) (drill {size}) (layers "*.Cu" "*.Mask") '
                                      f"(uuid {quoted(self.uid(('hole', row[1])))}))", (x, y), "Hole", row[1], fresh("H")))
                self.changed["holes of the board itself, each a footprint here"] += 1
            else:
                body += self.figures(["POLY", row[1], 0, "", OUTLINE, 4.0, paths_of(row)[0]], self.spot, "gr", False, 0.0, "board")
        body += self.edges()
        for kind in ("POLY", "STRING", "IMAGE", "DIMENSION"):
            for row in self.by_kind[kind]:
                if kind != "POLY" or row[4] != OUTLINE or row[6][:1] == ["CIRCLE"]:
                    body += self.figures(row, self.spot, "gr", False, 0.0, "board")
        for row in (r for r in self.by_kind["LINE"] + self.by_kind["ARC"] if r[4] != OUTLINE):
            a, b, arc = (row[5], row[6]), (row[7], row[8]), row[0] == "ARC" and abs(row[9]) > 1e-6
            if row[4] not in self.index:
                body += self.figures(row, self.spot, "gr", False, 0.0, "board")
            elif a == b:
                self.changed["tracks of no length, left out"] += 1
            else:
                mid = f" {xy('mid', self.spot(middle(a, b, row[9])))}" if arc else ""
                body.append(f"({'arc' if arc else 'segment'} {xy('start', self.spot(a))}{mid} {xy('end', self.spot(b))} "
                            f"(width {num((row[10] if row[0] == 'ARC' else row[9]) * MIL)}) (layer \"{self.copper[row[4]]}\") "
                            f"{self.net(self.nets.get(row[3], '') if row[3] else '')} (uuid {quoted(self.uid(row[1]))}))")
        reached = {(net, round(x), round(y)) for r in self.by_kind["LINE"] + self.by_kind["ARC"] for net in [r[3]] for x, y in (r[5:7], r[7:9])}
        for row in self.by_kind["VIA"]:
            ends = spans.get(row[4])
            pair = [self.copper.get(e, "") for e in ends] if ends else ["F.Cu", "B.Cu"]
            blind = " blind" if ends and set(ends) != {TOP, BOTTOM} else ""
            x, y = self.spot((row[5], row[6]))
            body.append(f"(via{blind} (at {num(x)} {num(y)}) (size {num(row[8] * MIL)}) (drill {num(row[7] * MIL)}) "
                        f"(layers {' '.join(quoted(n) for n in pair)}) "
                        # without this KiCad gives a via that no track reaches the net of what it touches
                        f"{'' if (row[3], round(row[5]), round(row[6])) in reached else '(free yes) '}{self.net(self.nets.get(row[3], '') if row[3] else '')} (uuid {quoted(self.uid(row[1]))}))")
        for row in self.by_kind["TEARDROP"]:
            body += self.figures(["FILL", row[1], 0, row[2], row[3], 0, 0, [row[4]]], self.spot, "gr", False, 0.0, "board")
        if self.by_kind["TEARDROP"]:
            self.changed["teardrops, now areas of copper: KiCad's own are redrawn when it is told to"] = len(self.by_kind["TEARDROP"])
        body += self.pours()
        for row in self.by_kind["REGION"]:
            body += self.region(row, self.spot, False, "board")
        for kind, what in (("OBJ", "pictures in colour on the board"), ("FPC_FILL", "stiffeners of a flexible board"), ("SHELL", "the shell of the device"),
                           ("CREASE", "bends of a flexible board")):
            if self.by_kind[kind]:
                self.lost[what] += len(self.by_kind[kind])
        used_layers = sorted(self.copper.items(), key=lambda c: self.index[c[0]])
        copper = [f'({0 if n == "F.Cu" else 31 if n == "B.Cu" else self.index[k]} "{n}" signal' +
                  (f" {quoted(self.titles[k])})" if k not in (TOP, BOTTOM) else ")") for k, n in used_layers]
        thick, stack = self.stackup()
        solder, paste = number(self.rules.get("SOLDER").get("pad"), 2.0) * MIL, number(self.rules.get("PASTE").get("pad")) * MIL
        size = f'"{self.paper[0]}"' + (f" {num(self.paper[1][0])} {num(self.paper[1][1])}" if self.paper[0] == "User" else "")
        setup = f"(setup {stack}(pad_to_mask_clearance {num(solder)}) (pad_to_paste_clearance {num(paste)}) " \
                f"(allow_soldermask_bridges_in_footprints yes) {xy('aux_axis_origin', self.origin)} {xy('grid_origin', self.origin)})"
        return "\n ".join([
            f'(kicad_pcb (version 20240108) (generator "makepcb") (generator_version "1.0") (general (thickness {num(thick)})) (paper {size})',
            f"(title_block (title {quoted(self.project.names.get(self.key, '') or self.title)}))",
            f"(layers {' '.join(copper)} {' '.join(f'({i} {quoted(n)} user)' for i, n in KICAD_LAYERS)})", setup,
            *(f"(net {i} {quoted(n)})" for n, i in self.numbers.items()), *body]) + ")\n"

    def stackup(self) -> tuple[float, str]:
        """The board's thickness and its layers, where the project says what lies between each two of copper."""
        items: list[tuple[str, list[Any]]] = []
        inside = False
        for row in self.by_kind["LAYER_PHYS"]:
            if row[1] in self.index:
                items.append(("copper", row))
                inside = row[1] != BOTTOM
            elif inside and row[1] > 100 and number(row[3]):
                items.append(("core", row))
        kinds = [k for k, _ in items]
        if kinds.count("copper") != len(self.index) or any(a == b == "copper" for a, b in pairwise(kinds)) or kinds[-1:] != ["copper"]:
            return 1.6, ""
        masks = {r[1]: r for r in self.by_kind["LAYER_PHYS"] if r[1] in (5, 6)}

        def layer(name: str, kind: str, row: list[Any] | None) -> str:
            row = row or [None] * 6
            more = f" (thickness {num(number(row[3]) * MIL)})" if number(row[3]) else ""
            more += f" (material {quoted(row[2])})" if row[2] else ""
            more += f" (epsilon_r {num(number(row[4]))}) (loss_tangent {num(number(row[5]))})" if number(row[4]) else ""
            return f"(layer {quoted(name)} (type {quoted(kind)}){more})"

        words = [layer("F.SilkS", "Top Silk Screen", None), layer("F.Paste", "Top Solder Paste", None), layer("F.Mask", "Top Solder Mask", masks.get(5))]
        nth = 0
        for kind, row in items:
            nth += kind == "core"
            words.append(layer(self.copper[row[1]], "copper", row) if kind == "copper" else layer(f"dielectric {nth}", "core", row))
        words += [layer("B.Mask", "Bottom Solder Mask", masks.get(6)), layer("B.Paste", "Bottom Solder Paste", None),
                  layer("B.SilkS", "Bottom Silk Screen", None)]
        total = sum(number(row[3]) for _, row in items) + sum(number(r[3]) for r in masks.values())
        return round(total * MIL, 4), f'(stackup {" ".join(words)} (copper_finish "None") (dielectric_constraints no)) '

    # ---- rules

    def settings(self) -> tuple[dict[str, Any], str]:
        """The rules as the project's settings and as custom rules, for what KiCad's classes cannot say."""
        rules, mm = self.rules, lambda v, usual=0.0: round(number(v, usual) * MIL, 4)  # noqa: E731
        lines = [r[10] if r[0] == "ARC" else r[9] for kind in ("LINE", "ARC") for r in self.by_kind[kind] if r[4] in self.copper]
        vias = self.by_kind["VIA"]

        def limit(value: Any, usual: float, sizes: list[Any]) -> float:
            """A least size in mm. EasyEDA rounds a rule and what was drawn by it apart: a size a hair below is the limit."""
            least = round(number(value, usual) * MIL, 6)
            return min((s for s in (round(number(size) * MIL, 6) for size in sizes) if least - 1e-4 < s < least), default=least)

        custom: list[str] = []

        def rule(name: str, constraint: str, terms: list[str]) -> None:
            custom.append(f"(rule {quoted(name)}\n  (condition {quoted(' || '.join(terms))})\n  (constraint {constraint}))")

        def spacing(name: str | None, kind: str) -> float:
            """One rule for each clearance that is not that of two tracks."""
            base, own = mm(rules.gap(0, 0, name)), f" && A.NetClass == '{kind}'" if kind else ""
            groups: dict[float, list[str]] = defaultdict(list)
            kinds = list(COPPER_KINDS)
            for i, a in enumerate(kinds):
                for b in kinds[i:]:
                    if (v := mm(rules.gap(a, b, name))) != base:
                        groups[v].append(f"(A.{COPPER_KINDS[a]} && B.{COPPER_KINDS[b]}{own})")
                        if own and a != b:
                            groups[v].append(f"(A.{COPPER_KINDS[b]} && B.{COPPER_KINDS[a]}{own})")
            for v, terms in sorted(groups.items()):
                rule(f"clearance {num(v)}{' ' + kind if kind else ''}", f"clearance (min {num(v)}mm)", terms)
            return base

        def class_of(name: str, given: dict[str, str]) -> dict[str, Any]:
            track, via, pair = (rules.get(k, given.get(k)) for k in ("TRACK", "RADIUS", "DIFFER_ENTAIL"))
            return {"name": name, "clearance": mm(rules.gap(0, 0, given.get("SAFE"))), "track_width": mm(track.get("def"), 10),
                    "via_diameter": mm(via.get("def"), 24), "via_drill": mm(via.get("hole"), 12), "diff_pair_width": mm(pair.get("width"), 10),
                    "diff_pair_gap": mm(pair.get("gap"), 6), "diff_pair_via_gap": 0.25, "microvia_diameter": 0.3, "microvia_drill": 0.1,
                    "bus_width": 12, "wire_width": 6, "line_style": 0, "pcb_color": "rgba(0, 0, 0, 0.000)", "schematic_color": "rgba(0, 0, 0, 0.000)",
                    "priority": 2147483647 if name == "Default" else 0}

        spacing(None, "")
        copper = [k for k in COPPER_KINDS if k != 6]
        edges = {k: mm(rules.gap(EDGE, k)) for k in COPPER_KINDS}
        edge = min(edges.values())
        for v in sorted({*edges.values()} - {edge}):
            rule(f"edge {num(v)}", f"edge_clearance (min {num(v)}mm)", [f"A.{COPPER_KINDS[k]}" for k in COPPER_KINDS if edges[k] == v])
        for v in sorted({mm(rules.gap(HOLE, k)) for k in copper}):
            rule(f"hole without copper {num(v)}", f"hole_clearance (min {num(v)}mm)",
                 [f"(A.Pad_Type == 'NPTH, mechanical' && B.{COPPER_KINDS[k]})" for k in copper if mm(rules.gap(HOLE, k)) == v])
        classes, members = [class_of("Default", {})], []
        kinds: dict[tuple[tuple[str, str], ...], str] = {}
        names = Names()
        names.of("", "Default")
        for net, given in sorted(rules.nets.items()):
            given = {k: v for k, v in given.items() if k in ("SAFE", "TRACK", "RADIUS", "DIFFER_ENTAIL") and v in rules.tables.get(k, {})
                     and v != next(iter(rules.tables[k]))}
            if not given or net not in self.nets:
                continue
            mark = tuple(sorted(given.items()))
            if mark not in kinds:
                kinds[mark] = names.of(mark, " ".join(dict.fromkeys(given.values())).replace("'", "").replace(",", " "))
                classes.append(class_of(kinds[mark], given))
                if "SAFE" in given:
                    spacing(given["SAFE"], kinds[mark])
                if "TRACK" in given:
                    track = rules.get("TRACK", given["TRACK"])
                    rule(f"tracks {kinds[mark]}", f"track_width (min {num(limit(track.get('min'), 5, lines))}mm) (max {num(mm(track.get('max'), 100))}mm)",
                         [f"A.NetClass == '{kinds[mark]}'"])
            members.append({"netclass": kinds[mark], "pattern": self.nets[net]})
        track, via = rules.get("TRACK"), rules.get("RADIUS")
        least = min([mm(rules.gap(a, b, name)) for name in rules.tables.get("SAFE") or [None] for a in copper for b in copper], default=0.0)
        narrow = min([limit(t.get("min"), 5, lines) for t in rules.tables.get("TRACK", {}).values()], default=0.127)
        rule("widest track", f"track_width (max {num(mm(track.get('max'), 100))}mm)", ["A.Type == 'Track' && A.NetClass == 'Default'"])
        least_hole = limit(via.get("min_hole"), 5.9, [r[7] for r in vias])
        bored = [min(number(r[9][1]), number(r[9][2])) for rows in (self.by_kind["PAD"], *self.project.footprints.values(), *self.own.values())
                 for r in rows if r[0] == "PAD" and r[9]]
        if (smallest := min((round(b * MIL, 6) for b in bored if b), default=least_hole)) < least_hole:  # EasyEDA's rule is for vias alone
            rule("hole of a via", f"hole_size (min {num(least_hole)}mm)", ["A.Type == 'Via'"])
            least_hole = smallest
        settings = {
            "board": {"design_settings": {
                "defaults": {"zones": {"min_clearance": mm(rules.gap(POURS, 0), 10)}},
                "rules": {"min_clearance": least, "min_connection": 0.0, "min_copper_edge_clearance": edge, "min_hole_clearance": 0.0,
                          "min_hole_to_hole": mm(rules.get("OTHER").get("hole"), 11.8), "min_microvia_diameter": 0.2, "min_microvia_drill": 0.1,
                          "min_resolved_spokes": 1, "min_silk_clearance": 0.0, "min_text_height": 0.0, "min_text_thickness": 0.0,
                          "min_through_hole_diameter": least_hole, "min_track_width": narrow, "min_via_annular_width": 0.0,
                          "min_via_diameter": limit(via.get("min"), 9.8, [r[8] for r in vias]), "solder_mask_to_copper_clearance": 0.0, "use_height_for_length_calcs": True},
                "track_widths": [], "via_dimensions": [], "zones_allow_external_fillets": False}, "layer_presets": [], "viewports": []},
            "boards": [], "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
            "meta": {"filename": f"{self.title}.kicad_pro", "version": 3},
            "net_settings": {"classes": classes, "meta": {"version": 4}, "net_colors": None, "netclass_assignments": None, "netclass_patterns": members},
            "schematic": {"legacy_lib_dir": "", "legacy_lib_list": []}, "sheets": [], "text_variables": {}}
        return settings, "(version 1)\n\n" + "\n\n".join(custom) + "\n"


def _room(p: Point, ring: list[Point]) -> float:
    """How far p lies inside a polygon, negative outside."""
    far = min(point_segment_distance(p, a, b) for a, b in zip(ring, ring[1:] + ring[:1]))
    return far if point_in_polygon(p, ring) else -far


def _inside(ring: list[Point]) -> list[Point]:
    """Points to look for the roomiest among: a lattice over the polygon."""
    x0, y0, x1, y1 = box_of(ring)
    lattice = [(x0 + (x1 - x0) * (i + 0.5) / 16, y0 + (y1 - y0) * (j + 0.5) / 16) for i in range(16) for j in range(16)]
    return [p for p in lattice if point_in_polygon(p, ring)]


def _roomiest(ring: list[Point], usual: Point) -> Point:
    return max(_inside(ring), key=lambda p: _room(p, ring), default=usual)


def _within(p: Point, pad: list[Any]) -> bool:
    """Whether a pad of the same footprint covers the point."""
    if pad[10][0] == "POLY":
        return point_in_polygon(p, flat(pad[10][1]))
    x, y = transform((p[0] - pad[6], p[1] - pad[7]), angle=math.radians(-number(pad[8])))
    return abs(x) <= pad[10][1] / 2 and abs(y) <= pad[10][2] / 2


