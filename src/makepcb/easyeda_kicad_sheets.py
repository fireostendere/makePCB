"""The sheets of an EasyEDA Pro project as KiCad schematics, with their library of symbols.

A sheet's unit is 0.01 inch with Y up, KiCad counts 0.0001 mm with Y down: a point here is a pair of whole numbers of
those, so that what touches there touches here. In EasyEDA a name is one net on all sheets, so the names of wires become
global labels.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from .easyeda_pro import PART, PORT, POWER, Project, Rows, flag_name
from .geom import Point
from .schematic_reader import Net, Schematic

UNIT = 2540  # one unit of a sheet in KiCad's 0.0001 mm
MM = UNIT / 10000
STEP = 5  # units: the grid of both editors, 1.27 mm
TOUCH = 3  # of KiCad's units: what rounding may move apart
FRAME, BLOCK, DRAWING, SHORT = 20, 17, 21, 22  # kinds of symbols that are no parts
PAPERS = {"A5": (210.0, 148.0), "A4": (297.0, 210.0), "A3": (420.0, 297.0), "A2": (594.0, 420.0), "A1": (841.0, 594.0),
          "A0": (1189.0, 841.0)}
PINS = {"in": "input", "out": "output", "bi": "bidirectional", "passive": "passive", "power": "power_in", "ground": "power_in",
        "open collector": "open_collector", "open emitter": "open_emitter", "hiz": "tri_state"}
PIN_SHAPES = {0: "line", 1: "clock", 2: "inverted", 3: "inverted_clock"}
DASHES = {1: "dash", 2: "dot", 3: "dash_dot", "DASHED": "dash", "SHORT_DASH": "dash", "DOTTED": "dot", "DASH_DOT": "dash_dot"}
# what a part carries for the editor's own use, or what KiCad keeps in another place
OWN = {"Symbol", "Footprint", "Device", "Designator", "Relevance", "Unique ID", "Reuse Block", "Group ID", "Channel ID", "3D Model",
       "3D Model Title", "3D Model Transform", "Convert to PCB", "Add into BOM", "NET", "NO_CONNECT", "Global Net Name", "Value"}
NONE = "(fill (type none))"

Spot = tuple[int, int]
Place = Callable[[float, float], tuple[float, float]]  # the file's units -> mm of what is written


def quoted(text: object) -> str:
    plain = re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(text)).replace("\t", " ")
    return '"' + plain.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def num(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def xy(word: str, point: Point) -> str:
    return f"({word} {num(point[0])} {num(point[1])})"


def whole(units: float) -> int:
    """A sheet's units in KiCad's own: written so, a pin's end is where the wire to it was drawn, not a rounding away."""
    return round(units * UNIT)


def file_name(text: str) -> str:
    """A name that Windows takes for a file and KiCad for an entry of a library."""
    return re.sub(r'[\x00-\x1f\\/:*?"<>|{}$%]', "_", text).strip(" .") or "_"


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def escaped(net: str) -> str:
    """A net's name as KiCad keeps it in its files, where a slash parts the sheets of a path."""
    return net.replace("/", "{slash}")


class Names:
    """Different names for different things, however they are called."""

    def __init__(self) -> None:
        self.given: dict[Any, str] = {}
        self.taken: set[str] = set()

    def of(self, key: Any, wanted: str) -> str:
        if key not in self.given:
            name, n = wanted, 1
            while name.lower() in self.taken:
                n += 1
                name = f"{wanted}_{n}"
            self.taken.add(name.lower())
            self.given[key] = name
        return self.given[key]


@dataclass
class Look:
    """The styles a document names."""
    pens: dict[str, list[Any]]
    fonts: dict[str, list[Any]]

    @classmethod
    def of(cls, rows: Rows) -> Look:
        return cls({r[1]: r for r in rows if r[0] == "LINESTYLE"}, {r[1]: r for r in rows if r[0] == "FONTSTYLE"})

    def pen(self, name: Any) -> tuple[str, str]:
        """Its stroke and its fill."""
        row = [*(self.pens.get(str(name)) or []), *[None] * 7][:7] if str(name) in self.pens else [None] * 7
        color = _color(row[2])
        stroke = f"(stroke (width {num(number(row[5]) * MM if row[5] else 0)}) (type {DASHES.get(row[3], 'default')})" + \
            (f" (color {color} 1)" if color else "") + ")"
        inside = _color(row[4])
        return stroke, f"(fill (type color) (color {inside} 1))" if inside else NONE

    def size(self, name: Any) -> float:
        """Of letters in mm: EasyEDA counts a line of text, KiCad the height of a capital."""
        row = self.fonts.get(str(name))
        return round(min(max((number(row[5]) if row else 0.0) or 10.0, 2.0), 400.0) * MM / 2, 3)

    def anchor(self, name: Any) -> tuple[int, int]:
        """0, 1, 2 for left, middle, right and for top, middle, bottom."""
        row = self.fonts.get(str(name)) or []
        up, across = (row[10], row[11]) if len(row) > 11 else (None, None)
        return 0 if across is None else int(across), 2 if up is None else int(up)


