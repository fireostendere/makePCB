"""Convert a DipTrace board and its schematic (XML exports, in mm) into one EasyEDA Pro project.

  makepcb-diptrace-easyeda board.dipxml schematic.dchxml --out project.epro2
  makepcb-diptrace-easyeda board.dipxml schematic.dchxml --out project.eprj2 --editor "C:\\...\\easyeda-pro.exe"

The project is read back and compared with the sources before it is kept: pins, pads, tracks, vias, copper shapes,
pours, keep-outs and the outline. What the converter cannot carry over without changing the circuit or the copper
stops it with an error; what it leaves out of the drawing is listed in the report.
An .epro2 is written without EasyEDA; its pours are empty until they are rebuilt. For an .eprj2 the installed editor
imports the project in a hidden window, sets the net classes, pours the copper, runs its DRC and gives its own netlist.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import replace
from importlib.resources import files
from itertools import pairwise
from pathlib import Path
from typing import Any

from . import easyeda_editor, easyeda_pro
from .board_gates import Layout, unrouted
from .board_reader import DEFAULT_LINE_MM, Board, Pour, _f, _paste, _pad_shape, _points, read_board
from .easyeda_pro import MULTI, OUTLINE
from .geom import Point, Shape, box_of, point_segment_distance, polygon_area, transform
from .schematic_reader import Part, Schematic, hierarchy_nets, read_schematic
from .xml_load import load_export

MIL = 0.0254  # mm
GRID = 0.254  # mm: a sheet counts in 0.01 inch
VERSION = "4.1.128"  # of the editor whose blank project easyeda_blank.jsonl is
TEXT = 0.4935 * 0.8 / GRID  # DipTrace points -> height of a sheet's letters
TOLERANCE = 2e-3  # mm: rounding on the way there and back
NEVER = -1000  # mil: an opening shrunk by this much is none
PART, FLAG, PORT, FRAME, DRAWING = 2, 18, 19, 20, 21  # kinds of symbol
LAYERS = {"Top Silk": 3, "Bottom Silk": 4, "Top Mask": 5, "Bottom Mask": 6, "Top Paste": 7, "Bottom Paste": 8,
          "Top Assy": 9, "Bottom Assy": 10, "Top Courtyard": 13, "Bottom Courtyard": 13, "Top Outline": 48,
          "Bottom Outline": 48}
PIN_TYPES = {"Power": "Power", "Input": "IN", "Output": "OUT", "Bidirectional": "BI"}
JOINTS = {"Direct": "DIRECT", "4 spoke": "DIVERGENCE"}
STYLE = dict(color=None, fillColor=None, fontFamily=None, fontSize=None, strikeout=None, underline=None, italic=None,
             fontWeight=None)
LINE = dict(strokeColor=None, strokeStyle=None, fillColor=None, fillStyle=None)


class Unsupported(ValueError):
    """The source holds something that would be carried over wrong."""


def _r(value: float) -> float:
    return round(value, 4) + 0.0


def _m(mm: float) -> float:
    return _r(mm / MIL)


def _u(mm: float) -> float:
    return _s(mm / GRID)


def _s(value: float) -> float:
    """A sheet's coordinate: three places, so that a pin's end and its wire's are the same number."""
    return round(value, 3) + 0.0


def _degrees(element: ET.Element) -> float:
    return _r(math.degrees(_f(element, "Angle")) % 360)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class _Doc:
    """One document of the project's stream: records with ids of their own."""

    def __init__(self, out: _Writer, kind: str, uuid: str, **meta: Any) -> None:
        self.out, self.ticket, self.last = out, 1, 0
        user = {"uuid": out.uid("user"), "nickname": "local", "username": "local", "avatar": ""}
        out.lines.append(_json({"type": "DOCHEAD", "ticket": 1}) + "||" + _json(
            {"docType": kind, "client": out.uid("client"), "uuid": uuid, "updateTime": out.now,
             "version": str(out.now), "editVersion": VERSION, "user": user}) + "|")
        if meta:
            self.add("META", "META", **meta)

    def add(self, type_: str, id_: str | None = None, **fields: Any) -> str:
        self.ticket += 1
        if id_ is None:
            self.last += 1
            id_ = f"e{self.last}"
        if fields.get("zIndex", 1) == 0:
            fields["zIndex"] = self.last
        self.out.lines.append(_json({"type": type_, "ticket": self.ticket, "id": id_}) + "||" + _json(fields) + "|")
        return id_

    def text(self, parent: str, key: str, value: str, at: Point = (0.0, 0.0), *, show: bool = False, turn: float = 0,
             align: str | None = "LEFT_BOTTOM", part: str = "", size: float | None = None) -> None:
        """An attribute of a sheet or a symbol."""
        own = {"partId": part} if part else {}
        self.add("ATTR", **own, groupId="", locked=False, zIndex=0, parentId=parent, key=key, value=value,
                 keyVisible=False, valueVisible=show, x=at[0], y=at[1], rotation=turn, **{**STYLE, "fontSize": size},
                 align=align, version="2.0")


def _runs(points: list[ET.Element], what: str) -> list[tuple[Point, Point, float]]:
    """(start, end, sweep in degrees) between points; an Arc="Y" point is the middle of an arc through its
    neighbours. A sweep of 0 is a straight line."""
    found, i = [], 1
    while i < len(points):
        a, b = ((_f(p, "X"), _f(p, "Y")) for p in points[i - 1:i + 1])
        if points[i].get("Arc") != "Y":
            if a != b:
                found.append((a, b, 0.0))
            i += 1
            continue
        if i + 1 == len(points):
            raise Unsupported(f"{what} ends in the middle of an arc")
        c = (_f(points[i + 1], "X"), _f(points[i + 1], "Y"))
        found.append((a, c, _sweep(a, b, c)))
        i += 2
    return found


def _sweep(a: Point, b: Point, c: Point) -> float:
    """Degrees the arc from a through b to c turns by, counter-clockwise positive; 0 when they lie on a line."""
    twice = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    if abs(twice) < 1e-9:
        return 0.0
    # the angle at b sees the chord from the far side: the arc is twice what is left of a half turn
    at_b = math.acos(max(-1.0, min(1.0, ((a[0] - b[0]) * (c[0] - b[0]) + (a[1] - b[1]) * (c[1] - b[1]))
                                   / (math.dist(a, b) * math.dist(c, b)))))
    return math.copysign(math.degrees(2 * (math.pi - at_b)), twice)


def _route(runs: list[tuple[Point, Point, float]]) -> list[Any]:
    """An EasyEDA path of touching runs."""
    path: list[Any] = [_m(runs[0][0][0]), _m(runs[0][0][1])]
    for _, end, sweep in runs:
        path += ["ARC", _r(sweep), _m(end[0]), _m(end[1])] if sweep else ["L", _m(end[0]), _m(end[1])]
    return path


def _ring(points: Iterable[Point]) -> list[Any]:
    ring = list(points)
    return [_m(ring[0][0]), _m(ring[0][1]), "L", *(_m(v) for p in ring[1:] + ring[:1] for v in p)]


def _slot(style: ET.Element) -> tuple[float, float]:
    """Width and height of a pad's hole in mm. DipTrace 5.3 writes HoleH of some files in inches though all else is
    in mm: a USB socket's 0.55 mm slot stands as 0.021654. No slot is a tenth of a millimetre wide."""
    wide = _f(style, "Hole")
    high = _f(style, "HoleH") if style.get("HoleType") == "Obround" else 0.0
    return wide, (high * 25.4 if high < 0.1 else high) or wide


def _closed(element: ET.Element, what: str) -> list[Any]:
    points = element.findall("Points/Point")
    if len(points) < 3:
        raise Unsupported(f"{what} has fewer than three points")
    return _route(_runs(points + points[:1], what))


class _Writer:
    def __init__(self, board: Path, schematic: Path, title: str) -> None:
        self.title, self.now = title, int(time.time() * 1000)
        self.lines: list[str] = []
        self.lost: Counter[str] = Counter()  # what the drawing lacks or shows otherwise
        self.board_root, self.sheet_root = load_export(board).root, load_export(schematic).root
        self.b: Board = read_board(board)
        self.s: Schematic = read_schematic(schematic)
        found, drawing = self.board_root.find("Board"), self.sheet_root.find("Schematic")
        if found is None or drawing is None:
            raise ValueError("give the board's XML export first and the schematic's second")
        self.board, self.drawing = found, drawing
        self.settings = found.find("Settings") if found.find("Settings") is not None else ET.Element("Settings")
        # mil: the board's own, or what the editor's blank project has
        self.swell = _m(float(self.settings.findtext("SolderMaskSwell") or 2 * MIL))
        self.shrink = _m(float(self.settings.findtext("PasteMaskShrink") or 0))
        with files("makepcb").joinpath("easyeda_blank.jsonl").open(encoding="utf-8") as stream:
            self.blank = [json.loads(line) for line in stream]
        self.nets = {n.get("Id") or "": n.findtext("Name") or "" for n in found.findall("Nets/Net")}
        self.parts = [c for c in found.findall("Components/Component") if c.get("Type") != "Via"]
        self.refdes = [c.findtext("RefDes") or f"component {c.get('Id')}" for c in self.parts]
        self.owner = {id(c): r for c, r in zip(self.parts, self.refdes)}
        self.copper = {k: 1 if i == 0 else 2 if i == len(self.b.layers) - 1 else 14 + i
                       for i, k in enumerate(self.b.layers)}
        libraries = self.board_root.findall("Library") + self.board_root.findall("Library/Library")
        self.pad_styles = {s.get("Name") or "": s for lib in libraries for s in lib.findall("PadStyles/PadStyle")}
        self.patterns = {p.get("PatternStyle") or "": p for lib in libraries for p in lib.findall("Patterns/Pattern")}
        self.symbol_source = {c.get("ComponentStyle") or "": c.findall("Part")
                              for c in self.sheet_root.findall("Library//Component")}
        self.elements = {p.get("Id") or "": p for p in drawing.findall("Components/Part")}
        self.footprints: dict[tuple[str, tuple[str, ...]], tuple[str, str]] = {}
        self.pad_ids: dict[tuple[str, tuple[str, ...]], dict[str, tuple[str, str]]] = {}
        self.symbols: dict[Any, tuple[str, list[str]]] = {}
        self.devices: dict[str, str] = {}
        self.unique: dict[str, str] = {}
        self.sections: dict[str, dict[int, str]] = defaultdict(dict)  # reference -> section -> its place on the sheets
        self.device_of: dict[str, str] = {}
        self.plain_numbers()
        self.check()
        self.net_name = self.net_names()
        self.slots()
        self.pours = self.pouring()

    def plain_numbers(self) -> None:
        """DipTrace marks pads that share a number, J1.20@ for each of a shield's: the sheets' pin is 20."""
        self.pad_name: dict[tuple[str, str], str] = {}
        for style, pattern in self.patterns.items():
            names = [p.findtext("Number") or p.get("Id") or "" for p in pattern.findall("Pads/Pad")]
            for name in names:
                plain = name.rstrip("@")
                self.pad_name[style, name] = plain if plain and plain not in names else name
        style_of = {r: c.get("PatternStyle") or "" for c, r in zip(self.parts, self.refdes)}
        self.b = replace(self.b, pads=[replace(p, number=self.pad_name[style_of[p.owner], p.number])
                                       if (style_of.get(p.owner), p.number) in self.pad_name else p for p in self.b.pads])

    def slots(self) -> None:
        """The board reader takes a slot's Hole for its drill; the narrow side is what is drilled."""
        narrow = {}
        for part, refdes in zip(self.parts, self.refdes):
            pads = {p.get("Id"): p for p in self.patterns[part.get("PatternStyle") or ""].findall("Pads/Pad")}
            for pad in pads.values():
                style = self.pad_styles.get(pad.get("Style") or "")
                if style is not None and style.get("Type") == "Through" and min(_slot(style)) < _f(style, "Hole"):
                    name = pad.findtext("Number") or pad.get("Id") or ""
                    narrow[refdes, self.pad_name[part.get("PatternStyle") or "", name]] = min(_slot(style))
                    if _f(style, "HoleH") < 0.1:
                        self.lost[f"slot of {refdes}.{pad.findtext('Number')}: its height {style.get('HoleH')} is read as inches"] += 1
        spots = {(p.owner, _spot(p.at)): narrow[p.owner, p.number] for p in self.b.pads if (p.owner, p.number) in narrow}
        pads = [replace(p, hole=narrow.get((p.owner, p.number), p.hole)) for p in self.b.pads]
        holes = [(at, spots.get((owner, _spot(at)), size), owner) for at, size, owner in self.b.holes]
        self.b = replace(self.b, pads=pads, holes=holes)

    def uid(self, *names: object) -> str:
        return hashlib.md5("|".join(map(str, (self.title, *names))).encode()).hexdigest()

    # ---- what must stop the conversion

    def check(self) -> None:
        if len(self.b.layers) < 2 or len(self.b.layers) > 34:
            raise Unsupported(f"the board has {len(self.b.layers)} copper layers; 2 to 34 are converted")
        if len(self.board.findall("BoardOutline")) != 1 or len(self.b.outline) < 3:
            raise Unsupported("the board needs one closed outline")
        for tag in ("BoardHoles", "BoardCutouts"):
            if len(self.board.find(tag) if self.board.find(tag) is not None else ()):
                raise Unsupported(f"<{tag}> is not converted")
        twice = [r for r, n in Counter(self.refdes).items() if n > 1]
        if twice:
            raise Unsupported(f"the board has several parts named {', '.join(twice[:5])}")
        first, last = str(self.b.layers[0]), str(self.b.layers[-1])
        for style in self.board.findall("ViaStyles/ViaStyle"):
            if style.get("Lay1") is not None and {style.get("Lay1"), style.get("Lay2")} != {first, last}:
                raise Unsupported(f"via style {style.findtext('Name')!r} is blind or buried")
        if any(p.get("Jumper") == "Y" for p in self.board.findall("Nets/Net/Traces/Trace/Points/Point")):
            raise Unsupported("a trace has a jumper")
        for part in self.s.parts.values():
            element = self.elements[part.id]
            if min(_degrees(element) % 90, 90 - _degrees(element) % 90) > 0.01:
                raise Unsupported(f"{part.refdes} is turned by {_degrees(element)} degrees on its sheet")
            if part.style not in self.symbol_source or int(part.section) >= len(self.symbol_source[part.style]):
                raise Unsupported(f"{part.refdes} has no symbol in the file")
            if (part.port or part.hierarchy == "connector") and len({p.net for p in part.pins}) != 1:
                raise Unsupported(f"net port {part.refdes} stands for {len(part.pins)} nets")
        _, loose = hierarchy_nets(self.s)
        if loose:
            raise Unsupported(f"hierarchy block pins reach no connector: {', '.join(loose[:5])}")
        blocks = Counter(p.subsheet for p in self.s.parts.values() if p.hierarchy == "block")
        if blocks and max(blocks.values()) > 1:
            raise Unsupported("a hierarchy sheet is used by several blocks")
        names = {n for n in self.nets.values() if n} | {n.name for n in self.s.nets}
        same = [k for k, n in Counter(n.upper() for n in names).items() if n > 1]
        if same:
            raise Unsupported(f"nets differ only by capitals, which EasyEDA does not keep apart: {', '.join(same[:5])}")
        seen: Counter[tuple[str, str]] = Counter((p.refdes, p.section) for p in self.normal())
        if seen and max(seen.values()) > 1:
            raise Unsupported(f"{seen.most_common(1)[0][0][0]} is on the sheets twice")

    def normal(self) -> list[Part]:
        return [p for p in self.s.parts.values() if not p.port and not p.hierarchy]

    def number(self, part: Part, index: int) -> str:
        pin = part.pins[index]
        named = (self.s.patterns.get(part.pattern, ("", {}))[1].get(pin.pad) or "").rstrip("@")
        have = self.numbers.get(part.refdes, set())
        return named if named and (named in have or pin.number not in have) else pin.number

    def net_names(self) -> dict[str, str]:
        """Sheet net -> its name in the project. A flat EasyEDA schematic joins sheets by name, so a net that runs
        through hierarchy blocks takes one name: the board's, when all its pins lie on one net there."""
        self.numbers: dict[str, set[str]] = defaultdict(set)
        on_board = {}
        for pad in self.b.pads:
            if pad.part:
                self.numbers[pad.owner].add(pad.number)
                on_board[pad.owner, pad.number] = pad.net
        root, _ = hierarchy_nets(self.s)
        there: dict[str, set[str | None]] = defaultdict(set)
        for part in self.normal():
            for pin in part.pins:
                key = part.refdes, self.number(part, pin.index)
                if pin.net and key in on_board:
                    there[root(pin.net)].add(on_board[key])
        chosen = {}
        for net in self.s.nets:
            names = there.get(root(net.name), set())
            chosen[net.name] = next(iter(names)) if len(names) == 1 and None not in names else root(net.name)
        roots: dict[str, set[str]] = defaultdict(set)
        for net_name, name in chosen.items():
            roots[name].add(root(net_name))
        # a name two separate nets would share joins them: those keep the sheets' own
        return {n: name if len(roots[name]) == 1 else root(n) for n, name in chosen.items()}

    # ---- footprints

    def shape(self, doc: _Doc, element: ET.Element, what: str) -> None:
        """A drawn line, figure or text of a board or a pattern."""
        kind, side = element.get("Type") or "?", element.get("Layer") or ""
        points = _points(element)
        if side.endswith("Keepout") or not points:
            return  # keep-outs are laid on the board
        if side not in LAYERS:
            raise Unsupported(f"{what}: a {kind} on layer {side!r}")
        layer, width = LAYERS[side], _m(_f(element, "LineWidth", DEFAULT_LINE_MM))
        if side.endswith("Mask") or side.endswith("Paste"):
            kind = {"Rectangle": "FillRect", "Obround": "FillObround"}.get(kind, kind)
        base = dict(partitionId="", groupId=0, netName="", layerId=layer, locked=False, zIndex=0)
        (x0, y0, x1, y1) = box_of(points)
        if kind == "Text":
            rows = [t.text or "" for t in element.findall("TextLines/TextLine")]
            if any(rows):
                points_high = _f(element, "FontSizeFloat") or _f(element, "FontSize")
                self.string(doc, layer, "\n".join(rows), points[0], points_high * 0.4935 * 0.8, _degrees(element),
                            (element.get("HorzAlign") or "Left"), (element.get("VertAlign") or "Center"))
            return
        path: list[Any]
        if kind in ("Rectangle", "FillRect"):
            path = _ring([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        elif kind in ("Obround", "FillObround"):
            w, h = x1 - x0, y1 - y0
            path = ["CIRCLE", _m((x0 + x1) / 2), _m((y0 + y1) / 2), _m(w / 2)] if abs(w - h) < 1e-6 else \
                _capsule(x0, y0, x1, y1)
        elif kind == "Arc" and len(points) == 3:
            path = _route([(points[0], points[2], _sweep(*points))])
        elif kind == "Polygon":
            path = _ring(points)
        elif kind in ("Line", "Polyline") and len(points) > 1:
            path = [_m(points[0][0]), _m(points[0][1]), "L", *(_m(v) for p in points[1:] for v in p)]
        else:
            raise Unsupported(f"{what}: a drawn {kind} of {len(points)} points")
        if kind in ("FillRect", "FillObround", "Polygon"):
            self.fill(doc, layer, path)
        else:  # a LINE is a track: on silk the editor shows it and leaves it out of the Gerber
            doc.add("POLY", **base, width=width, path=path, polyType="NORMAL")

    @staticmethod
    def fill(doc: _Doc, layer: int, path: list[Any], net: str = "") -> None:
        doc.add("FILL", partitionId="", groupId=0, netName=net, layerId=layer, width=0, fillStyle="SOLID", path=[path],
                locked=False, zIndex=0, isBridgingCopper=False, networkList=[], refs=[])

    def string(self, doc: _Doc, layer: int, text: str, at: Point, height: float, turn: float, across: str,
               up: str) -> None:
        origin = f"{across.upper()}_{ {'Top': 'TOP', 'Bottom': 'BOTTOM'}.get(up, 'MIDDLE') }".replace(" ", "")
        doc.add("STRING", partitionId="", groupId=0, layerId=layer, x=_m(at[0]), y=_m(at[1]), text=text,
                fontFamily="default", fontSize=_letters(height), strokeWidth=_stroke_of(height), bold=False, italic=False,
                origin=origin, angle=turn, reverse=False, expansion=0, mirror=layer in (4, 10), locked=False, zIndex=0)

    def straight(self, part: ET.Element) -> tuple[str, ...]:
        """Ids of the pads this very part joins to a pour without spokes."""
        found = set()
        for pad in part.findall("Pads/Pad"):
            for spoke in pad.findall("CustomSpokes/CustomSpoke"):
                if (spoke.get("Type"), spoke.get("Spoke")) != ("1", "0"):
                    raise Unsupported(f"{self.owner[id(part)]}: pad {pad.get('Id')} joins the pour in a way of its own")
                found.add(pad.get("Id") or "")
        return tuple(sorted(found))

    def write_footprints(self) -> None:
        used = Counter((c.get("PatternStyle") or "", self.straight(c)) for c in self.parts)
        plain: dict[str, Any] = {}
        for key, _ in used.most_common():
            plain.setdefault(key[0], key)
        for key in used:
            pattern = self.patterns.get(key[0])
            if pattern is None:
                raise Unsupported(f"footprint {key[0]!r} is not in the board's file")
            name = (pattern.findtext("Name") or key[0]) + ("" if plain[key[0]] == key else "_STRAIGHT")
            self.footprints[key], self.pad_ids[key] = (self.uid("footprint", *key), name), {}
            doc = _Doc(self, "FOOTPRINT", self.footprints[key][0], title=name, tags=[], source="",
                       description=pattern.findtext("Name_Description") or "")
            for kind, ident, fields in self.blank:
                if kind in ("CANVAS", "LAYER", "ACTIVE_LAYER", "PRIMITIVE"):
                    doc.add(kind, ident, **fields)
            for pad in pattern.findall("Pads/Pad"):
                self.pad_ids[key][pad.get("Id") or ""] = self.pad(doc, pad, key[0], (pad.get("Id") or "") in key[1])
            for element in pattern.findall("Shapes/Shape"):
                self.shape(doc, element, f"footprint {name}")
            for hole in pattern.findall("Holes/Hole"):
                self.hole(doc, (_f(hole, "X"), _f(hole, "Y")), _f(hole, "HoleDiam") or _f(hole, "Diam"))
            doc.add("ATTR", groupId=0, parentId="", layerId=3, x=None, y=None, key="Footprint", value=name,
                    keyVisible=False, valueVisible=False, fontFamily="default", fontSize=45, strokeWidth=6, bold=False,
                    italic=False, origin="LEFT_BOTTOM", angle=0, reverse=False, expansion=0, mirror=False, locked=False,
                    zIndex=0)

    def hole(self, doc: _Doc, at: Point, diameter: float) -> None:
        self.fill(doc, MULTI, ["CIRCLE", _m(at[0]), _m(at[1]), _m(diameter / 2)])

    def pad(self, doc: _Doc, pad: ET.Element, pattern: str, straight: bool) -> tuple[str, str]:
        number = self.pad_name[pattern, pad.findtext("Number") or pad.get("Id") or ""]
        what = f"footprint {self.patterns[pattern].findtext('Name')}, pad {number}"
        style = self.pad_styles.get(pad.get("Style") or "")
        stack = style.find("MainStack") if style is not None else None
        if style is None or stack is None:
            raise Unsupported(f"{what} has no pad style")
        if _f(stack, "XOff") or _f(stack, "YOff"):
            raise Unsupported(f"{what}: its land is off its hole")
        if len(style.findall("LayerStacks/*")):
            raise Unsupported(f"{what}: its land differs from layer to layer")
        kind, w, h = stack.get("Shape") or "?", _m(_f(stack, "Width")), _m(_f(stack, "Height"))
        outline = _pad_shape(style, Counter())
        land: dict[str, Any]
        if kind == "Rectangle":
            land = {"padType": "RECT", "width": w, "height": h, "radius": _r(min(_f(stack, "Corner"), 50) * 2)}  # percent
        elif kind in ("Ellipse", "Obround"):
            land = {"padType": "OVAL" if kind == "Obround" and w != h else "ELLIPSE", "width": w, "height": h}
        elif kind == "Polygon" and isinstance(outline, list):
            spot = (_f(pad, "X"), _f(pad, "Y"))  # the path of a land is in the footprint's frame, turn and all
            land = {"padType": "POLYGON", "path": _ring(transform(p, at=spot, angle=_f(pad, "Angle")) for p in outline)}
        else:
            raise Unsupported(f"{what} is a {kind}")
        through, under = style.get("Type") == "Through", pad.get("Side") == "Bottom"
        hole, across = None, 0
        if through:
            long, high = map(_m, _slot(style))
            if not long:
                raise Unsupported(f"{what} has no hole")
            hole = {"holeType": "ROUND" if long == high else "SLOT", "width": max(long, high), "height": min(long, high)}
            across = 90 if high > long else 0
        mask = style.find("MaskPaste")
        states = mask.attrib if mask is not None else {}
        swell = _m(float(states["CustomSwell"])) if states.get("CustomSwell") else None
        shrink = _m(-float(states["CustomShrink"])) if states.get("CustomShrink") else None

        def opening(side: str) -> tuple[float | None, float | None]:
            return (NEVER if states.get(side + "Mask") == "Tented" else swell,
                    NEVER if through or states.get(side + "Paste") in ("No Solder", "Segments") else shrink)

        top, low = opening("Top"), opening("Bot")
        if any(v is not None for v in top + low):  # beside one expansion of its own the editor takes the rest for 0
            swell = self.swell if swell is None else swell
            shrink = -self.shrink if shrink is None else shrink
            top, low = opening("Top"), opening("Bot")
        # a pad on the lower side of its own footprint: DipTrace names a pad style's sides from the pad's own
        (top_mask, top_paste), (low_mask, low_paste) = top, low
        at, turn = (_f(pad, "X"), _f(pad, "Y")), _f(pad, "Angle")
        ident = doc.add(
            "PAD", groupId=0, netName="", layerId=MULTI if through else 2 if under else 1, num=number, centerX=_m(at[0]),
            centerY=_m(at[1]), padAngle=_r(math.degrees(turn)), hole=hole, defaultPad=land, specialPad=[], padOffsetX=0,
            padOffsetY=0, relativeAngle=across, plated=True, padType="NORMAL", topSolderExpansion=top_mask,
            bottomSolderExpansion=low_mask, topPasteExpansion=top_paste, bottomPasteExpansion=low_paste, locked=False,
            zIndex=0, connectMode="DIRECT" if straight else None, spokeSpace=None, spokeWidth=None, spokeAngle=None,
            unusedInnerLayers=[], padLen=0)
        side = "Bot" if under else "Top"
        if not through and states.get(side + "Paste") == "Segments":
            pieces = _paste(style, outline, side, 0.0)
            if not pieces:
                raise Unsupported(f"{what}: its paste is cut in segments the file does not hold")
            for piece in pieces:
                assert isinstance(piece, list)
                self.fill(doc, 8 if under else 7, _ring(transform(p, at=at, angle=turn) for p in piece))
        return number, ident

    # ---- symbols and devices

    def write_symbol(self, part: Part) -> tuple[str, str]:
        """(symbol's id, id of the section `part` is)."""
        sections = self.symbol_source[part.style]
        port = part.port or part.hierarchy == "connector"
        net = self.net_name.get(part.pins[0].net or "", part.name) if port else ""
        shown = self.elements[part.id].get("ShowNumbers") != "Hide"
        mine = [part] if port or part.hierarchy else [p for p in self.normal() if p.refdes == part.refdes]
        numbers = {p.section: tuple(self.number(p, i) for i in range(len(p.pins))) for p in mine}
        unused = {p.section: tuple(q.index for q in p.pins if q.not_connected) for p in mine}
        key = part.style, tuple(sorted(numbers.items())), tuple(sorted(unused.items())), shown, net
        if key not in self.symbols:
            kind = PART
            if part.hierarchy == "block":
                kind = DRAWING
            elif port:
                kind = FLAG if part.pins[0].net in self.s.supply_names | self.s.ground_names else PORT
            name = net or sections[0].findtext("Name") or part.name or part.style
            ident, sections_of = self.uid("symbol", *key), [f"{name}.{i + 1}" for i in range(len(sections))]
            self.symbols[key] = ident, sections_of
            doc = _Doc(self, "SYMBOL", ident, title=name, description="", tags=[], docType=kind, source="")
            doc.add("CANVAS", "CANVAS", originX=0, originY=0)
            for i, source in enumerate(sections):
                self.section(doc, source, sections_of[i], kind, numbers.get(str(i)), unused.get(str(i), ()), shown)
                doc.text("", "Symbol", name, part=sections_of[i])
                if port:
                    doc.text("", "Global Net Name", net, align="CENTER_MIDDLE", part=sections_of[i])
                elif kind == PART:
                    doc.text("", "Designator", (source.get("RefDes") or "U") + "?", part=sections_of[i])
        ident, sections_of = self.symbols[key]
        return ident, sections_of[int(part.section)]

    def section(self, doc: _Doc, source: ET.Element, name: str, kind: int, numbers: tuple[str, ...] | None,
                unused: tuple[int, ...], shown: bool) -> None:
        pins = source.findall("Pins/Pin")
        spots = [p for s in source.findall("Shapes/Shape") for p in _points(s)] + [(_f(p, "X"), _f(p, "Y")) for p in pins]
        x0, y0, x1, y1 = box_of(spots or [(0.0, 0.0)])
        doc.add("PART", name, BBOX=[_u(x0), _u(-y0), _u(x1), _u(-y1)], title=name)
        for element in source.findall("Shapes/Shape"):
            self.drawn(doc, element, lambda p: (_u(p[0]), _u(-p[1])), name)
        base = dict(partId=name, groupId="", locked=False, zIndex=0)
        for i, pin in enumerate(pins):
            turn, length = math.radians(_f(pin, "Orientation")), _f(pin, "Length")
            away, foot = (-math.cos(turn), math.sin(turn)), (_f(pin, "X"), _f(pin, "Y"))
            tip = (foot[0] + away[0] * length, foot[1] + away[1] * length)
            inward = round(-_f(pin, "Orientation")) % 360
            upright = 90 if inward in (90, 270) else 0
            font = pin.find("NameFont")
            size = _r(_f(font, "FontSizeFloat", 6.0) * TEXT) if font is not None else 6
            # names stand inside the body, numbers over the middle of the pin's line
            into = (_u(foot[0] - away[0] * 0.8), _u(-(foot[1] - away[1] * 0.8)))
            align = "RIGHT_MIDDLE" if inward in (180, 270) else "LEFT_MIDDLE"
            label = pin.findtext("Name") or ""
            if kind == DRAWING:  # a block is drawn, its nets go by name
                doc.add("POLY", **base, points=[{"x": _u(p[0]), "y": _u(-p[1])} for p in (foot, tip)], closed=False,
                        **LINE, strokeWidth=1, startShape=None, endShape=None)
                doc.add("TEXT", **base, x=into[0], y=into[1], rotation=upright, value=label, **{**STYLE, "fontSize": size},
                        align=align, version="2.0")
                continue
            ident = doc.add("PIN", **base, display=True, x=_u(tip[0]), y=_u(-tip[1]), length=_u(length), rotation=inward,
                            color=None, pinShape="NONE")
            number = "1" if kind != PART else numbers[i] if numbers else pin.findtext("PadNumber") or ""
            doc.text(ident, "Pin Name", label, into, show=pin.get("ShowName") == "Y", turn=upright, align=align, part=name,
                     size=size)
            middle = ((foot[0] + tip[0]) / 2 - (0.2 if upright else 0), (foot[1] + tip[1]) / 2 + (0 if upright else 0.2))
            doc.text(ident, "Pin Number", number, (_u(middle[0]), _u(-middle[1])), show=kind == PART and shown,
                     turn=upright, align="CENTER_BOTTOM", part=name, size=6)
            at = _u(tip[0]), _u(-tip[1])
            doc.text(ident, "Pin Type", PIN_TYPES.get(pin.get("ElectricType") or "", "Undefined") if kind == PART else "IN",
                     at, part=name)
            if i in unused:
                doc.text(ident, "NO_CONNECT", "yes", at, part=name)

    def drawn(self, doc: _Doc, element: ET.Element, place: Any, part: str = "") -> None:
        """A figure or a text of a symbol or a sheet."""
        kind, points = element.get("Type") or "?", [place(p) for p in _points(element)]
        if not points:
            return
        base = dict({"partId": part} if part else {}, groupId="", locked=False, zIndex=0)
        look = dict(LINE, strokeWidth=1)
        if kind.startswith("Fill") or kind == "Arrow":
            look.update(fillColor="#000000", fillStyle="SOLID")
        x0, y0, x1, y1 = box_of(points)
        if kind == "Text":
            rows = [t.text or "" for t in element.findall("TextLines/TextLine")]
            if any(rows) and (element.get("TextShow") or "Any Text") == "Any Text":
                up = {"Top": "TOP", "Bottom": "BOTTOM"}.get(element.get("VertAlign") or "", "MIDDLE")
                size = _f(element, "FontSizeFloat") or _f(element, "FontSize") or 8.0
                doc.add("TEXT", **base, x=points[0][0], y=points[0][1], rotation=_degrees(element), value="\n".join(rows),
                        **{**STYLE, "fontSize": _r(size * TEXT)}, version="2.0",
                        align=(element.get("HorzAlign") or "Left").upper() + "_" + up)
        elif kind == "Arc" and len(points) == 3:
            (a, b), (c, d), (e, f) = points
            doc.add("ARC", **base, startX=a, startY=b, referX=c, referY=d, endX=e, endY=f, **look)
        elif kind in ("Rectangle", "FillRect"):
            doc.add("RECT", **base, dotX1=x0, dotY1=y0, dotX2=x1, dotY2=y1, radiusX=0, radiusY=0, rotation=0, **look)
        elif kind in ("Obround", "FillObround"):
            if abs((x1 - x0) - (y1 - y0)) > 0.02:
                r = _r(min(x1 - x0, y1 - y0) / 2)
                doc.add("RECT", **base, dotX1=x0, dotY1=y0, dotX2=x1, dotY2=y1, radiusX=r, radiusY=r, rotation=0, **look)
            else:
                doc.add("ELLIPSE", **base, centerX=_r((x0 + x1) / 2), centerY=_r((y0 + y1) / 2),
                        radiusX=_r((x1 - x0) / 2), radiusY=_r((y1 - y0) / 2), rotation=0, **look)
        elif kind in ("Line", "Polyline", "Polygon", "Arrow"):
            if kind == "Arrow" and len(points) == 2:
                (a, b), (c, d) = points
                long = math.dist(*points) or 1.0
                ux, uy = (c - a) / long, (d - b) / long
                head = min(long, 5.0)
                back = (c - ux * head, d - uy * head)
                points = [points[0], back, (_r(back[0] - uy * head / 3), _r(back[1] + ux * head / 3)), points[1],
                          (_r(back[0] + uy * head / 3), _r(back[1] - ux * head / 3)), back]
            ring = points + points[:1] if kind == "Polygon" else points
            doc.add("POLY", **base, points=[{"x": _r(x), "y": _r(y)} for x, y in ring], closed=kind == "Polygon", **look,
                    startShape=None, endShape=None)
        else:
            self.lost[f"a {kind} of the drawing, left out"] += 1

    def device(self, symbol: str, title: str, attributes: dict[str, str]) -> str:
        key = _json([symbol, title, attributes])
        if key not in self.devices:
            self.devices[key] = self.uid("device", key)
            _Doc(self, "DEVICE", self.devices[key], title=title or "-", tags=[], source="", images=[],
                 attributes={"Symbol": symbol, "Footprint": "", "Description": "", **attributes})
        return self.devices[key]

    @staticmethod
    def facts(element: ET.Element) -> dict[str, str]:
        own = {f.findtext("Name") or "": f.findtext("Text") or "" for f in element.findall("AddFields/AddField")}
        value = element.findtext("Value") or ""
        found = {"Name": value or element.findtext("Name") or "", "Value": value, "Add into BOM": "yes",
                 "Manufacturer": element.findtext("Manufacturer") or "", "Convert to PCB": "yes",
                 "Datasheet": element.findtext("Datasheet") or ""}
        if own.get("LCSC"):
            found.update({"Supplier": "LCSC", "Supplier Part": own["LCSC"]})
        return {**found, **{k: v for k, v in own.items() if k and k != "LCSC"}}

    # ---- sheets

    def write_sheets(self, schematic: str) -> None:
        placed = {r: self.footprints[c.get("PatternStyle") or "", self.straight(c)] for c, r in zip(self.parts, self.refdes)}
        ready: dict[str, tuple[str, str, str]] = {}  # symbols and devices are documents of their own, before the sheets
        for part in self.s.parts.values():
            symbol, section = self.write_symbol(part)
            if part.port or part.hierarchy:
                name = self.net_name.get(part.pins[0].net or "", part.name) if part.pins else part.name
                ready[part.id] = symbol, section, self.device(symbol, name, {"Name": name})
                continue
            if part.refdes in self.device_of:  # sections of one part share its device: with their own, they are parts apart
                ready[part.id] = symbol, section, self.device_of[part.refdes]
                continue
            facts = self.facts(self.elements[part.id])
            prefix = self.symbol_source[part.style][0].get("RefDes") or "U"
            footprint = {"Footprint": placed[part.refdes][0]} if part.refdes in placed else {"Convert to PCB": "no"}
            ready[part.id] = symbol, section, self.device(symbol, facts["Name"], {
                **facts, **footprint, "Designator": prefix + "?"})
            if part.refdes not in placed:
                self.lost[f"{part.refdes} is on the sheets and not on the board"] += 1
            self.device_of[part.refdes] = ready[part.id][2]
            self.unique[part.refdes] = f"gge{len(self.unique) + 1}"
        info = self.drawing.findall("SheetSettings/Sheets/Sheet")
        order = {ident: i for i, ident in enumerate(sorted(self.uid("page", i) for i in range(len(info))), 1)}
        frames: dict[tuple[float, float], tuple[str, str, str]] = {}
        views = [self.view(s, str(i)) for i, s in enumerate(info)]
        for w, h, _, _ in views:
            if (w, h) not in frames:
                frames[w, h] = self.frame(w, h)
        for i, (element, view) in enumerate(zip(info, views)):
            self.sheet(str(i), element.findtext("Name") or f"Sheet {i + 1}", schematic, view, frames[view[:2]], ready,
                       order[self.uid("page", i)])

    def view(self, element: ET.Element, sheet: str) -> tuple[float, float, int, int]:
        """The sheet's size in mm and where the source's origin lies on it. A drawing DipTrace prints at a scale or
        from an origin of its own goes to the middle, on a larger sheet when it does not fit."""
        w, h = _number(element.findtext("SheetWidth"), 420), _number(element.findtext("SheetHeight"), 297)
        spots = [v for p in self.s.parts.values() if p.sheet == sheet
                 for v in (p.at, *(q.tip for q in p.pins), *(c for t in p.texts for c in (t.box[:2], t.box[2:])))]
        spots += [v for wire in self.s.wires() if wire.sheet == sheet for v in wire.points]
        spots += [v for s in self.drawing.findall("Shapes/Shape") if (s.get("Sheet") or "0") == sheet for v in _points(s)]
        spots += [v for s in self.drawing.findall("Buses/Bus/Wires/Wire") if s.get("Sheet") == sheet for v in _points(s)]
        middle = (0.0, 0.0)
        if spots:
            x0, y0, x1, y1 = box_of(spots)
            if _number(element.findtext("Scale"), 1) != 1 or max(-x0, x1) > w / 2 or max(-y0, y1) > h / 2:
                middle = (x0 + x1) / 2, (y0 + y1) / 2
                w, h = max(w, math.ceil(x1 - x0 + 20)), max(h, math.ceil(y1 - y0 + 20))
        return w, h, round((w / 2 - middle[0]) / 1.27) * 5, round((h / 2 - middle[1]) / 1.27) * 5

    def frame(self, w: float, h: float) -> tuple[str, str, str]:
        name = f"Frame {w:g} x {h:g} mm"
        symbol, part = self.uid("frame", w, h), f"{name}.1"
        doc = _Doc(self, "SYMBOL", symbol, title=name, description="", tags=[], docType=FRAME, source="")
        doc.add("CANVAS", "CANVAS", originX=0, originY=0)
        doc.add("PART", part, BBOX=[0, 0, _u(w), _u(-h)], title=part)
        doc.add("RECT", partId=part, groupId="", locked=False, zIndex=0, dotX1=0, dotY1=0, dotX2=_u(w), dotY2=_u(-h),
                radiusX=0, radiusY=0, rotation=0, **LINE, strokeWidth=1)
        doc.text("", "Symbol", name, part=part)
        return symbol, part, self.device(symbol, name, {"Name": name})

    def sheet(self, sheet: str, title: str, schematic: str, view: tuple[float, float, int, int],
              frame: tuple[str, str, str], ready: dict[str, tuple[str, str, str]], rank: int) -> None:
        doc = _Doc(self, "SCH_PAGE", self.uid("page", sheet), title=title, schematic=schematic, zIndex=int(sheet) + 1,
                   source="")
        doc.add("CANVAS", "CANVAS", originX=0, originY=0)
        ox, oy = view[2:]

        def place(p: Point) -> Point:
            return _s(ox + p[0] / GRID), _s(-(oy + p[1] / GRID))

        def component(symbol: str, part: str, device: str, at: Point, turn: int = 0) -> str:
            ident = doc.add("COMPONENT", locked=False, zIndex=0, partId=part, groupId="", x=at[0], y=at[1], rotation=turn,
                            isMirror=False, attrs={})
            doc.text(ident, "Symbol", symbol)
            doc.text(ident, "Device", device)
            return ident

        component(*frame, (0, 0))
        tips: dict[tuple[float, float], Point] = {}  # a pin's end as the source has it -> as EasyEDA will place it
        nth = 1
        for part in (p for p in self.s.parts.values() if p.sheet == sheet):
            element, at = self.elements[part.id], place(part.at)
            turn = round(_degrees(element) / 90) * 90 % 360
            nth += 1
            self.sections[part.refdes][int(part.section)] = f"${rank}e{nth}"  # as the editor numbers them on loading
            ident = component(*ready[part.id], at, turn)
            source = self.symbol_source[part.style][int(part.section)].findall("Pins/Pin")
            for pin, drawn in zip(part.pins, source):
                o, long = math.radians(_f(drawn, "Orientation")), _f(drawn, "Length")
                own = (_u(_f(drawn, "X") - math.cos(o) * long), _u(_f(drawn, "Y") + math.sin(o) * long))
                there = transform(own, angle=math.radians(turn))
                tips[_spot(pin.tip)] = _s(at[0] + there[0]), _s(at[1] - there[1])
            port = part.port or part.hierarchy == "connector"
            if not port and not part.hierarchy:
                for key, value in (("Unique ID", self.unique[part.refdes]), ("Reuse Block", ""), ("Group ID", ""),
                                   ("Channel ID", "")):
                    doc.text(ident, key, value)
            self.captions(doc, ident, part, element, port, place)
        self.wires(doc, sheet, place, tips)
        for element in self.drawing.findall("Shapes/Shape"):
            if (element.get("Sheet") or "0") == sheet:
                self.drawn(doc, element, place)
        for bus in self.drawing.findall("Buses/Bus/Wires/Wire"):
            if bus.get("Sheet") == sheet and len(_points(bus)) > 1:
                self.lost["a bus, drawn as a thick line: its nets go by name"] += 1
                doc.add("POLY", groupId="", locked=False, zIndex=0, closed=False, startShape=None, endShape=None,
                        points=[dict(zip("xy", place(p))) for p in _points(bus)], **LINE, strokeWidth=4)

    def captions(self, doc: _Doc, ident: str, part: Part, element: ET.Element, port: bool, place: Any) -> None:
        net = self.net_name.get(part.pins[0].net or "", part.name) if port else ""
        keys = {"refdes": "Designator", "value": "Value", "name": "Global Net Name"}
        seen = set()
        for text in part.texts:
            key = keys.get(text.role)
            if not key or part.hierarchy == "block" and key == "Designator":
                continue
            x0, y0, x1, y1 = text.box
            upright = y1 - y0 > x1 - x0 and len(text.text) > 1
            mark = element.find({"refdes": "RefDes", "value": "Value", "name": "Name"}[text.role] + "Marking")
            across = (mark.get("Horz") or "Center").upper() if mark is not None and mark.get("Align") == "Position" \
                and not upright else "CENTER"
            x = {"LEFT": x0, "RIGHT": x1}.get(across, (x0 + x1) / 2)
            at, size = place((x, (y0 + y1) / 2)), _r(min(x1 - x0, y1 - y0) / GRID)
            if text.role == "name" and (not port or text.text != net):
                # shown on the sheet though the net has another name: as an attribute it would rename the net
                doc.add("TEXT", groupId="", locked=False, zIndex=0, x=at[0], y=at[1], rotation=90 if upright else 0,
                        value=text.text, **{**STYLE, "fontSize": size}, align=across + "_MIDDLE", version="2.0")
                continue
            doc.text(ident, key, text.text, at, show=True, turn=90 if upright else 0, align=across + "_MIDDLE", size=size)
            seen.add(key)
        needed = ("Global Net Name", net) if port else ("Designator", part.refdes)
        if part.hierarchy != "block" and needed[0] not in seen:
            doc.text(ident, *needed)

    def wires(self, doc: _Doc, sheet: str, place: Any, tips: dict[tuple[float, float], Point]) -> None:
        def end(p: Point) -> Point:
            return tips.get(_spot(p)) or place(p)

        drawn = [w for w in self.s.wires() if w.sheet == sheet]
        ways = [list(w.points) for w in drawn]
        # two nets that end at one spot of a bus are apart in DipTrace and joined in EasyEDA: draw the ends back
        for i, wire in enumerate(drawn):
            others = [run for w in drawn if self.net_name[w.net] != self.net_name[wire.net] for run in pairwise(w.points)]
            for at, before in ((0, 1), (-1, -2)):
                p, q = wire.points[at], wire.points[before]
                if p == q or not any(point_segment_distance(p, *run) < 1e-3 for run in others):
                    continue
                if _spot(p) in tips:
                    raise Unsupported(f"wires of {wire.net} and of another net meet at a pin")
                share = min(1.27 / math.dist(p, q), 0.4)
                ways[i][at] = p[0] + (q[0] - p[0]) * share, p[1] + (q[1] - p[1]) * share
                self.lost["a wire end drawn back from a spot it shares with another net"] += 1
        runs = [[(a, b) for a, b in pairwise(way) if a != b] for way in ways]
        # wires of a net that touch are one wire to EasyEDA: apart, it writes the net's name on each
        above = list(range(len(drawn)))

        def top(i: int) -> int:
            while above[i] != i:
                i = above[i]
            return i

        for i, wire in enumerate(drawn):
            for j in range(i):
                if self.net_name[drawn[j].net] == self.net_name[wire.net] and any(
                        point_segment_distance(p, *run) < 1e-3 for u, v in ((i, j), (j, i))
                        for p in (ways[u][0], ways[u][-1]) for run in runs[v]):
                    above[top(i)] = top(j)
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(drawn)):
            if runs[i]:
                groups[top(i)].append(i)
        source = {n.get("Id"): n for n in self.drawing.findall("Nets/Net")}
        for ids in groups.values():
            net = source.get(drawn[ids[0]].net_id)
            colour = None
            if net is not None and net.get("CustomColor") == "Y" and net.get("WireColor"):
                bgr = int(net.get("WireColor") or 0)
                colour = f"#{bgr & 255:02X}{bgr >> 8 & 255:02X}{bgr >> 16 & 255:02X}"
            pieces = [run for i in ids for run in runs[i]]
            level = [run for run in pieces if abs(run[0][1] - run[1][1]) < 1e-6]
            x, y = min(max(level or pieces, key=lambda run: math.dist(*run)))
            self.wire(doc, [(end(a), end(b)) for a, b in pieces], self.net_name[drawn[ids[0]].net],
                      place((x + 0.6, y) if level else (x, y + 0.6)), not level, colour)
        # a pin DipTrace joins to its net by name alone gets a short wire that carries the name
        ends = {_spot(p) for run in runs for piece in run for p in piece}
        lone = [(pin, tips[_spot(pin.tip)]) for part in self.s.parts.values() if part.sheet == sheet
                and part.hierarchy != "block" for pin in part.pins if pin.net and _spot(pin.tip) not in ends
                and not any(point_segment_distance(pin.tip, *piece) < 1e-3 for run in runs for piece in run)]
        for pin, at in lone:
            long = math.dist(pin.base, pin.tip) or 1.0
            away = ((pin.tip[0] - pin.base[0]) / long, (pin.tip[1] - pin.base[1]) / long)
            stop = _s(at[0] + away[0] * 5), _s(at[1] - away[1] * 5)
            self.lost["a pin on its net by name alone, given a short named wire"] += 1
            self.wire(doc, [(at, stop)], self.net_name[pin.net or ""], stop, abs(away[1]) > 0.5, None, show=not pin.part.port)

    @staticmethod
    def wire(doc: _Doc, pieces: list[tuple[Point, Point]], net: str, at: Point, upright: bool, colour: str | None,
             show: bool = False) -> None:
        ident = doc.add("WIRE", groupId="", locked=False, zIndex=0)
        for a, b in pieces:
            doc.add("LINE", lineGroup=ident, startX=a[0], startY=a[1], endX=b[0], endY=b[1],
                    **{**LINE, "strokeColor": colour}, strokeWidth=None)
        doc.text(ident, "NET", net, at, show=show, turn=90 if upright else 0, align=None)

    # ---- the board

    def write_board(self, ident: str, board: str) -> None:
        doc = _Doc(self, "PCB", ident, title="PCB", parent="", board=board, zIndex=None, source="")
        self.rules(doc)
        pairs = {}
        for pair in self.board.findall("DifferentialPairs/DifferentialPair"):
            for side, positive in (("PosNet", True), ("NegNet", False)):
                if pair.get(side) in self.nets:
                    pairs[pair.get(side) or ""] = pair.findtext("Name") or f"PAIR{pair.get('Id')}", positive
        for net, name in self.nets.items():
            title, positive = pairs.get(net, (None, False))
            doc.add("NET", _json(["NET", name]), netType=None, specialColor=None, retLine=True, differentialName=title,
                    isPositiveNet=positive, equalLengthGroupName=None)
        base = dict(partitionId="", groupId=0, locked=False, zIndex=0)
        outline = self.board.find("BoardOutline")
        assert outline is not None
        doc.add("POLY", **base, netName="", layerId=OUTLINE, width=5, path=_closed(outline, "the board's outline"),
                polyType="BOARD_OUTLINE")
        for part, refdes in zip(self.parts, self.refdes):
            self.part(doc, part, refdes)
        self.markings(doc)
        drilled = set()
        for via in self.b.pads:
            if not via.via:
                continue
            key = via.net, _spot(via.at), via.hole
            if not via.drilled:
                self.lost["a via mark DipTrace does not drill, left out"] += 1
            elif key in drilled:
                self.lost["a via drawn again on the same spot, one kept"] += 1
            else:
                drilled.add(key)
                doc.add("VIA", partitionId="", groupId=0, netName=via.net or "", ruleName="", centerX=_m(via.at[0]),
                        centerY=_m(via.at[1]), holeDiameter=_m(via.hole), viaDiameter=_m(2 * via.shape.radius),
                        viaType="NORMAL", topSolderExpansion=None, bottomSolderExpansion=None, locked=False, zIndex=0,
                        unusedInnerLayers=[])
        for net in self.board.findall("Nets/Net"):
            for trace in net.findall("Traces/Trace"):
                self.trace(doc, trace, net.findtext("Name") or "")
        for element in self.board.findall("Shapes/Shape"):
            layer = element.get("Layer") or ""
            if layer != "Signal/Plane":
                self.shape(doc, element, "the board")
        for copper in (p for p in self.b.pads if p.copper):
            for layer in copper.layers if copper.layers is not None else self.b.layers:
                if copper.shape.filled:
                    self.fill(doc, self.copper[layer], _ring(copper.shape.points), copper.net or "")
                for a, b in _edges(copper.shape):
                    doc.add("LINE", **base, netName=copper.net or "", layerId=self.copper[layer], startX=_m(a[0]),
                            startY=_m(a[1]), endX=_m(b[0]), endY=_m(b[1]), width=_m(2 * copper.shape.radius))
        for layers, area in self.b.keepouts:
            if not area.filled or area.radius > 1e-9:
                raise Unsupported("a keep-out is a line, not an area")
            for layer in [MULTI] if layers is None else [self.copper[k] for k in sorted(layers)]:
                doc.add("REGION", **base, layerId=layer, width=1, prohibitType=["TRACK", "VIA", "COPPER"],
                        path=[_ring(area.points)], name="PROHIBIT", regionType="PROHIBIT")
        for i, (element, pour) in enumerate(self.pours):
            doc.add("POUR", **base, netName=pour.net or "", layerId=self.copper[pour.layer], width=_m(pour.line_width),
                    name=f"POUR_{i + 1}_{self.b.layer_names[pour.layer]}", order=i, path=[_closed(element, f"pour {i + 1}")],
                    pourType={"pourType": "SOLID", "fineness": 8}, keepIsland=False)

    def pouring(self) -> list[tuple[ET.Element, Pour]]:
        """The pours in the order they pour: DipTrace takes the lowest priority first, then the smaller."""
        found = []
        for element, pour in zip(self.board.findall("CopperPours/CopperPour"), self.b.pours):
            if len(pour.outline) < 3 or polygon_area(pour.outline) < 1e-4:
                self.lost["a pour of no area, left out"] += 1
            elif pour.net is None and pour.fill is None:
                # EasyEDA would fill it and cut the pours around it off
                self.lost["a pour of no net that holds no copper in DipTrace, left out"] += 1
            elif (element.get("Type") or "Solid") != "Solid":
                raise Unsupported(f"pour {element.get('Id')} is {element.get('Type')}, not solid")
            else:
                found.append((element, pour))
        return sorted(found, key=lambda e: (e[1].priority, polygon_area(e[1].outline)))

    def rules(self, doc: _Doc) -> None:
        names = {self.copper[k]: name for k, name in self.b.layer_names.items()}
        inner = [n for n in names if n > 2]
        safe = self.clearance()
        joints: Counter[Any] = Counter()  # EasyEDA has one rule for all pours: the largest planes set it
        for _, p in self.pours:
            joints[p.clearance, p.spoke, p.spoke_width, p.smd_spoke, p.smd_spoke_width] += polygon_area(p.outline)
        usual = joints.most_common(1)[0][0] if joints else (max(safe, 0.2), "4 spoke", 0.3, "4 spoke", 0.3)
        for joint in joints:
            if joint != usual:
                count = sum((p.clearance, p.spoke, p.spoke_width, p.smd_spoke, p.smd_spoke_width) == joint
                            for _, p in self.pours)
                self.lost[f"{count} pours keep {joint[0]:g} mm and join by {joint[1]}/{joint[3]}: they pour by the "
                          f"common rule, {usual[0]:g} mm and {usual[1]}/{usual[3]}"] += 1
        if {usual[1], usual[3]} - JOINTS.keys():
            raise Unsupported(f"pours join pads by {usual[1]!r}/{usual[3]!r}")
        edge = min((_f(p, "BoardClearance", usual[0]) for p in self.board.findall("CopperPours/CopperPour")), default=0.3)
        swell, shrink = (self.settings.findtext(t) for t in ("SolderMaskSwell", "PasteMaskShrink"))
        track: dict[str, Any] = {}
        for kind, ident, fields in self.blank:
            fields = json.loads(json.dumps(fields))
            if kind == "LAYER" and fields["layerId"] in inner:
                fields.update(use=True, show=True, layerName=names[fields["layerId"]] or fields["layerName"])
            elif kind == "LAYER_PHYS":
                continue
            elif kind == "RULE":
                rule, context = json.loads(ident)[1], fields["ruleContext"]
                fit_rule(rule, context, self.b, safe, usual[0], edge)
                if rule == "SOLDER" and swell:
                    context.update(padTopExpan=_m(float(swell)), padBotExpan=_m(float(swell)))
                elif rule == "PASTE" and shrink:
                    context.update(padTopExpan=_m(-float(shrink)), padBotExpan=_m(-float(shrink)))
                elif rule == "TRACK":
                    track = fields
                elif rule == "DIFFER_ENTAIL" and self.b.diff_pairs:
                    nets = {n for a, b, _ in self.b.diff_pairs for n in (a, b)}
                    gap = min((g for *_, g in self.b.diff_pairs if g), default=safe)
                    context["stroWidth"]["content"][0].update(
                        stroMin=_m(min((s.width for s in self.b.segments if s.net in nets), default=.127)))
                    context["spacing"]["content"][0].update(spacMin=_m(gap), spacDef=_m(gap))
                elif rule == "COPPER":
                    for pads, spoke, width in (("sglPad", usual[3], usual[4]), ("mulPad", usual[1], usual[2])):
                        context[pads]["content"][0].update(connType=JOINTS[spoke], spoWidth=_m(width), spoSpac=_m(usual[0]))
            doc.add(kind, ident, **fields)
        for name, width in self.classes().items():
            fields = json.loads(json.dumps(track))
            fields["ruleState"] = "NORMAL"
            fields["ruleContext"]["track"]["content"][0]["stroDef"] = _m(width)
            doc.add("RULE", _json(["RULE", "TRACK", name]), **fields)
        self.stack(doc)

    def clearance(self) -> float:
        """One gap for all copper: the loosest the source asks for, so that nothing it allows is an error there."""
        kinds = {a + "To" + b for a in ("Trace", "Via", "Pad", "Smd") for b in ("Trace", "Via", "Pad", "Smd")}
        asked = {round(v, 4) for rules in self.b.clearances.values() for k, v in rules.items() if k in kinds and v > 0}
        asked |= {self.b.class_clearance} if self.b.class_clearance and not asked else set()
        if not asked:
            asked = {_f(e, "Clearance") for e in self.board.findall("NetClasses/NetClass//LayProperty") if _f(e, "Clearance")}
        if len(asked) > 1:
            self.lost[f"clearances {', '.join(f'{v:g}' for v in sorted(asked))} mm: the DRC rule takes the least"] += 1
        return min(asked, default=0.127)

    def classes(self) -> dict[str, float]:
        return {name: width for name, width in self.b.net_classes.values() if name != "Default" and width}

    def members(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {name: [] for name in self.classes()}
        for net, (name, _) in self.b.net_classes.items():
            if name in found:
                found[name].append(net)
        return found

    def stack(self, doc: _Doc) -> None:
        physical = {json.loads(i)[1]: f for k, i, f in self.blank if k == "LAYER_PHYS"}
        rows: list[tuple[int, dict[str, Any]]] = []
        between: list[ET.Element] = []
        for item in self.board.findall("LayerStackItems/LayerStackItem"):
            material = item.find("Material")
            layer = int(item.get("Lay") or -1)
            if material is None:
                continue
            if layer not in self.copper:
                between.append(material)
                continue
            if rows:  # EasyEDA keeps one dielectric between two copper layers
                thick = sum(_f(m, "Thickness") for m in between)
                er = sum(_f(m, "Thickness") * _f(m, "Constant") for m in between) / thick if thick else 4.5
                rows.append((361 + sum(n > 300 for n, _ in rows), {
                    **physical[361], "thickness": _m(thick), "permittivity": _r(er),
                    "material": " + ".join(dict.fromkeys(m.findtext("Name") or "" for m in between))}))
            between = []
            rows.append((self.copper[layer], {**physical[1], "thickness": _m(_f(material, "Thickness"))}))
        if len(rows) != 2 * len(self.b.layers) - 1:
            self.lost["the layer stack-up is not in the file: the editor's default stays"] += 1
            rows = [(n, physical[n]) for n in (1, 361, 2)] if len(self.b.layers) == 2 else []
        for z, (n, fields) in enumerate([(n, physical[n]) for n in (3, 7, 5)] + rows + [(n, physical[n]) for n in (6, 8, 4)], 1):
            doc.add("LAYER_PHYS", _json(["LAYER_PHYS", n]), **{**fields, "zIndex": z})

    def part(self, doc: _Doc, part: ET.Element, refdes: str) -> None:
        key, at = (part.get("PatternStyle") or "", self.straight(part)), (_f(part, "X"), _f(part, "Y"))
        under = part.get("Side") == "Bottom"
        # both turn a part of the lower side after mirroring it, DipTrace in X and EasyEDA in Y: half a turn apart
        turn = _r((_degrees(part) + (180 if under else 0)) % 360)
        if refdes not in self.unique:
            holes = self.patterns[key[0]].findall("Holes/Hole")
            if holes and not part.findall("Pads/Pad"):
                # as a part no sheet knows, the editor would offer to take it off the board
                for hole in holes:
                    self.hole(doc, transform((_f(hole, "X"), _f(hole, "Y")), at=at, angle=_f(part, "Angle"), flip_x=under),
                              _f(hole, "HoleDiam") or _f(hole, "Diam"))
                self.lost[f"{refdes} is no part of the sheets: laid as a plain hole"] += 1
                return
            self.lost[f"{refdes} is on the board and not on the sheets"] += 1
            self.device_of[refdes] = self.late_devices[refdes]
        sections = self.sections.get(refdes, {})
        ident = doc.add("COMPONENT", partitionId="", groupId=0, layerId=2 if under else 1, x=_m(at[0]), y=_m(at[1]), angle=turn,
                        attrs={"Unique ID": self.unique.get(refdes, ""), "Reuse Block": "", "Group ID": "",
                               "Channel ID": sections[min(sections)] if sections else ""},
                        locked=False, zIndex=0, footprintPrimitives=True)
        for pad in part.findall("Pads/Pad"):
            number, own = self.pad_ids[key][pad.get("Id") or ""]
            doc.add("PAD_NET", _json(["PAD_NET", ident, number, own]), partitionId="", padLen=0,
                    padNet=self.nets.get(pad.get("NetId") or "", ""))
        mark = next((t for t in self.b.texts if t.owner == refdes and t.text == refdes and t.placed), None)
        self.attribute(doc, ident, "Footprint", self.footprints[key][0], under)
        self.attribute(doc, ident, "Designator", refdes, under, mark)
        self.attribute(doc, ident, "Device", self.device_of[refdes], under)
        if len(sections) > 1:
            self.attribute(doc, ident, "Multi-Part Group", "", under)
        if not sections:  # or the editor's DRC and its update from the sheets want it off the board
            self.attribute(doc, ident, "Convert to PCB", "no", under)

    def attribute(self, doc: _Doc, parent: str, key: str, value: str, under: bool, mark: Any = None) -> None:
        layer, at, height, turn = (4 if under else 3), (None, None), 1.143, 0.0
        if mark is not None:
            x0, y0, x1, y1 = mark.shape.box
            layer, at = LAYERS[mark.layer], (_m((x0 + x1) / 2), _m((y0 + y1) / 2))
            height, turn = mark.height or 1.0, _r(math.degrees(mark.angle) % 360)
        doc.add("ATTR", f"{parent}-a{doc.ticket}", partitionId="", groupId=0, parentId=parent, layerId=layer, x=at[0],
                y=at[1], key=key, value=value, keyVisible=False, valueVisible=mark is not None, fontFamily="default",
                fontSize=_letters(height), strokeWidth=_stroke_of(height), bold=False, italic=False,
                origin="CENTER_MIDDLE" if mark is not None else "LEFT_BOTTOM", angle=turn, reverse=False, expansion=0,
                mirror=layer in (4, 10), locked=False, zIndex=None)

    def markings(self, doc: _Doc) -> None:
        """Values, names and second reference designators printed on the board: plain texts there."""
        used = set()
        for text in self.b.texts:
            if text.owner not in self.owner.values() or text.owner not in self.unique:
                continue
            if text.text == text.owner and text.owner not in used and text.placed:
                used.add(text.owner)
                continue
            if not text.placed:
                self.lost[f"a marking on {text.layer} DipTrace places by itself, left out"] += 1
                continue
            if any(text.text == "\n".join(t.text or "" for t in s.findall("TextLines/TextLine")).replace("\n", " / ")
                   for s in self.pattern_texts(text.owner)):
                continue  # drawn with its footprint
            x0, y0, x1, y1 = text.shape.box
            self.string(doc, LAYERS[text.layer], text.text, ((x0 + x1) / 2, (y0 + y1) / 2), text.height or 1.0,
                        _r(math.degrees(text.angle) % 360), "Center", "Center")

    def pattern_texts(self, refdes: str) -> list[ET.Element]:
        part = self.parts[self.refdes.index(refdes)]
        return [s for s in self.patterns[part.get("PatternStyle") or ""].findall("Shapes/Shape") if s.get("Type") == "Text"]

    def trace(self, doc: _Doc, trace: ET.Element, net: str) -> None:
        points = trace.findall("Points/Point")
        i = 1
        while i < len(points):
            step = 2 if points[i].get("Arc") == "Y" else 1
            layer = int(points[i].get("Lay") or points[i - 1].get("Lay") or 0)
            width = _f(points[i], "Width") or _f(trace, "Width")
            for a, b, sweep in _runs(points[i - 1:i + step], f"a trace of {net}"):
                line = dict(partitionId="", groupId=0, locked=False, zIndex=0, netName=net, layerId=self.copper[layer],
                            startX=_m(a[0]), startY=_m(a[1]), endX=_m(b[0]), endY=_m(b[1]), width=_m(width))
                doc.add("ARC", **line, angle=_r(sweep), arcType="DOT") if sweep else doc.add("LINE", **line)
            i += step

    def write(self) -> str:
        board, schematic, pcb = self.uid("board")[:16], self.uid("schematic"), self.uid("pcb")
        _Doc(self, "BOARD", board, title=self.title, zIndex=1)
        doc = _Doc(self, "SCH", schematic, title="Schematic", board=board, zIndex=None, source="")
        for name, nets in self.members().items():
            doc.add("NET_CLASS", _json(["NET_CLASS", name]), nets=nets)
        self.write_footprints()
        self.write_sheets(schematic)
        self.late_devices = {}  # parts of the board alone: a device needs its document before the board's
        for part, refdes in zip(self.parts, self.refdes):
            if refdes not in self.unique:
                footprint = self.footprints[part.get("PatternStyle") or "", self.straight(part)][0]
                self.late_devices[refdes] = self.device("", part.findtext("Value") or refdes, {
                    **self.facts(part), "Footprint": footprint, "Designator": refdes})
        self.write_board(pcb, board)
        _Doc(self, "CONFIG", "CONFIG", defaultSheet="")
        return "\n".join(self.lines) + "\n"


def fit_rule(rule: str, context: dict[str, Any], b: Board, safe: float, pour: float, edge: float) -> None:
    """Set EasyEDA's rule for clearances, track widths or vias so that what the board holds passes. In mm: `safe`
    between copper, `pour` around a pour, `edge` from a pour to the board's edge."""
    if rule == "SAFE":  # rows: 0-6 copper by kind, 7 a pour, 8 a cut-out, 11 the board's edge, 12 a hole
        for i, row in enumerate(context["safeSpacing"][0]["content"]):
            for j in range(len(row)):
                if j <= 6 and i in (*range(7), 8, 11, 12):
                    row[j] = _m(safe)
                elif i == 7 or j == 7 and i == 12:
                    row[j] = _m(pour)
                elif j == 7 and i in (8, 11):
                    row[j] = _m(edge)
    elif rule == "TRACK":
        widths = [s.width for s in b.segments] + [2 * p.shape.radius for p in b.pads if p.copper and _edges(p.shape)]
        row = context["track"]["content"][0]
        row.update(stroMin=_m(min(widths, default=.127)), stroMax=max(row["stroMax"], _m(max(widths, default=0.0))))
    elif rule == "RADIUS":
        vias = [p for p in b.pads if p.via]
        if vias:
            (land, hole), _ = Counter((v.shape.radius, v.hole / 2) for v in vias).most_common(1)[0]
            context.update(minRadius=_m(min(v.shape.radius for v in vias)), defRadius=_m(land),
                           minInner=_m(min(v.hole / 2 for v in vias)), defInner=_m(hole),
                           maxRadius=max(context["maxRadius"], _m(max(v.shape.radius for v in vias))),
                           maxInner=max(context["maxInner"], _m(max(v.hole / 2 for v in vias))))


def _capsule(x0: float, y0: float, x1: float, y1: float) -> list[Any]:
    r = min(x1 - x0, y1 - y0) / 2
    if x1 - x0 > y1 - y0:
        return _route([((x0 + r, y0), (x1 - r, y0), 0.0), ((x1 - r, y0), (x1 - r, y1), 180.0),
                       ((x1 - r, y1), (x0 + r, y1), 0.0), ((x0 + r, y1), (x0 + r, y0), 180.0)])
    return _route([((x1, y0 + r), (x1, y1 - r), 0.0), ((x1, y1 - r), (x0, y1 - r), 180.0),
                   ((x0, y1 - r), (x0, y0 + r), 0.0), ((x0, y0 + r), (x1, y0 + r), 180.0)])


def _letters(height: float) -> float:
    """Font size that prints letters as high as DipTrace prints those of `height` mm, measured in Gerbers of one board
    out of both: EasyEDA's default font prints 0.66 of its size and 0.04 mm, DipTrace 0.07 mm more than the height."""
    return _r(max(_m((height + 0.03) / 0.66), 10.0))


def _stroke_of(height: float) -> float:
    return _r(min(6.0, _m(height) * 0.15))


def _spot(p: Point) -> tuple[float, float]:
    return round(p[0], 3) + 0.0, round(p[1], 3) + 0.0


def _number(raw: str | None, default: float) -> float:
    return float(raw) if raw else default


# ---- the comparison

def _off(source: list[Any], found: list[Any], what: str, tolerance: float = TOLERANCE) -> list[str]:
    """Objects of `source` with no counterpart in `found` within the rounding, and those left over. An object is
    (key, numbers); counterparts have one key."""
    left: dict[Any, list[tuple[float, ...]]] = defaultdict(list)
    for key, numbers in found:
        left[key].append(numbers)
    missing = []
    for key, numbers in source:
        near = min(left[key], key=lambda o: max((abs(a - b) for a, b in zip(numbers, o)), default=0), default=None)
        if near is None or max((abs(a - b) for a, b in zip(numbers, near)), default=0) > tolerance:
            missing.append((key, tuple(round(n, 4) for n in numbers)))
        else:
            left[key].remove(near)
    extra = [(key, tuple(round(n, 4) for n in o)) for key, rest in left.items() for o in rest]
    return [f"{what}: {len(items)} {word}, such as {items[0]}" for items, word in
            ((missing, "missing"), (extra, "that the source does not have")) if items]


def _side(layers: frozenset[int] | None, order: list[int]) -> tuple[int, ...] | None:
    return None if layers is None else tuple(sorted(order.index(k) for k in layers))


def _objects(board: Board) -> dict[str, list[Any]]:
    order = board.layers
    vias = {(p.net or "", _spot(p.at), p.hole): p for p in board.pads if p.via and p.drilled}
    strokes = [(s.net, s.layer, s.a, s.b, s.width) for s in board.segments if not s.arc and s.a != s.b]
    strokes += [(p.net or "", layer, a, b, 2 * p.shape.radius) for p in board.pads if p.copper
                for layer in (p.layers if p.layers is not None else order) for a, b in _edges(p.shape)]
    # the two readers cut an arc into chords of their own: the length of the arcs stands for them
    arcs: dict[Any, tuple[float]] = {}
    for s in board.segments:
        if s.arc:
            key = s.net, order.index(s.layer), round(s.width, 3)
            arcs[key] = (arcs.get(key, (0.0,))[0] + s.length,)
    return {
        "pads": [((p.owner, p.number, p.net or "", _side(p.layers, order)), (*p.at, *p.shape.box, p.hole))
                 for p in board.pads if p.part],
        # the box and which of its diagonals the track is, whichever end comes first
        "tracks": [((net, order.index(layer)), (*box_of((a, b)), width, math.copysign(
            min(abs(b[0] - a[0]), abs(b[1] - a[1])), (b[0] - a[0]) * (b[1] - a[1])))) for net, layer, a, b, width in strokes],
        "arcs": list(arcs.items()),
        "vias": [((p.net or "", None if p.layers is None or len(p.layers) == len(order) else _side(p.layers, order)),
                  (*p.at, p.hole, p.shape.radius)) for p in vias.values()],
        "copper shapes": [((p.net or "", k), box_of(p.shape.points)) for p in board.pads if p.copper and p.shape.filled
                          for k in (_side(p.layers, order) or range(len(order)))],
        "pours": [((p.net or "", order.index(p.layer)), box_of(p.outline)) for p in board.pours],
        "keep-outs": [((None if layers is None else k,), area.box) for layers, area in board.keepouts
                      for k in ((0,) if layers is None else _side(layers, order) or ())],
        "outline": [((), box_of(board.outline))] if board.outline else [],
        "holes": [((), (*at, size)) for at, size, owner in board.holes if owner != "via"],
        "differential pairs": [((a.upper(), b.upper()), ()) for a, b, _ in board.diff_pairs],  # the editor capitalises
    }


def _edges(shape: Shape) -> list[tuple[Point, Point]]:
    """The strokes a shape of copper is drawn with; none for a plain area."""
    if shape.radius <= 1e-9:
        return []
    points = shape.points + shape.points[:1] if shape.filled else shape.points
    return [(a, b) for a, b in pairwise(points) if a != b] or [(points[0], points[0])]


def _pins(schematic: Schematic) -> dict[tuple[str, str], str | None]:
    return {(p.refdes, q.number): q.net for p in schematic.parts.values() if not p.port and not p.hierarchy for q in p.pins}


def _wanted_pins(writer: _Writer) -> dict[tuple[str, str], str | None]:
    return {(p.refdes, writer.number(p, q.index)): writer.net_name[q.net] if q.net else None
            for p in writer.normal() for q in p.pins}


def _pins_off(wanted: dict[Any, Any], found: dict[Any, Any], what: str) -> list[str]:
    odd = [(".".join(k), wanted.get(k, "no such pin"), found.get(k, "no such pin")) for k in sorted(wanted.keys() | found.keys())
           if (wanted.get(k, "?") or None) != (found.get(k, "?") or None)]
    # a pin alone on its net may have no net: nothing is joined either way
    alone = Counter(v for v in wanted.values() if v)
    odd = [o for o in odd if not (alone.get(o[1]) == 1 and o[2] is None)]
    return [f"{what}: {len(odd)} pins differ, such as {odd[0][0]}: {odd[0][1]!r} in the source, {odd[0][2]!r} here"] if odd else []


def compare(writer: _Writer, project: Path) -> tuple[list[str], dict[str, int]]:
    """Differences between the sources and `project` as makePCB reads each, and how much was compared."""
    there = easyeda_pro.read_board(project)
    source = _objects(replace(writer.b, pours=[pour for _, pour in writer.pours]))
    found = _objects(there)
    off = [line for what in source for line in _off(source[what], found[what], what)]
    wanted = _wanted_pins(writer)
    off += _pins_off(wanted, _pins(easyeda_pro.read_schematic(project)), "sheets")
    return off, {"pins": len(wanted), **{k: len(v) for k, v in source.items() if v}}


def disagreements(writer: _Writer) -> list[str]:
    """Where the source's own sheets and board differ: both are carried over as they are."""
    pads = {(p.owner, p.number): p.net for p in writer.b.pads if p.part}
    pins = _wanted_pins(writer)
    return [f"{r}.{n}: {net} on the sheet, {pads[r, n]} on the board" for (r, n), net in pins.items()
            if (r, n) in pads and net != pads[r, n] and (net or pads[r, n])] + \
        [f"{r}.{n}: {net} on the board, no such pin on the sheet" for (r, n), net in pads.items()
         if net and (r, n) not in pins and r in writer.unique]


def convert(board: Path, schematic: Path, out: Path, *, title: str | None = None, editor: str | None = None) -> dict[str, Any]:
    """Write the project at `out` and return the report. Raises ValueError and leaves `out` as it was when the
    project read back is not what the sources hold."""
    if out.suffix.lower() not in (".epro2", ".eprj2"):
        raise ValueError("--out must end in .epro2 or .eprj2")
    if out.suffix.lower() == ".eprj2" and not editor:
        raise ValueError("an .eprj2 is made by EasyEDA itself: give --editor, or write an .epro2 and import that")
    title = title or out.stem
    if not re.fullmatch(r"[\w .()+-]+", title):
        raise ValueError(f"the title {title!r} is also a file's name: letters, digits, spaces and _.()+- only")
    writer = _Writer(board, schematic, title)
    stream = writer.write()
    draft = out.with_name(f".{secrets.token_hex(6)}.epro2")
    made: Path | None = None
    try:
        with zipfile.ZipFile(draft, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("project2.json", json.dumps({"title": title, "cbb_project": False, "editorVersion": VERSION,
                                                          "introduction": "", "description": "", "custom_tags": ""}))
            archive.writestr(title + ".epru", stream)
        off, counted = compare(writer, draft)
        report: dict[str, Any] = {"written": str(out), "compared": counted}
        if not off and editor:
            made, report["editor"] = easyeda_editor.finish(editor, draft, title, writer.members(), _editor_wanted(writer))
            off, _ = compare(writer, made)
            broken = {f.objects[0] for f in unrouted(Layout(writer.b)).findings}
            there = report["editor"].pop("open_nets")
            report["editor"]["open_in_the_source_too"] = [n for n in there if n in broken]
            report["editor"]["OPEN_ONLY_HERE"] = [n for n in there if n not in broken]
        if off:
            raise ValueError("the project read back is not the source's:\n  " + "\n  ".join(off))
        os.replace(made or draft, out)
    finally:
        draft.unlink(missing_ok=True)
        if made is not None:
            made.unlink(missing_ok=True)
    report["sha256"] = hashlib.sha256(out.read_bytes()).hexdigest()
    report["changed"] = [f"{n} x {what}" if n > 1 else what for what, n in writer.lost.items()]
    report["source_sheets_and_board_differ"] = disagreements(writer)
    report["not_carried"] = "3D models; the poured copper itself: EasyEDA pours anew by its own rules"
    return report


def _editor_wanted(writer: _Writer) -> dict[str, str]:
    """The netlist to expect of the editor; it lists only parts that go to the board."""
    return {".".join(k): v for k, v in _wanted_pins(writer).items() if v and k[0] in writer.numbers}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-diptrace-easyeda", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path, help="DipTrace board XML export (.dipxml), in mm")
    parser.add_argument("schematic", type=Path, help="its schematic's XML export (.dchxml), in mm")
    parser.add_argument("--out", type=Path, required=True, help="the project to write: .epro2, or .eprj2 with --editor")
    parser.add_argument("--title", help="the project's name (default: the name of --out)")
    parser.add_argument("--editor", help="path of easyeda-pro.exe: import, pour and run DRC in a hidden window")
    args = parser.parse_args(argv)
    try:
        report = convert(args.board, args.schematic, args.out, title=args.title, editor=args.editor)
    except (OSError, ValueError, KeyError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