def _color(text: Any) -> str:
    m = re.fullmatch(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", str(text or ""))
    return " ".join(str(int(v, 16)) for v in m.groups()) if m else ""


def justified(across: int, up: int) -> str:
    words = [w for w in (("left", "", "right")[across], ("top", "", "bottom")[up]) if w]
    return f" (justify {' '.join(words)})" if words else ""


def effects(size: float, across: int = 1, up: int = 1, hide: bool = False) -> str:
    return f"(effects (font (size {num(size)} {num(size)})){justified(across, up)}{' (hide yes)' if hide else ''})"


def upright(turn: Any, across: int, up: int) -> tuple[int, int, int]:
    """A text turned by any quarter as KiCad draws it, along 0 or 90 degrees, with its anchor in the same place."""
    quarter = round(number(turn) / 90) % 4
    return (quarter % 2) * 90, 2 - across if quarter > 1 else across, 2 - up if quarter > 1 else up


def figures(rows: Rows, look: Look, place: Place, tenths: bool, lost: Counter[str], uid: Callable[[object], str] | None) -> list[str]:
    """The lines, areas and texts of a symbol or a sheet. KiCad counts the turn of a symbol's text in tenths of a degree."""
    found = []
    end = lambda row: f" (uuid {quoted(uid(row[1]))}))" if uid else ")"  # noqa: E731

    def line(points: list[Point], pen: Any, row: list[Any]) -> str:
        stroke, fill = look.pen(pen)
        closed = len(points) > 2 and points[0] == points[-1]
        return f"(polyline (pts {' '.join(xy('xy', place(*p)) for p in points)}) {stroke} {fill if closed else NONE}{end(row)}"

    for row in rows:
        kind = row[0]
        if kind == "RECT":
            x1, y1, x2, y2 = row[2:6]
            stroke, fill = look.pen(row[9])
            if number(row[8]) % 360:
                turn = math.radians(number(row[8]))
                about = lambda x, y: (x1 + (x - x1) * math.cos(turn) - (y - y1) * math.sin(turn),  # noqa: E731
                                      y1 + (x - x1) * math.sin(turn) + (y - y1) * math.cos(turn))
                found.append(line([about(*p) for p in ((x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1))], row[9], row))
            else:
                found.append(f"(rectangle {xy('start', place(x1, y1))} {xy('end', place(x2, y2))} {stroke} {fill}{end(row)}")
        elif kind == "POLY":
            points = [(row[2][i], row[2][i + 1]) for i in range(0, len(row[2]) - 1, 2)]
            points += points[:1] if row[3] and points[:1] != points[-1:] else []
            if len(points) > 1:
                found.append(line(points, row[4], row))
        elif kind == "CIRCLE":
            stroke, fill = look.pen(row[5])
            found.append(f"(circle {xy('center', place(row[2], row[3]))} (radius {num(row[4] * MM)}) {stroke} {fill}{end(row)}")
        elif kind == "ELLIPSE":
            turn, (rx, ry) = math.radians(number(row[6])), row[4:6]
            if abs(rx - ry) < 1e-6:
                stroke, fill = look.pen(row[7])
                found.append(f"(circle {xy('center', place(row[2], row[3]))} (radius {num(rx * MM)}) {stroke} {fill}{end(row)}")
                continue
            steps = [2 * math.pi * i / 36 for i in range(36)]
            points = [(row[2] + rx * math.cos(a) * math.cos(turn) - ry * math.sin(a) * math.sin(turn),
                       row[3] + rx * math.cos(a) * math.sin(turn) + ry * math.sin(a) * math.cos(turn)) for a in steps]
            found.append(line(points + points[:1], row[7], row))
        elif kind == "ARC":
            stroke, _ = look.pen(row[8])
            ends = [place(*row[i:i + 2]) for i in (2, 4, 6)]
            if abs((ends[1][0] - ends[0][0]) * (ends[2][1] - ends[0][1]) - (ends[1][1] - ends[0][1]) * (ends[2][0] - ends[0][0])) < 1e-4:
                found.append(line([(row[2], row[3]), (row[6], row[7])], row[8], row))  # three points of one line: no arc
                continue
            found.append(f"(arc {xy('start', ends[0])} {xy('mid', ends[1])} {xy('end', ends[2])} {stroke} {NONE}{end(row)}")
        elif kind == "BEZIER" and len(row[2]) >= 8:
            stroke, _ = look.pen(row[3])
            points = [(row[2][i], row[2][i + 1]) for i in range(0, len(row[2]) - 1, 2)]
            for i in range(0, len(points) - 3, 3):
                found.append(f"(bezier (pts {' '.join(xy('xy', place(*p)) for p in points[i:i + 4])}) {stroke} {NONE}" +
                             (f" (uuid {quoted(uid((row[1], i)))}))" if uid else ")"))
        elif kind == "TEXT" and str(row[5] or "").strip():
            turn, across, up = upright(row[4], *look.anchor(row[6]))
            x, y = place(row[2], row[3])
            found.append(f"(text {quoted(row[5])}{' (exclude_from_sim no)' if uid else ''} (at {num(x)} {num(y)} {turn * (10 if tenths else 1)}) "
                         f"{effects(look.size(row[6]), across, up)}{end(row)}")
        elif kind in ("OBJ", "TABLE", "BUS", "BUSENTRY"):
            lost[{"OBJ": "pictures on the sheets", "TABLE": "tables on the sheets"}.get(kind, "buses, which are drawing alone")] += 1
    return found


@dataclass
class Symbol:
    uuid: str
    kind: int
    name: str
    units: dict[str, Rows]  # section -> what is drawn in it
    attrs: dict[str, list[Any]]  # of the symbol
    pin_attrs: dict[str, dict[str, list[Any]]]
    look: Look


@dataclass
class Placed:
    """A part on the board or on a sheet as both show it."""
    ref: str
    fields: dict[str, str]  # Value, Footprint, Datasheet, Description and what else the project says of it
    in_bom: bool
    on_board: bool
    path: str = ""  # KiCad's, for the board
    sheet: str = ""
    file: str = ""


@dataclass
class Page:
    key: str
    name: str
    file: str
    uuid: str
    path: str
    text: str = ""


@dataclass
class Cluster:
    """Wires and pins of a page that touch."""
    wires: list[tuple[Spot, Spot]] = field(default_factory=list)
    pins: list[tuple[str, int]] = field(default_factory=list)  # part, pin
    meant: set[str] = field(default_factory=set)  # names EasyEDA has for it
    written: set[str] = field(default_factory=set)  # and those KiCad will find on it


def named_fields(project: Project, mine: dict[str, Any], device: dict[str, str], lib: str, footprint: str) -> dict[str, str]:
    """What the project says of a part, under KiCad's names. A value may point to another: "={Manufacturer Part}"."""
    said = {**{k: v for k, v in device.items() if v not in (None, "")}, **{k: v for k, v in mine.items() if v not in (None, "")}}

    def text(key: str, depth: int = 3) -> str:
        value = str(said.get(key) or "")
        if value.startswith("=") and depth:
            value = re.sub(r"\{([^{}]*)\}", lambda m: text(m[1], depth - 1), value[1:])
        return "" if value.strip() == "~" else value.strip()  # as KiCad's netlist has it

    title = project.names.get(str(mine.get("Device") or ""), "")
    # KiCad takes an empty value for one that differs from the board's
    fields = {"Value": text("Value") or text("Name") or title or text("Manufacturer Part") or footprint or "~", "Footprint": f"{lib}:{footprint}" if footprint else "",
              "Datasheet": text("Datasheet"), "Description": text("Description")}
    return fields | {k: text(k) for k in said if k not in OWN and k not in fields and not k.startswith(("@", "ki_")) and text(k)
                     and not (k == "Name" and text(k) == fields["Value"])}


def switched_off(mine: dict[str, Any], device: dict[str, str], key: str) -> bool:
    return str(mine.get(key) or device.get(key) or "").lower() == "no"


class Sheets:
    """Every page of a schematic and the symbols on them."""

    def __init__(self, project: Project, schematic: Schematic, keys: list[str], title: str, uid: Callable[[object], str],
                 footprint_name: Callable[[str], str], changed: Counter[str], lost: Counter[str]) -> None:
        self.project, self.schematic, self.title, self.uid = project, schematic, title, uid
        self.footprint_name, self.changed, self.lost = footprint_name, changed, lost
        self.names, self.symbols = Names(), {}
        self.library: dict[str, str] = {}  # name -> text of the symbol
        self.parts: dict[str, Placed] = {}
        self.net_of: dict[tuple[str, int], Net] = {node: net for net in schematic.nets for node in net.pins}
        self.pages_of: Counter[str] = Counter()  # net -> pieces it is drawn in
        self.names_of: dict[str, set[str]] = defaultdict(set)  # net -> all the names it has on the sheets
        self.flags = 0
        root = uid("root")
        files = Names()
        files.of("root", title)
        self.pages = []
        for key in keys:
            name = project.names.get(key, "") or "Sheet"
            if len(keys) == 1:
                self.pages.append(Page(key, name, title, root, f"/{root}"))
            else:
                own = uid(("sheet", key))
                name = files.of(key, name)
                self.pages.append(Page(key, name, f"{title}-{file_name(name)}", uid(("page", key)), f"/{root}/{own}"))
        self.root = root
        clusters = [self.clusters(i, page) for i, page in enumerate(self.pages)]
        for found, _ in clusters:
            for cluster in found:
                if (net := self.net(cluster)) is not None:
                    self.pages_of[net.name] += 1
                    self.names_of[net.name] |= cluster.meant
        for i, page in enumerate(self.pages):
            page.text = self.page(i, page, *clusters[i])

    # ---- symbols

    def symbol(self, uuid: str) -> Symbol | None:
        if uuid not in self.symbols:
            rows = self.project.symbols.get(uuid)
            if rows is None:
                return None
            kind = next((int(r[1].get("symbolType") or PART) for r in rows if r[0] == "HEAD" and isinstance(r[1], dict)), PART)
            units: dict[str, Rows] = {}
            section, attrs, pin_attrs = "", {}, defaultdict(dict)
            for row in rows:
                if row[0] == "PART":
                    section = str(row[1] or "")
                elif row[0] == "ATTR":
                    row = [*row, *[None] * 11][:11]
                    (pin_attrs[str(row[2])] if row[2] else attrs)[str(row[3])] = row
                elif row[0] not in ("DOCTYPE", "HEAD", "LINESTYLE", "FONTSTYLE", "GROUP"):
                    units.setdefault(section, []).append(row)
            name = file_name(self.project.names.get(uuid) or str((attrs.get("Symbol") or [""] * 5)[4] or "symbol"))
            self.symbols[uuid] = Symbol(uuid, kind, self.names.of(uuid, name), units or {"": []}, attrs, dict(pin_attrs), Look.of(rows))
            if kind in (PART, POWER):
                self.library[self.symbols[uuid].name] = self.symbol_text(self.symbols[uuid])
        return self.symbols[uuid]

    def symbol_text(self, s: Symbol) -> str:
        flag = s.kind == POWER
        name, prefix = quoted(s.name), "#PWR" if flag else re.sub(r"[?\d]+$", "", str((s.attrs.get("Designator") or [""] * 5)[4] or "")) or "U"
        at = lambda x, y: (x * MM, y * MM)  # noqa: E731
        pins = [(row, s.pin_attrs.get(str(row[1]), {})) for rows in s.units.values() for row in rows if row[0] == "PIN"]
        shown = {key: any(own.get(key, [None] * 7)[6] for _, own in pins) and not flag for key in ("NUMBER", "NAME")}
        value = str((s.attrs.get("Global Net Name") or s.attrs.get("Symbol") or [""] * 5)[4] or s.name)
        units = []
        for i, rows in enumerate(s.units.values(), 1):
            inner = figures(rows, s.look, at, True, self.lost, None)
            for row in (r for r in rows if r[0] == "PIN"):
                own = s.pin_attrs.get(str(row[1]), {})
                text = {key: str(own[key][4] or "") if key in own else "" for key in ("NAME", "NUMBER")}
                text["NAME"] = re.sub(r"~([^~{}]+)~", r"~{\1}", text["NAME"])  # a bar over a part of the name
                kind = "power_in" if flag else PINS.get(str((own.get("Pin Type") or [""] * 5)[4] or "").lower(), "unspecified")
                if kind == "power_in" and not flag and not row[2]:
                    kind = "passive"  # KiCad joins a hidden supply pin to the net of its name; EasyEDA does not
                size = {key: effects(s.look.size(own[key][10]) if key in own else 1.27) for key in text}
                inner.append(f"(pin {kind} {PIN_SHAPES.get(row[9] if len(row) > 9 else 0, 'line')} (at {num(whole(row[4]) / 10000)} {num(whole(row[5]) / 10000)} "
                             f"{round(number(row[7])) % 360}) (length {num(number(row[6]) * MM)}){'' if row[2] else ' hide'} "
                             f"(name {quoted(text['NAME'] or '~')} {size['NAME']}) (number {quoted(text['NUMBER'])} {size['NUMBER']}))")
            units.append(f"(symbol {quoted(f'{s.name}_{i}_1')}\n   " + "\n   ".join(inner) + ")")
        return (f"(symbol {name}{' (power)' if flag else ''}{'' if shown['NUMBER'] else ' (pin_numbers hide)'} (pin_names (offset 0.508)"
                f"{'' if shown['NAME'] else ' hide'}) (exclude_from_sim no) (in_bom {'no' if flag else 'yes'}) (on_board yes)\n  "
                + "\n  ".join(f"(property {quoted(k)} {quoted(v)} (at 0 0 0) {effects(1.27, hide=True)})" for k, v in (
                    ("Reference", prefix), ("Value", value), ("Footprint", ""), ("Datasheet", ""), ("Description", "")))
                + "\n  " + "\n  ".join(units) + ")")

    # ---- what touches on a page

    def frame(self, rows: Rows, attrs: dict[str, dict[str, list[Any]]]) -> tuple[float, float, dict[str, str]]:
        """The drawn frame's width and height in units, and what its table says."""
        for row in rows:
            if row[0] != "COMPONENT":
                continue
            mine = attrs.get(str(row[1]), {})
            said = {k: r[4] for k, r in mine.items()}
            symbol = self.symbol(str(said.get("Symbol") or self.project.devices.get(str(said.get("Device") or ""), {}).get("Symbol") or ""))
            if symbol is None or symbol.kind != FRAME:
                continue
            w, h = number(said.get("Width")), number(said.get("Height"))
            if w <= 0 or h <= 0:
                spots = [p for unit in symbol.units.values() for r in unit if r[0] == "RECT" for p in ((r[2], r[3]), (r[4], r[5]))]
                w, h = (max((p[i] for p in spots), default=0.0) for i in (0, 1))
            if w <= 0 or h <= 0:
                w, h = (v / MM for v in PAPERS.get(str(said.get("Page Size")), (0.0, 0.0)))
            return w, h, {k: str(v) for k, v in said.items() if v not in (None, "")}
        return 0.0, 0.0, {}

    def clusters(self, index: int, page: Page) -> tuple[list[Cluster], dict[str, Any]]:
        rows = self.project.sheets[page.key]
        attrs: dict[str, dict[str, list[Any]]] = defaultdict(dict)
        for row in rows:
            if row[0] == "ATTR":
                attrs[str(row[2])][str(row[3])] = [*row, *[None] * 11][:11]
        width, height, table = self.frame(rows, attrs)
        # what lies outside the frame moves the page, by whole steps of the grid
        spots = [(x, y) for r in rows if r[0] == "WIRE" for a in r[2] for x, y in ((a[0], a[1]), (a[2], a[3]))]
        spots += [(r[3], r[4]) for r in rows if r[0] == "COMPONENT"] + [(r[2], r[3]) for r in rows if r[0] == "TEXT"]
        spots += [p for r in rows if r[0] == "RECT" for p in ((r[2], r[3]), (r[4], r[5]))]
        spots += [(p.tip[0] / MM, p.tip[1] / MM) for part in self.schematic.parts.values() if part.sheet == str(index) for p in part.pins]
        xs, ys = [x for x, _ in spots] or [0.0], [y for _, y in spots] or [0.0]
        margin = 40.0
        left = min(0.0, min(xs) - margin) if min(xs) < 0 or not width else 0.0
        low = min(0.0, min(ys) - margin) if min(ys) < 0 or not height else 0.0
        right, high = max(width, max(xs) + margin if max(xs) > width else 0.0), max(height, max(ys) + margin if max(ys) > height else 0.0)
        dx, top = -math.floor(left / STEP) * STEP, math.ceil(high / STEP) * STEP
        ground = {"dx": dx, "top": top, "size": ((right + dx) * MM, (top - low) * MM), "attrs": attrs, "table": table}
        spot = lambda x, y: (whole(x + dx), whole(top - y))  # noqa: E731
        ground["spot"] = spot

        placed = {cid: pid for (sheet, cid), pid in self.schematic.stats["part_records"].items() if sheet == str(index)}
        ground["placed"] = placed
        # a flag's or a port's net is what it is called, whatever designator it may have too
        called = {pid: flag_name(self.project, {k: r[4] for k, r in attrs[cid].items()}, self.project.symbols[part.style])
                  for cid, pid in placed.items() if (part := self.schematic.parts[pid]).port}
        ground["called"] = called
        tips: dict[Spot, list[tuple[str, int]]] = defaultdict(list)
        turned: dict[str, tuple[Symbol, tuple[int, int, int, int], Spot]] = {}
        for row in (r for r in rows if r[0] == "COMPONENT" and str(r[1]) in placed):
            part = self.schematic.parts[placed[str(row[1])]]
            symbol = self.symbol(part.style)
            assert symbol is not None  # the reader has found it
            quarter = number(row[5]) / 90
            if abs(quarter - round(quarter)) > 1e-6:
                raise ValueError(f"{part.refdes} is turned by {row[5]} degrees on {page.name}: KiCad knows quarters alone")
            c, s = ((1, 0), (0, 1), (-1, 0), (0, -1))[round(quarter) % 4]
            turn = (-c, s, s, c) if row[6] else (c, -s, s, c)  # turned, then mirrored left to right
            at = spot(row[3], row[4])
            turned[str(row[1])] = symbol, turn, at
            pins = [r for r in symbol.units.get(part.section) or next(iter(symbol.units.values())) if r[0] == "PIN"]
            for i, pin in enumerate(pins):
                x, y = whole(pin[4]), whole(pin[5])
                tips[at[0] + turn[0] * x + turn[1] * y, at[1] - turn[2] * x - turn[3] * y].append((part.id, i))
        ground["turned"], ground["tips"] = turned, tips

        cells: dict[Spot, list[Spot]] = defaultdict(list)
        for tip in tips:
            cells[tip[0] // 1000, tip[1] // 1000].append(tip)

        def snapped(p: Spot) -> Spot:
            near = [q for i in (-1, 0, 1) for j in (-1, 0, 1) for q in cells.get((p[0] // 1000 + i, p[1] // 1000 + j), ())]
            return min((q for q in near if math.dist(p, q) <= TOUCH), key=lambda q: math.dist(p, q), default=p)

        runs: dict[tuple[Spot, Spot], str] = {}
        points: dict[Spot, str] = {}  # a wire of no length, which carries a name to pins that touch
        for row in (r for r in rows if r[0] == "WIRE"):
            for x1, y1, x2, y2 in row[2]:
                a, b = snapped(spot(x1, y1)), snapped(spot(x2, y2))
                if a != b:
                    runs[min(a, b), max(a, b)] = str(row[1])
                elif a in tips:
                    points[a] = str(row[1])
        ends = sorted({*tips, *(p for run in runs for p in run)})
        pieces: dict[tuple[Spot, Spot], str] = {}
        for (a, b), wire in runs.items():
            length = math.dist(a, b)
            on = [(((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / length, p) for p in _between(ends, a, b)
                  if abs((p[0] - a[0]) * (b[1] - a[1]) - (p[1] - a[1]) * (b[0] - a[0])) <= TOUCH * length]
            chain = [a, *(p for along, p in sorted(on) if 0 < along < length and p not in (a, b)), b]
            pieces.update({(min(p, q), max(p, q)): wire for p, q in pairwise(chain)})
        ground["pieces"] = pieces

        parent: dict[Spot, Spot] = {p: p for p in ends}

        def find(p: Spot) -> Spot:
            while parent[p] != p:
                parent[p] = parent[parent[p]]
                p = parent[p]
            return p

        for a, b in pieces:
            parent[find(a)] = find(b)
        found: dict[Spot, Cluster] = defaultdict(Cluster)
        for piece, wire in pieces.items():
            cluster = found[find(piece[0])]
            cluster.wires.append(piece)
            said = attrs.get(wire, {}).get("NET")
            if said is not None and said[4]:
                cluster.meant.add(str(said[4]))
                if said[6] and said[7] is not None and not str(said[4]).startswith("$"):
                    cluster.written.add(str(said[4]))
        for tip, nodes in tips.items():
            cluster = found[find(tip)]
            if (said := attrs.get(points.get(tip, ""), {}).get("NET")) is not None and said[4]:
                cluster.meant.add(str(said[4]))
            for pid, i in nodes:
                part = self.schematic.parts[pid]
                cluster.pins.append((pid, i))
                if called.get(part.id):
                    cluster.meant.add(called[part.id])
                    cluster.written.add(called[part.id])
        return list(found.values()), ground

    def net(self, cluster: Cluster) -> Net | None:
        for node in cluster.pins:
            if node in self.net_of:
                return self.net_of[node]
        return None

    # ---- a page

    def page(self, index: int, page: Page, clusters: list[Cluster], ground: dict[str, Any]) -> str:
        spot, attrs, look = ground["spot"], ground["attrs"], Look.of(self.project.sheets[page.key])
        rows = self.project.sheets[page.key]
        uid = lambda key: self.uid((page.key, key))  # noqa: E731
        mm = lambda p: (p[0] / 10000, p[1] / 10000)  # noqa: E731
        place = lambda x, y: ((x + ground["dx"]) * MM, (ground["top"] - y) * MM)  # noqa: E731
        out = figures(rows, look, place, False, self.lost, uid)

        ends = Counter(p for piece in ground["pieces"] for p in piece)
        for p, nodes in ground["tips"].items():
            ends[p] += len(nodes)
        out += [f"(junction {xy('at', mm(p))} (diameter 0) (color 0 0 0 0) (uuid {quoted(uid(('junction', p)))}))"
                for p, n in sorted(ends.items()) if n > 2]
        out += [f"(wire (pts {xy('xy', mm(a))} {xy('xy', mm(b))}) (stroke (width 0) (type default)) (uuid {quoted(uid(('wire', a, b)))}))"
                for a, b in sorted(ground["pieces"])]
        out += self.labels(clusters, ground, attrs, uid)

        for row in (r for r in rows if r[0] == "COMPONENT"):
            cid = str(row[1])
            if cid in ground["turned"]:
                out += self.component(row, page, ground, look, uid)
                continue
            said = {k: r[4] for k, r in attrs.get(cid, {}).items()}
            symbol = self.symbol(str(said.get("Symbol") or self.project.devices.get(str(said.get("Device") or ""), {}).get("Symbol") or ""))
            if symbol is None:
                self.lost["parts whose symbol the project does not hold"] += 1
            elif symbol.kind == SHORT:
                self.lost["short symbols, which join two nets"] += 1
            elif symbol.kind != FRAME:
                c, s = ((1, 0), (0, 1), (-1, 0), (0, -1))[round(number(row[5]) / 90) % 4]
                flip = -1 if row[6] else 1
                there = lambda x, y, at=(row[3], row[4]), c=c, s=s, flip=flip: place(  # noqa: E731
                    at[0] + flip * (c * x - s * y), at[1] + s * x + c * y)
                drawn = [r for unit in symbol.units.values() for r in unit]
                out += figures(drawn, symbol.look, there, False, self.lost, lambda key, cid=cid: uid((cid, key)))
                if symbol.kind == BLOCK:
                    self.lost["blocks that stand for a schematic of their own: their drawing is kept"] += 1

        paper = min(((n, size) for n, size in PAPERS.items() if all(a >= b - 1 for a, b in zip(size, ground["size"]))),
                    key=lambda n: n[1][0], default=("", (0.0, 0.0)))
        fits = paper[0] and all(a <= b * 1.02 + 1 for a, b in zip(paper[1], ground["size"]))
        size = quoted(paper[0]) if fits else f'"User" {num(ground["size"][0])} {num(ground["size"][1])}'
        table = ground["table"]
        block = [f"({word} {quoted(text)})" for word, text in (("title", page.name), ("date", table.get("@Update Date", "")),
                                                               ("rev", table.get("Version", "")), ("company", table.get("Company", ""))) if text]
        used = sorted({self.symbols[s.uuid].name for s, _, _ in ground["turned"].values() if s.kind in (PART, POWER)})
        library = "\n ".join(self.library[n].replace(f"(symbol {quoted(n)}", f"(symbol {quoted(f'{self.title}:{n}')}", 1) for n in used)
        single = len(self.pages) == 1
        return "\n".join([
            f'(kicad_sch (version 20231120) (generator "makepcb") (generator_version "1.0") (uuid {quoted(page.uuid)}) (paper {size})',
            f"(title_block {' '.join(block)})", f"(lib_symbols {library})", *out,
            *(['(sheet_instances (path "/" (page "1")))'] if single else []), ")\n"])

    def labels(self, clusters: list[Cluster], ground: dict[str, Any], attrs: dict[str, dict[str, list[Any]]],
               uid: Callable[[object], str]) -> list[str]:
        out: list[str] = []
        ends = Counter(p for piece in ground["pieces"] for p in piece)
        owner = {piece: i for i, cluster in enumerate(clusters) for piece in cluster.wires}

        def clear(at: Spot, wires: Iterable[tuple[Spot, Spot]]) -> Spot:
            """KiCad joins all the wires under a label: where another net's crosses there, an end of an own one instead."""
            mine = {owner[w] for w in wires}
            if {i for (a, b), i in owner.items() if math.dist(at, _nearest(at, a, b)) <= TOUCH} <= mine:
                return at
            return min((p for w in wires for p in w), key=lambda p: math.dist(p, at))

        def label(name: str, at: Spot, way: int, shape: str = "passive") -> None:
            out.append(f"(global_label {quoted(escaped(name))} (shape {shape}) (at {num(at[0] / 10000)} {num(at[1] / 10000)} {way}) "
                       f"(fields_autoplaced yes) {effects(1.27, 0 if way < 180 else 2)} (uuid {quoted(uid(('label', name, at)))}))")

        def outward(at: Spot, wires: Iterable[tuple[Spot, Spot]], turn: int) -> int:
            """The way a label looks away from the end of a wire; along `turn` elsewhere."""
            mine = [b if a == at else a for a, b in wires if at in (a, b)]
            if len(mine) != 1 or at in ground["tips"]:
                return turn
            dx, dy = at[0] - mine[0][0], mine[0][1] - at[1]
            return (0 if dx > 0 else 180) if abs(dx) >= abs(dy) else 90 if dy > 0 else 270

        # names drawn at the wires
        for row_id, wires in self._by_wire(ground["pieces"]).items():
            said = attrs.get(row_id, {}).get("NET")
            if said is None or not said[4] or not said[6] or said[7] is None or str(said[4]).startswith("$"):
                continue
            spot = ground["spot"](said[7], said[8])
            at = min((_nearest(spot, a, b) for a, b in wires), key=lambda p: math.dist(p, spot))
            for end in sorted({p for w in wires for p in w if ends[p] == 1 and p not in ground["tips"]}, key=lambda p: math.dist(p, spot)):
                if math.dist(end, at) <= STEP * UNIT * 4:
                    at = end
                break
            at = clear(at, wires)
            label(str(said[4]), at, outward(at, wires, 90 if round(number(said[9]) / 90) % 2 else 0))
        # ports
        for tip, nodes in ground["tips"].items():
            for pid, i in nodes:
                part = self.schematic.parts[pid]
                symbol = self.symbols[part.style]
                if symbol.kind == PORT and ground["called"][pid]:
                    pin = part.pins[i]
                    dx, dy = pin.base[0] - pin.tip[0], pin.base[1] - pin.tip[1]
                    way = (0 if dx >= 0 else 180) if abs(dx) >= abs(dy) else 90 if dy > 0 else 270
                    label(ground["called"][pid], tip, way, {"Input": "input", "Output": "output", "Bidirectional": "bidirectional"}.get(pin.kind, "passive"))
        # names EasyEDA keeps without drawing them, and nets in several pieces that have none
        for cluster in clusters:
            net = self.net(cluster)
            wanted = {n for n in cluster.meant if not n.startswith("$")} - cluster.written
            if not wanted and not cluster.written and net is not None and self.pages_of[net.name] > 1:
                wanted = {net.name}
            if not wanted or not cluster.wires and len(cluster.pins) < 1:
                continue
            free = [p for w in cluster.wires for p in w if ends[p] == 1 and p not in ground["tips"]]
            long = max(cluster.wires, key=lambda w: math.dist(*w), default=None)
            at = free[0] if free else ((long[0][0] + long[1][0]) // 2, (long[0][1] + long[1][1]) // 2) if long and (
                long[0][0] == long[1][0] or long[0][1] == long[1][1]) else long[0] if long else \
                next(t for t, nodes in ground["tips"].items() if cluster.pins[0] in nodes)
            at = clear(at, cluster.wires) if cluster.wires else at
            for name in sorted(wanted):
                label(name, at, outward(at, cluster.wires, 0 if long is None or long[0][0] == long[1][0] else 90))
                self.changed["names EasyEDA keeps at a wire without drawing them: a label shows them"] += 1
        # pins marked as not connected
        marked = {parent.replace("-", "") for parent, own in attrs.items() if str((own.get("NO_CONNECT") or [""] * 5)[4]).lower() == "yes"}
        for cid, (symbol, _, _) in ground["turned"].items():
            part = self.schematic.parts[ground["placed"][cid]]
            pins = [r for r in symbol.units.get(part.section) or next(iter(symbol.units.values())) if r[0] == "PIN"]
            for i, pin in enumerate(pins):
                own = symbol.pin_attrs.get(str(pin[1]), {}).get("NO_CONNECT")
                if not (f"{cid}{pin[1]}".replace("-", "") in marked or own is not None and str(own[4]).lower() == "yes"):
                    continue
                tip = next(t for t, nodes in ground["tips"].items() if (part.id, i) in nodes)
                if not ends[tip] and len(ground["tips"][tip]) == 1:
                    out.append(f"(no_connect (at {num(tip[0] / 10000)} {num(tip[1] / 10000)}) (uuid {quoted(uid(('nc', tip)))}))")
        return out

    @staticmethod
    def _by_wire(pieces: dict[tuple[Spot, Spot], str]) -> dict[str, list[tuple[Spot, Spot]]]:
        found: dict[str, list[tuple[Spot, Spot]]] = defaultdict(list)
        for piece, wire in pieces.items():
            found[wire].append(piece)
        return found

    def component(self, row: list[Any], page: Page, ground: dict[str, Any], look: Look, uid: Callable[[object], str]) -> list[str]:
        cid = str(row[1])
        symbol, turn, at = ground["turned"][cid]
        if symbol.kind == PORT:
            return []
        part = self.schematic.parts[ground["placed"][cid]]
        own = ground["attrs"].get(cid, {})
        said = {k: r[4] for k, r in own.items()}
        device = self.project.devices.get(str(said.get("Device") or ""), {})
        rotation, unit = round(number(row[5])) % 360, 1 + max(0, [*symbol.units].index(part.section) if part.section in symbol.units else 0)
        ident = uid(cid)
        if symbol.kind == POWER:
            if not (name := ground["called"][part.id]):
                self.lost["power flags without a name"] += 1
                return []
            self.flags += 1
            ref, in_bom, on_board = f"#PWR{self.flags:03d}", False, True
            fields = {"Value": name, "Footprint": "", "Datasheet": "", "Description": ""}
        else:
            footprint = str(said.get("Footprint") or device.get("Footprint") or "")
            ref, in_bom = part.refdes, not switched_off(said, device, "Add into BOM")
            on_board = not switched_off(said, device, "Convert to PCB")
            fields = named_fields(self.project, said, device, self.title,
                                  self.footprint_name(footprint) if footprint in self.project.footprints else "")
            if unit == 1 or ref not in self.parts:  # KiCad's board goes by the first unit
                self.parts[ref] = Placed(ref, fields, in_bom, on_board, f"{page.path}/{ident}", page.name, page.file)

        shown = {"Reference": own.get("Designator"), "Value": own.get("Value")}
        if symbol.kind == POWER:
            shown = {"Value": own.get("Global Net Name") or own.get("Name")}
        elif not (said.get("Value") or device.get("Value")):
            shown["Value"] = own.get("Name")
        texts = []
        for key, value in [("Reference", ref), *fields.items()]:
            mark = shown[key] if key in shown else own.get(key)
            visible = bool(mark is not None and mark[7] is not None and (mark[6] or symbol.kind == POWER and key == "Value"))
            if not visible:
                hide = not (symbol.kind == POWER and key == "Value")
                texts.append(f"(property {quoted(key)} {quoted(value)} (at {num(at[0] / 10000)} {num(at[1] / 10000)} 0) {effects(1.27, hide=hide)})")
                continue
            p, size = ground["spot"](mark[7], mark[8]), look.size(mark[10])
            angle, across, up = upright(mark[9], *look.anchor(mark[10]))
            angle, across, up = _as_kept(turn, angle, across, up)
            texts.append(f"(property {quoted(key)} {quoted(value)} (at {num(p[0] / 10000)} {num(p[1] / 10000)} {angle}) {effects(size, across, up)})")
        numbers = [str((symbol.pin_attrs.get(str(r[1]), {}).get("NUMBER") or [""] * 5)[4] or "") for r in
                   symbol.units.get(part.section) or next(iter(symbol.units.values())) if r[0] == "PIN"]
        pins = " ".join(f"(pin {quoted(n)} (uuid {quoted(uid((cid, 'pin', i)))}))" for i, n in enumerate(numbers))
        return [f"(symbol (lib_id {quoted(f'{self.title}:{symbol.name}')}) (at {num(at[0] / 10000)} {num(at[1] / 10000)} {rotation})"
                f"{' (mirror y)' if row[6] else ''} (unit {unit}) (exclude_from_sim no) (in_bom {'yes' if in_bom else 'no'}) "
                f"(on_board {'yes' if on_board else 'no'}) (dnp no) (uuid {quoted(ident)})\n  " + "\n  ".join(texts) +
                f"\n  {pins}\n  (instances (project {quoted(self.title)} (path {quoted(page.path)} (reference {quoted(ref)}) (unit {unit})))))"]

    # ---- the files

    def files(self) -> dict[str, str]:
        found = {f"{p.file}.kicad_sch": p.text for p in self.pages}
        if len(self.pages) > 1:
            boxes, per_row = [], 4
            for i, page in enumerate(self.pages):
                x, y = 25.4 + 63.5 * (i % per_row), 25.4 + 38.1 * (i // per_row)
                boxes.append(f"(sheet (at {num(x)} {num(y)}) (size 50.8 25.4) (stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0)) "
                             f"(uuid {quoted(page.path.rpartition('/')[2])}) (property \"Sheetname\" {quoted(page.name)} (at {num(x)} {num(y - 0.7)} 0) "
                             f"{effects(1.27, 0, 2)}) (property \"Sheetfile\" {quoted(page.file + '.kicad_sch')} (at {num(x)} {num(y + 26)} 0) "
                             f"{effects(1.27, 0, 0)}) (instances (project {quoted(self.title)} (path {quoted('/' + self.root)} (page \"{i + 2}\")))))")
            paper = "A4" if len(self.pages) <= 16 else "A3" if len(self.pages) <= 24 else "A0"
            found[f"{self.title}.kicad_sch"] = "\n".join([
                f'(kicad_sch (version 20231120) (generator "makepcb") (generator_version "1.0") (uuid {quoted(self.root)}) (paper "{paper}")',
                f"(title_block (title {quoted(self.title)}))", "(lib_symbols)", *boxes, '(sheet_instances (path "/" (page "1")))', ")\n"])
        found[f"{self.title}.kicad_sym"] = '(kicad_symbol_lib (version 20231120) (generator "makepcb") (generator_version "1.0")\n ' + \
            "\n ".join(self.library[n] for n in sorted(self.library)) + ")\n"
        return found


def _between(ordered: list[Spot], a: Spot, b: Spot) -> list[Spot]:
    """Those of the points, sorted by x, that may lie on the run from a to b (a has the lesser x)."""
    from bisect import bisect_left
    low, high = sorted((a[1], b[1]))
    first = bisect_left(ordered, (a[0] - TOUCH, -math.inf))
    found = []
    for p in ordered[first:]:
        if p[0] > b[0] + TOUCH:
            break
        if low - TOUCH <= p[1] <= high + TOUCH:
            found.append(p)
    return found


def _nearest(p: Spot, a: Spot, b: Spot) -> Spot:
    """The point of a level or upright run nearest to p; an end of a slanted one."""
    if a[0] == b[0]:
        return a[0], min(max(p[1], a[1]), b[1])
    if a[1] == b[1]:
        return min(max(p[0], a[0]), b[0]), a[1]
    return min((a, b), key=lambda q: math.dist(p, q))


def _as_kept(turn: tuple[int, int, int, int], angle: int, across: int, up: int) -> tuple[int, int, int]:
    """KiCad turns and mirrors a field together with its symbol: what to write for a text to be seen as asked."""
    moved = lambda v: (turn[0] * v[0] + turn[1] * v[1], turn[2] * v[0] + turn[3] * v[1])  # noqa: E731
    axes = {0: ((1, 0), (0, 1)), 90: ((0, 1), (-1, 0))}
    along, over = axes[angle]
    for kept, (own_along, own_over) in axes.items():
        a, o = moved(own_along), moved(own_over)
        if a[0] * along[0] + a[1] * along[1]:
            return kept, across if a == along else 2 - across, up if o == over else 2 - up
    raise AssertionError("a quarter turn keeps the axes")
