"""Convert a KiCad project (board and schematic; the schematic saved by KiCad 6 or newer) into one EasyEDA Pro project.

  makepcb-kicad-easyeda board.kicad_pcb --out project.epro2 --editor "C:\\...\\easyeda-pro.exe"
  makepcb-kicad-easyeda board.kicad_pcb --out project.eprj2 --editor "C:\\...\\easyeda-pro.exe"

EasyEDA's own KiCad importer does the drawing; it runs from the editor's files under Node.js. Taken as it is it joins
every net that has a PWR_FLAG, makes a schematic of its own of every sub-sheet and loses keep-outs inside footprints.
So it is given copies of the files without those traps: each sheet of the hierarchy as a flat page. Then every wire
gets the name KiCad gives its net, and the project is read back and compared with the board and with KiCad's own
netlist before it is kept. For an .eprj2 the editor also imports it in a hidden window, pours the copper, runs its DRC
and gives its own netlist. The KiCad files are never written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import easyeda_editor, easyeda_pro, kicad_rules
from .board_gates import Layout, unrouted
from .board_reader import Board, Pad, Pour
from .diptrace_easyeda import GRID, MIL, VERSION, Unsupported, _json, _m, _objects, _off, _pins, _pins_off, fit_rule
from .easyeda_pro import MULTI
from .geom import Point, Shape, box_of, distance, point_segment_distance, polygon_area, segment_distance
from .kicad_board import _all, _one, read_board
from .native_readback import _TOKEN, parse
from .schematic_reader import Pin
from .xml_load import parse_xml, read_bytes

DUST = 0.005  # mm: the importer drops tracks shorter than about this
ESCAPED = {"{slash}": "/", "{backslash}": "\\", "{colon}": ":", "{lt}": "<", "{gt}": ">", "{bar}": "|", "{space}": " "}
KICAD_7 = 20221018  # a board of KiCad 7 or newer says this version or a later one
KEY = "makepcb-port-"  # what a port is called on its way through the importer
QUOTED = r'"((?:[^"\\]|\\.)*)"'


def plain(name: str) -> str:
    """A net's name as the netlist has it: files write some letters as words."""
    return re.sub(r"\{\w+\}", lambda m: ESCAPED.get(m[0], m[0]), name)


def _children(text: str) -> Iterator[tuple[str, int, int]]:
    """Name and place of each list directly inside the list `text` is."""
    depth = begin = 0
    for token in _TOKEN.finditer(text):
        if token[0] == "(":
            depth += 1
            if depth == 2:
                begin = token.start()
        elif token[0] == ")":
            depth -= 1
            if depth == 1:
                yield re.split(r"[\s()]", text[begin + 1:begin + 60], maxsplit=1)[0], begin, token.end()


@dataclass
class Page:
    """One sheet of the hierarchy as it is used in one place."""
    file: Path
    path: str  # "/root uuid/sheet uuid/..."
    name: str  # "/", "/power/"
    number: int = 0


@dataclass
class Source:
    board: Path
    root: Path
    pages: list[Page]
    pins: dict[tuple[str, str], str | None]  # KiCad's netlist
    classes: dict[str, list[str]]  # net class -> nets
    settings: dict[str, Any]
    unfitted: set[str]  # parts KiCad keeps out of the BOM or marks DNP
    absent: set[str]  # parts of the sheets KiCad keeps off the board
    sent: Board  # the board under the names and nets it goes over with
    joined: list[tuple[int, tuple[Point, ...], list[str]]]  # copper of footprints on their pads: layer, outline, nets
    joiners: set[str]  # the parts it is drawn in
    changed: Counter[str] = field(default_factory=Counter)


def _pages(root: Path) -> list[Page]:
    """Every use of every sheet reachable from the root, in the order of their page numbers."""
    found: list[Page] = []

    def visit(file: Path, path: str, name: str, number: int, above: tuple[Path, ...]) -> None:
        if file in above:
            raise Unsupported(f"sheet {file.name} holds itself")
        tree = parse(file.read_text(encoding="utf-8"))
        path = path or "/" + str(_one(tree, "uuid")[0])
        found.append(Page(file, path, name, number))
        for sheet in _all(tree, "sheet"):
            texts = {str(p[1]): str(p[2]) for p in _all(sheet, "property")}
            child = file.parent / (texts.get("Sheetfile") or texts.get("Sheet file") or "")
            label = texts.get("Sheetname") or texts.get("Sheet name") or child.stem
            if not child.is_file():
                raise ValueError(f"the sheet {label!r} of {file.name} needs {child}, which is not there")
            here = next((p for project in _one_node(sheet, "instances")[1:] for p in _all(project, "path") if p[1] == path), [])
            page = str((_one(here, "page") or [""])[0])
            visit(child.resolve(), f"{path}/{_one(sheet, 'uuid')[0]}", f"{name}{label}/",
                  int(page) if page.isdecimal() else sys.maxsize, (*above, file))

    visit(root.resolve(), "", "/", 0, ())
    return found[:1] + sorted(found[1:], key=lambda p: p.number)


def netlist(root: Path, kicad_cli: str) -> ET.Element:
    """KiCad's own netlist of a schematic."""
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "netlist.xml"
        show = easyeda_editor._windows if kicad_cli.lower().endswith(".exe") else str
        done = subprocess.run([kicad_cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", show(target), show(root)],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
        if done.returncode or not target.is_file():
            raise ValueError("KiCad did not export the netlist: " + (done.stderr or done.stdout).decode(errors="replace")[-600:])
        return parse_xml(read_bytes(target))


def renewed(board: Path, kicad_cli: str, work: Path) -> Path:
    """The board, or a copy that KiCad saved anew if the file is older than KiCad 7."""
    version = re.search(r"\(version (\d+)\)", board.read_text(encoding="utf-8")[:400])
    if version is None or int(version[1]) >= KICAD_7:
        return board
    fresh = work / board.name
    shutil.copyfile(board, fresh)
    show = easyeda_editor._windows if kicad_cli.lower().endswith(".exe") else str
    done = subprocess.run([kicad_cli, "pcb", "upgrade", show(fresh)], capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
    if done.returncode:
        raise ValueError("KiCad did not renew the board: " + (done.stderr or done.stdout).decode(errors="replace")[-600:])
    return fresh


def touching(board: Board) -> tuple[list[tuple[int, tuple[Point, ...], list[str]]], set[str]]:
    """The copper drawn in footprints on their own pads, as areas with the nets of those pads. EasyEDA wants a
    clearance between a footprint's copper and its pads, so it goes over as copper of the board."""
    drawn: dict[str, list[tuple[int, Shape]]] = defaultdict(list)
    for owner, layer, shape in board.stats["footprint_copper"]:
        drawn[owner].append((layer, shape))
    areas: list[tuple[int, tuple[Point, ...], list[str]]] = []
    parts = set()
    for owner, shapes in drawn.items():
        pads = [p for p in board.pads if p.part and p.owner == owner and p.net]
        nets = [{p.net or "" for p in pads if (p.layers is None or layer in p.layers) and distance(p.shape, shape) < 1e-3}
                for layer, shape in shapes]
        if not any(nets):
            continue
        parts.add(owner)
        near = [[j for j, (other, shape) in enumerate(shapes) if j != i and other == layer and distance(shape, mine) < 1e-3]
                for i, (layer, mine) in enumerate(shapes)]
        # what touches it carries the net on. Where two nets meet one piece bridges them, and its neighbours keep one
        # net each: EasyEDA calls two touching pieces of bridging copper an error
        waiting = [i for i, mine in enumerate(nets) if not mine]
        while reached := [i for i in waiting if any(nets[j] for j in near[i])]:
            i = max(reached, key=lambda i: len({n for j in near[i] if len(nets[j]) == 1 for n in nets[j]}))
            nets[i] = {n for j in near[i] if len(nets[j]) == 1 for n in nets[j]} or {min(n for j in near[i] for n in nets[j])}
            waiting.remove(i)
        for i, mine in enumerate(nets):
            if len(mine) == 1:
                nets[i] = mine | {n for j in near[i] if len(nets[j]) == 1 for n in nets[j]}
        for (layer, shape), mine in zip(shapes, nets):
            areas += [(layer, tuple(shape.points), sorted(mine))] if shape.filled else []
            areas += [(layer, _stroke(a, b, shape.radius), sorted(mine)) for a, b in shape.edges()] if shape.radius else []
    return areas, parts


def _stroke(a: Point, b: Point, r: float) -> tuple[Point, ...]:
    """The area a round pen of radius r covers from a to b."""
    turn = math.atan2(b[1] - a[1], b[0] - a[0])
    ends = ((at, start + math.pi * i / 12) for at, start in ((b, turn - math.pi / 2), (a, turn + math.pi / 2)) for i in range(13))
    return tuple((x + r * math.cos(t), y + r * math.sin(t)) for (x, y), t in ends)


def read_source(board: Path, kicad_cli: str, work: Path) -> Source:
    root = board.with_suffix(".kicad_sch")
    if not root.is_file():
        old = root.with_suffix(".sch")
        raise ValueError(f"no schematic beside the board: {root}" + (
            f"; {old.name} was saved by KiCad 5 or older: open it in KiCad and save it" if old.is_file() else ""))
    tree = netlist(root, kicad_cli)
    pins: dict[tuple[str, str], str | None] = {}
    classes: dict[str, list[str]] = defaultdict(list)
    for net in tree.findall("nets/net"):
        name, nodes = net.get("name") or "", net.findall("node")
        alone = name.startswith("unconnected-(")
        for node in nodes:
            pins[node.get("ref") or "", node.get("pin") or ""] = None if alone else name
        kind = next((c for c in (net.get("class") or "").split(",") if c != "Default"), "")
        if kind and not alone:
            classes[kind].append(name)
    if not pins:
        raise ValueError(f"KiCad finds no parts in {root.name}: open it with its board in KiCad and save it")
    project = board.with_suffix(".kicad_pro")
    settings = json.loads(project.read_text(encoding="utf-8")) if project.is_file() else {}
    fresh = renewed(board, kicad_cli, work)
    there = read_board(fresh)
    idle = unconnected(there)
    net = lambda name: None if not name or plain(name) in idle else plain(name)  # noqa: E731
    dust = [s for s in there.segments if s.length < DUST]
    drilled, milled = [], []  # the importer makes a hole of a round cut-out
    for ring in there.stats["cutouts"]:
        x0, y0, x1, y1 = box_of(ring)
        at, r = ((x0 + x1) / 2, (y0 + y1) / 2), (x1 - x0) / 2
        round_one = len(ring) > 8 and all(abs(math.dist(at, p) - r) < 1e-3 for p in ring)
        (drilled if round_one else milled).append((at, 2 * r, "cut-out") if round_one else ring)
    sent = replace(there, holes=there.holes + drilled, pads=[replace(p, net=net(p.net)) for p in there.pads],
                   segments=[replace(s, net=net(s.net) or "") for s in there.segments if s.length >= DUST],
                   pours=[replace(p, net=net(p.net)) for p in there.pours])
    joined, joiners = touching(sent)
    for i, (layer, ring, nets) in enumerate(joined):
        area = Shape(ring, filled=True)
        sent.pads.append(Pad("copper shape", f"joined {i}", nets[0] if len(nets) == 1 else None, frozenset({layer}), area,
                             area.centre(), copper=True))
    sent.diff_pairs = [(plus, minus, 0.0) for plus, minus in kicad_rules.pairs(
        {p.net for p in sent.pads if p.net} | {s.net for s in sent.segments if s.net})]
    sent.stats = {**there.stats, "cutouts": milled,
                  "footprint_copper": [c for c in there.stats["footprint_copper"] if c[0] not in joiners]}

    def marked(*marks: str) -> set[str]:
        return {comp.get("ref") or "" for comp in tree.findall("components/comp")
                if {p.get("name") for p in comp.findall("property")} & {*marks}}

    source = Source(fresh, root, _pages(root), pins, dict(classes), settings, marked("dnp", "exclude_from_bom"),
                    marked("exclude_from_board"), sent, joined, joiners)
    if drilled:
        source.changed["round cut-outs of the board, holes there"] = len(drilled)
    if dust:
        source.changed[f"tracks shorter than {DUST:g} mm, left out"] = len(dust)
    if joined:
        source.changed["areas of copper drawn in footprints on their pads, now on the board"] = len(joined)
    return source


# ---- the copies the importer is given

class Copies:
    """The flat pages and what each port name on them stands for."""

    def __init__(self, source: Source) -> None:
        self.source = source
        self.files: dict[str, str] = {}  # name in the archive -> text
        self.titles: dict[str, tuple[int, str, Page]] = {}  # stem -> order, title of the page
        self.ports: dict[tuple[str, str], str] = {}  # (path of the lower sheet, its label) -> key
        self.words: dict[str, str] = {}  # key -> label
        self.listed = {str(p[1]): p for p in _one(parse(source.root.read_text(encoding="utf-8")), "symbol_instances")}  # of KiCad 6
        self.files[source.board.name] = self.board_text()
        for i, page in enumerate(source.pages):
            stem = source.board.stem if not i else f"makepcb page {i}"
            self.titles[stem] = i + 1, page.name.strip("/") or source.root.stem, page
            self.files[stem + ".kicad_sch"] = self.page_text(page)

    def port(self, path: str, label: str) -> str:
        key = self.ports.setdefault((path, label), f"{KEY}{len(self.ports)}")
        self.words[key] = plain(label)
        return key

    def board_text(self) -> str:
        """Keep-outs of footprints stand on the board itself; a pad KiCad knows as unconnected has no net."""
        text = self.source.board.read_text(encoding="utf-8")
        edits: list[tuple[int, int, str]] = []
        moved: list[str] = []
        for name, a, b in _children(text):
            if name == "zone":
                edits.append((a, b, self.teardrop(self.keepout(text[a:b]))))
            if name != "footprint":
                continue
            inner = text[a:b]
            ref = re.search(rf'\((?:property "Reference"|fp_text reference) (?:{QUOTED}|([^\s()]+))', inner)
            joiner = ref is not None and (ref[1] or ref[2]) in self.source.joiners
            for what, c, d in _children(inner):
                piece = inner[c:d]
                if what == "zone":
                    # the part itself stands in its own keep-out, which KiCad does not count
                    moved.append(re.sub(r"\((footprints|pads) not_allowed\)", r"(\1 allowed)", self.keepout(piece)))
                    edits.append((a + c, a + d, ""))
                elif what.startswith("fp_") and re.search(r"\(layer\s+\"?Edge\.Cuts\b", piece):
                    moved.append(self.on_board(piece, inner))  # the importer leaves a board's edge in the footprint
                    edits.append((a + c, a + d, ""))
                elif joiner and what.startswith("fp_") and re.search(r"\(layers?\s[^)]*\.Cu\b", piece):
                    edits.append((a + c, a + d, ""))
                elif what == "pad" and re.match(r"\(pad\s+\S+\s+np_thru_hole\b", piece) and not re.search(r"\(layers\s[^)]*\.Cu\b", piece):
                    edits.append((a + c, a + d, piece.replace("(layers ", '(layers "*.Cu" ', 1)))  # or the importer drops the hole
        if inside := sum("(keepout" in m for m in moved):
            self.source.changed["keep-outs inside footprints, now on the board: they stop tracks, vias and pours, not parts"] = inside
        end, cursor, kept = text.rstrip().rindex(")"), 0, []
        for a, b, piece in edits:
            kept += [text[cursor:a], piece]
            cursor = b
        text = "".join([*kept, text[cursor:end], *(f"\n{z}" for z in moved), "\n)\n"])
        idle = unconnected(read_board(self.source.board))
        text = re.sub(rf"\(net (?:\d+ )?{QUOTED}\)", lambda m: "" if plain(m[1]) in idle else m[0], text)
        return re.sub(r"\{slash\}", "/", text)

    @staticmethod
    def on_board(figure: str, footprint: str) -> str:
        """A figure of a footprint as one of the board, where the footprint has it."""
        x, y, *turned = _one(parse(re.search(r"\(at [^)]*\)", footprint)[0].join(("(f ", ")"))), "at")  # type: ignore[index]
        turn = math.radians(turned[0] if turned else 0.0)

        def place(m: re.Match[str]) -> str:
            a, b = float(m[2]), float(m[3])
            return f"({m[1]} {x + a * math.cos(turn) + b * math.sin(turn):.6f} {y - a * math.sin(turn) + b * math.cos(turn):.6f})"

        return re.sub(r"\((start|mid|end|center|xy) (\S+) ([^\s)]+)\)", place, figure.replace("(fp_", "(gr_", 1))

    @staticmethod
    def teardrop(zone: str) -> str:
        """A teardrop as KiCad poured it: the importer makes copper of its outline, which may come too near to others."""
        parts = {name: zone[a:b] for name, a, b in _children(zone)}
        if zone.count("(filled_polygon") != 1 or "(teardrop" not in parts.get("attr", ""):
            return zone
        points = re.search(r"\(pts\b.*\)(?=\s*\)$)", parts["filled_polygon"], re.S)
        return zone.replace(parts["polygon"], f"(polygon {points[0]})") if points else zone

    @staticmethod
    def keepout(zone: str) -> str:
        """A keep-out on its copper layers alone: the importer lays it on the top copper once more for every other one."""
        return re.sub(r"\(layers\s([^)]*)\)", lambda m: "(layers " + " ".join(f'"{n}"' for n in re.findall(r'[^\s"]+\.Cu\b', m[1])) + ")", zone, count=1) \
            if "(keepout" in zone and re.search(r"\(layers\s[^)]*\.Cu\b", zone) else zone

    def page_text(self, page: Page) -> str:
        text = page.file.read_text(encoding="utf-8")
        space, below = uuid.uuid5(uuid.NAMESPACE_OID, page.path), page.path.count("/") > 1
        renew = (lambda old: str(uuid.uuid5(space, old))) if below else (lambda old: old)
        own = renew(str(_one(parse(text), "uuid")[0]))
        out, cursor, marks = [], 0, set()

        def put(a: int, b: int, piece: str) -> None:
            nonlocal cursor
            out.extend((text[cursor:a], piece))
            cursor = b

        for name, a, b in _children(text):
            piece = text[a:b]
            if name == "lib_symbols":  # a power symbol without a power input is an ERC mark: it names no net
                symbols = list(_all(parse(piece), "symbol"))
                marks = {str(s[1]) for s in symbols if list(_all(s, "power")) and "power_in" not in
                         {p[1] for unit in _all(s, "symbol") for p in _all(unit, "pin")}}
                # an old power symbol is one by its designator alone
                for s in symbols:
                    if not list(_all(s, "power")) and any(p[1] == "Reference" and str(p[2]).startswith("#") for p in _all(s, "property")):
                        old = f'(symbol "{s[1]}"'
                        piece = piece.replace(old, old + " (power)", 1)
                put(a, b, piece)
            elif name == "symbol":
                node = parse(piece)
                if str((_one(node, "lib_name") or _one(node, "lib_id"))[0]) in marks:
                    put(a, b, "")
                    self.source.changed["ERC marks (PWR_FLAG) left out: EasyEDA takes them for one net"] += 1
                    continue
                put(a, b, self.symbol(piece, node, page, own))
            elif name in ("hierarchical_label", "sheet"):
                put(a, b, self.label(piece, page.path) if name == "hierarchical_label" else self.box(piece, page))
            elif name in ("sheet_instances", "symbol_instances"):
                put(a, b, "")
        out.append(text[cursor:])
        return re.sub(r'(\(uuid )"?([0-9a-fA-F-]{36})"?', lambda m: f'{m[1]}"{renew(m[2])}"', "".join(out)) \
            if below else "".join(out)

    def symbol(self, piece: str, node: list[Any], page: Page, own: str) -> str:
        """The symbol with the one designator and unit it has on this page."""
        here = next((p for project in _one_node(node, "instances")[1:] for p in _all(project, "path") if p[1] == page.path), None) \
            or self.listed.get(f"/{page.path.partition('/')[2].partition('/')[2]}/{_one(node, 'uuid')[0]}".replace("//", "/"))
        if here is None:
            raise Unsupported(f"a {_one(node, 'lib_id')[0]} of {page.file.name} has no designator for the sheet {page.name}")
        ref, unit = str(_one(here, "reference")[0]), int((_one(here, "unit") or [1])[0])
        said = json.dumps(ref, ensure_ascii=False)
        a, b = next(((a, b) for what, a, b in _children(piece) if what == "instances"), (len(piece) - 1, len(piece) - 1))
        piece = f'{piece[:a]}(instances (project "makepcb" (path "/{own}" (reference {said}) (unit {unit})))){piece[b:]}'
        piece = re.sub(rf'(\(property "Reference" ){QUOTED}', lambda m: m[1] + said, piece, count=1)
        return re.sub(r"\(unit \d+\)", f"(unit {unit})", piece, count=1)

    def label(self, piece: str, path: str) -> str:
        """A sheet's port as a global label under a name of its own; a bus's as plain text."""
        name = re.match(rf"\(hierarchical_label\s+{QUOTED}", piece)
        if name is None:
            raise Unsupported("a hierarchical label without a name")
        if re.search(r"\[\d+\.\.\d+\]|\{.*\}", re.sub(r"~\{([^}]*)\}", r"\1", plain(name[1]))):  # ~{X} is X with a bar
            return re.sub(r"\(shape \w+\)", "", piece.replace("hierarchical_label", "text", 1))
        return f'(global_label "{self.port(path, name[1])}"' + piece[name.end():]

    def box(self, piece: str, page: Page) -> str:
        """A sheet symbol as a drawn box with its name; its pins as labels, one with the ports of the page below."""
        node = parse(piece)
        (x, y), (w, h) = _one(node, "at")[:2], _one(node, "size")
        texts = {str(p[1]): str(p[2]) for p in _all(node, "property")}
        ident = str(_one(node, "uuid")[0])
        new = lambda what: uuid.uuid5(uuid.UUID(ident), what)  # noqa: E731
        name = json.dumps(texts.get("Sheetname") or texts.get("Sheet name") or "", ensure_ascii=False)
        font = "(effects (font (size 1.27 1.27)) (justify left bottom))"
        made = [f'(rectangle (start {x:g} {y:g}) (end {x + w:g} {y + h:g}) (stroke (width 0) (type solid)) (fill (type none)) '
                f'(uuid "{new("box")}"))', f'(text {name} (at {x:g} {y - .8:g} 0) {font} (uuid "{new("name")}"))']
        for what, a, b in _children(piece):
            if what == "pin":
                pin = piece[a:b]
                head = re.match(rf"\(pin\s+{QUOTED}\s+(\w+)", pin)
                if head is None:
                    raise Unsupported(f"a pin of the sheet {name} without a name")
                # the name of a sheet's pin reads into the sheet, a label's away from its place: half a turn apart
                turned = re.sub(r"\(at (\S+) (\S+) (\d+)\)", lambda m: f"(at {m[1]} {m[2]} {(int(m[3]) + 180) % 360})",
                                pin[head.end():], count=1)
                made.append(self.label(f'(hierarchical_label "{head[1]}" (shape {head[2]})' + turned, f"{page.path}/{ident}"))
        return "\n".join(made)


def _one_node(node: list[Any], name: str) -> list[Any]:
    return next(_all(node, name), [name])


def unconnected(board: Board) -> set[str]:
    """Nets KiCad made up for unconnected pads, where no other copper is on them."""
    copper = {s.net for s in board.segments} | {p.net for p in board.pads if not p.part} | {p.net for p in board.pours}
    return {plain(p.net) for p in board.pads if p.net and p.net.startswith("unconnected-(") and p.net not in copper}


# ---- the importer and what it made

def _local(program: str) -> str:
    """A Windows path given inside WSL as WSL names it."""
    if os.name == "nt" or not re.match(r"[A-Za-z]:[\\/]", program):
        return program
    return subprocess.run(["wslpath", "-u", program], capture_output=True, text=True, check=True).stdout.strip()


def _importer(editor: str) -> Path:
    found = sorted(Path(editor).parent.glob("resources/app/assets/chameleon/*/js/convert-node-server.js"))
    if not found:
        raise ValueError(f"no KiCad importer beside {editor}: EasyEDA Pro 4 keeps it in resources/app/assets/chameleon")
    return found[-1]


def run_importer(editor: str, copies: Copies, work: Path) -> str:
    """The importer's stream of records for the copies."""
    node = shutil.which("node")
    if not node:
        raise ValueError("EasyEDA's KiCad importer runs under Node.js: install it and put `node` on PATH")
    archive = work / "copy.zip"
    files = dict(copies.files)
    project = copies.source.root.with_suffix(".kicad_pro")
    if project.is_file():
        files[project.name] = project.read_text(encoding="utf-8")
    with zipfile.ZipFile(archive, "w") as z:
        for name, text in files.items():
            # the importer misreads a file so small that Node.js keeps it in a buffer shared with others: 64 KB of blanks
            z.writestr(name, text + " " * 65536)
    params = work / "params.json"
    params.write_text(json.dumps({
        "decodingOptions": {"decodingType": "kicad", "decodingFilePath": str(archive), "decoderOptions": {}},
        "encodingOptions": {"encodingType": "easyeda-pro-2", "savingDirPath": str(work), "savingFileName": "made.epro2",
                            "encoderOptions": {"useDefaultStyle": True, "viaSolderExpansion": "cover", "associate3D": True}}}),
        encoding="utf-8")
    done = subprocess.run([node, str(_importer(editor)), "--cmd", "conversion", "--params-path", str(params)], cwd=work,
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=600)
    made = work / "made.epro2"
    if not made.is_file():
        raise ValueError("EasyEDA's importer made no project: " + (done.stderr + done.stdout).decode(errors="replace")[-600:])
    with zipfile.ZipFile(made) as z:
        return z.read(next(n for n in z.namelist() if n.endswith(".epru"))).decode("utf-8")


Record = list[Any]  # [head, fields]


def _records(stream: str) -> list[Record]:
    found = []
    for line in stream.split("\n"):
        if line.startswith("{"):
            head, end = json.JSONDecoder().raw_decode(line)
            found.append([head, json.loads(line[end + 2:].rstrip("\r").rstrip("|") or "null")])
    return found


def _text(records: list[Record]) -> str:
    return "\n".join(f"{_json(head)}||{_json(fields)}|" for head, fields in records) + "\n"


def _pack(path: Path, title: str, stream: str) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("project2.json", json.dumps({"title": title, "cbb_project": False, "editorVersion": VERSION,
                                                      "introduction": "", "description": "", "custom_tags": ""}))
        archive.writestr(title + ".epru", stream)


def channel(page: int, nth: int) -> str:
    """The Channel ID of a part whose section 1 is the nth component of a page: on loading, the editor numbers the
    components of each page anew. A board part with another one is a netlist error in its DRC."""
    return f"${page}ie{nth}"


def _net_mark(wire: str, name: str, at: Point, order: int, shown: bool) -> Record:
    return [{"type": "ATTR", "ticket": 1, "id": f"makepcb{order}n"}, {
        "partId": "", "groupId": "", "locked": False, "zIndex": order, "parentId": wire, "key": "NET", "value": name,
        "keyVisible": False, "valueVisible": shown, "x": at[0], "y": at[1], "rotation": 0, "color": None, "fillColor": None,
        "fontFamily": None, "fontSize": 5, "strikeout": False, "underline": False, "italic": False, "fontWeight": False,
        "align": "LEFT_BOTTOM"}]


class Mended:
    """The importer's records with one schematic, KiCad's net names and the board's rules."""

    def __init__(self, stream: str, copies: Copies, title: str, work: Path) -> None:
        self.copies, self.source, self.title, self.work = copies, copies.source, title, work
        self.docs: list[tuple[str, str, list[Record]]] = []  # type, id, records
        for record in _records(stream):
            if record[0]["type"] == "DOCHEAD":
                self.docs.append((record[1]["docType"], record[1]["uuid"], []))
            self.docs[-1][2].append(record)
        self.one_schematic()
        self.name_nets()
        self.hide()
        self.link_parts()
        self.lay_joined()
        self.rules()

    def of(self, kind: str) -> list[tuple[str, list[Record]]]:
        return [(ident, records) for k, ident, records in self.docs if k == kind]

    @staticmethod
    def meta(records: list[Record]) -> dict[str, Any]:
        return next(f for h, f in records if h["type"] == "META")

    @staticmethod
    def attrs(records: list[Record]) -> dict[str, dict[str, dict[str, Any]]]:
        """Component or wire id -> key -> the fields of that attribute."""
        found: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for head, fields in records:
            if head["type"] == "ATTR":
                found[fields["parentId"]][fields["key"]] = fields
        return found

    def one_schematic(self) -> None:
        if len(self.of("PCB")) != 1:
            raise ValueError(f"EasyEDA's importer made {len(self.of('PCB'))} boards")
        pcb = self.meta(self.of("PCB")[0][1])
        home = next((i for i, r in self.of("SCH") if self.meta(r)["board"] == pcb["board"]), None)
        pages = {self.meta(r)["title"]: r for _, r in self.of("SCH_PAGE")}
        if home is None or pages.keys() != self.copies.titles.keys():
            raise ValueError(f"EasyEDA's importer made the pages {sorted(pages)} of {sorted(self.copies.titles)}")
        for stem, records in pages.items():
            order, name, page = self.copies.titles[stem]
            self.meta(records).update(schematic=home, zIndex=order, title=name)
            for head, fields in records:  # the title block names the copy
                if head["type"] == "ATTR" and fields["key"] in ("File", "Sheet"):
                    fields["value"] = page.file.name if fields["key"] == "File" else page.name
        pcb["title"] = self.title
        self.docs = [d for d in self.docs if not (d[0] == "INSTANCE" or d[0] == "SCH" and d[1] != home
                                                  or d[0] == "BOARD" and d[1] != pcb["board"])]
        for kind in ("BOARD", "SCH"):
            self.meta(self.of(kind)[0][1])["title"] = self.title if kind == "BOARD" else "Schematic"

    def name_nets(self) -> None:
        """What is drawn as one net gets the name KiCad gives it, on its wires, flags and ports."""
        kinds = {i: self.meta(r).get("docType") for i, r in self.of("SYMBOL")}
        pages = {self.meta(r)["zIndex"]: (r, self.attrs(r)) for _, r in self.of("SCH_PAGE")}
        flags = {(z, h["id"]) for z, (records, attrs) in pages.items() for h, _ in records
                 if h["type"] == "COMPONENT" and kinds.get(attrs[h["id"]].get("Symbol", {}).get("value")) in (18, 19)}
        # read once without any name: what is one net then is so by its drawing alone
        bare = [(k, i, [[h, dict(f, title=str(f["zIndex"])) if k == "SCH_PAGE" and h["type"] == "META" else f] for h, f in records
                        if not (k == "SCH_PAGE" and h["type"] == "ATTR" and (
                            f["key"] == "NET" or (self.meta(records)["zIndex"], f["parentId"]) in flags
                            and f["key"] in ("Name", "Global Net Name", "Designator")))]) for k, i, records in self.docs]
        probe = self.work / "probe.epro2"
        _pack(probe, "probe", _text([r for _, _, records in bare for r in records]))
        drawn = easyeda_pro.read_schematic(probe)
        page_of = {sheet: int(s.name) for sheet, s in drawn.sheets.items()}

        groups: list[tuple[set[str], set[Any], list[dict[str, Any]], tuple[int, str] | None, list[Pin]]] = []
        for net in drawn.nets:
            names, keys, marks = set(), set(), []
            wires = [(page_of[sheet], ident) for sheet, ident in drawn.stats["wire_records"][net.name]]
            for z, ident in wires:
                if mark := pages[z][1][ident].get("NET"):
                    keys.add((z, mark["value"]))
                    marks.append(mark)
            for part, index in net.pins:
                p = drawn.parts[part]
                if p.port:
                    mine = pages[page_of[p.sheet]][1][p.refdes]
                    marks += [mine[k] for k in ("Name", "Global Net Name") if k in mine]
                    keys.add(mine["Name"]["value"])
                elif name := self.source.pins.get((p.refdes, p.pins[index].number)):
                    names.add(name)
            groups.append((names, keys, marks, min(wires, default=None), [drawn.parts[p].pins[i] for p, i in net.pins]))
        known: dict[Any, str] = {}
        for _ in groups:  # a drawn net without pins is named by what it is joined to by name, page after page
            before = len(known)
            for names, keys, *_ in groups:
                names |= {known[k] for k in keys if k in known}
                if len(names) > 1:
                    raise ValueError(f"EasyEDA's importer drew these nets as one: {', '.join(sorted(names))}")
                known.update(dict.fromkeys(keys, *names) if names else {})
            if len(known) == before:
                break
        bare_pins: list[tuple[str, Pin]] = []
        for names, _, marks, wire, tips in groups:
            name = next(iter(names), None)
            if not name and not marks and wire and len(tips) == 1:
                name = self.name_alone(tips[0])
            for mark in marks:
                mark["value"] = name or self.copies.words.get(mark["value"], plain(str(mark["value"])))
            if name and not marks and wire:
                records, _ = pages[wire[0]]
                at = next(f for h, f in records if h["type"] == "LINE" and f["lineGroup"] == wire[1])
                records.append(_net_mark(wire[1], name, (at["startX"], at["startY"]), len(records), False))
            elif name and not marks:
                bare_pins.append((name, tips[0]))
        for part in drawn.parts.values():
            for pin in part.pins if not part.port else ():
                name = self.source.pins.get((part.refdes, pin.number))
                if name and pin.net is None:  # KiCad joins a hidden supply pin by its name alone
                    bare_pins.append((name, pin))
        for name, pin in bare_pins:
            self.stub(pages[page_of[pin.part.sheet]][0], [q for p in drawn.parts.values() if p.sheet == pin.part.sheet
                                                          for q in p.pins], pin, name)
        if bare_pins:
            self.source.changed["pins KiCad joins by name without a wire: each has a short wire with that name"] = len(bare_pins)

    def name_alone(self, pin: Pin) -> str:
        """A pin with a wire to nowhere has a net to EasyEDA, which must be the pad's too: named after the pin."""
        ref, number = pin.part.refdes, pin.number
        name = f"{ref}_{number}"
        self.source.pins[ref, number] = name
        self.source.sent.pads[:] = [replace(p, net=name) if p.part and (p.owner, p.number) == (ref, number) else p
                                    for p in self.source.sent.pads]
        (_, board), = self.of("PCB")
        places = {i for i, a in self.attrs(board).items() if a.get("Designator", {}).get("value") == ref}
        for head, fields in board:
            if head["type"] == "PAD_NET" and json.loads(head["id"])[1] in places and json.loads(head["id"])[2] == number:
                fields["padNet"] = name
        key = "wires that lead nowhere: the net is named after its pin"
        self.source.changed[key] = self.source.changed.get(key, 0) + 1
        return name

    def stub(self, records: list[Record], pins: list[Pin], pin: Pin, name: str) -> None:
        """A short named wire at the pin, where it touches nothing else."""
        runs = [((f["startX"], f["startY"]), (f["endX"], f["endY"])) for h, f in records if h["type"] == "LINE"]
        spot = lambda q: (round(q.tip[0] / GRID, 3), round(-q.tip[1] / GRID, 3))  # noqa: E731
        (x, y), (bx, by) = spot(pin), (pin.base[0] / GRID, -pin.base[1] / GRID)
        away = math.atan2(y - by, x - bx) if math.dist((x, y), (bx, by)) > 1e-6 else 0.0
        for length, turn in ((n, t) for n in (10, 5, 3) for t in (0, 90, -90, 180)):
            end = (round(x + length * math.cos(away + math.radians(turn)), 3), round(y + length * math.sin(away + math.radians(turn)), 3))
            if all(segment_distance((x, y), end, *run) > 0.5 for run in runs) and \
                    all(point_segment_distance(spot(q), (x, y), end) > 0.5 for q in pins if spot(q) != (x, y)):
                break
        else:
            raise Unsupported(f"no room beside {pin.part.refdes}.{pin.number} for a wire that names its net {name}")
        ident = f"makepcb{len(records)}"
        base = {"partId": "", "groupId": "", "locked": False, "zIndex": len(records)}
        records.append([{"type": "WIRE", "ticket": 1, "id": ident}, base])
        records.append([{"type": "LINE", "ticket": 1, "id": ident + "l"}, {
            "lineGroup": ident, "startX": x, "startY": y, "endX": end[0], "endY": end[1], "strokeColor": None, "strokeWidth": 1,
            "strokeStyle": "SOLID", "fillColor": None, "fillStyle": "NONE"}])
        records.append(_net_mark(ident, name, (x, y), len(records), True))

    def link_parts(self) -> None:
        """A part's sections on the sheets carry the Unique ID, device, footprint and name of the part on the board, as
        after EasyEDA's own update; the importer leaves the footprints of many out, and puts every part into the BOM.
        Whatever attribute one side has and the other lacks is a netlist error to the editor's DRC."""
        (_, board), = self.of("PCB")
        places = {h["id"]: f for h, f in board if h["type"] == "COMPONENT"}
        there = {a["Designator"]["value"]: (places[i]["attrs"].get("Unique ID"), a) for i, a in self.attrs(board).items()
                 if i in places and "Designator" in a}
        pages = sorted((records for _, records in self.of("SCH_PAGE")), key=lambda r: self.meta(r)["zIndex"])
        sides: dict[str, list[tuple[list[Record], str, dict[str, dict[str, Any]]]]] = defaultdict(list)  # its records
        channels: dict[str, tuple[str, str]] = {}  # the least section and its place
        for records in [*pages, board]:
            attrs, nth = self.attrs(records), 0
            for head, fields in records:
                if head["type"] != "COMPONENT":
                    continue
                nth += 1
                mine = attrs.get(head["id"], {})
                ref = mine["Designator"]["value"] if "Designator" in mine else ""
                if not ref or ref.startswith("#"):
                    continue
                sides[ref].append((records, head["id"], mine))
                if records is board:
                    continue
                section = (str(fields.get("partId") or "").zfill(4), channel(self.meta(records)["zIndex"], nth))
                channels[ref] = min(channels.get(ref, section), section)
                if ref in there and there[ref][0]:
                    fields["attrs"]["Unique ID"] = there[ref][0]
        pinned = {ref for ref, _ in self.source.pins}
        lacked: dict[str, set[str]] = defaultdict(set)  # symbol -> what some part of it has not, and would get from it
        library = {ident: {f["key"] for h, f in records if h["type"] == "ATTR"} for ident, records in self.of("SYMBOL")}
        for ref, mine in sides.items():
            known, facts = there.get(ref, (None, {}))
            both = {key: f["value"] for _, _, attrs in reversed(mine) for key, f in attrs.items()}
            fixed = {key: facts[key]["value"] for key in ("Device", "Footprint", "Name") if key in facts}
            if known:
                fixed["Unique ID"] = known
            if ref in self.source.unfitted:
                fixed["Add into BOM"] = "no"
            # on one side alone, and KiCad wants it so; a symbol without pins, such as a logo, is no part to the editor
            if ref not in channels or ref in self.source.absent or ref not in pinned:
                fixed["Convert to PCB"] = "no"
            for records, ident, attrs in mine:
                wanted = {**{key: v for key, v in both.items() if key not in attrs and key not in ("Symbol", "Channel ID")}, **fixed}
                if records is board and ref in channels:
                    wanted["Channel ID"] = channels[ref][1]
                    if len(mine) > 2:
                        wanted.setdefault("Multi-Part Group", "")
                if records is not board and "Symbol" in attrs:
                    symbol = attrs["Symbol"]["value"]
                    lacked[symbol] |= {key for key in library.get(symbol, ()) if not key.startswith("Pin ")} - attrs.keys() - wanted.keys()
                for key, value in wanted.items():
                    if key in attrs:
                        attrs[key]["value"] = value
                    else:
                        records.append([{"type": "ATTR", "ticket": 1, "id": f"{ident}{key.replace(' ', '')}"}, {
                            **attrs["Designator"], "key": key, "value": value, "keyVisible": False, "valueVisible": False}])
        for ident, records in self.of("SYMBOL"):
            records[:] = [r for r in records if not (r[0]["type"] == "ATTR" and r[1]["key"] in lacked[ident])]

    def hide(self) -> None:
        """The numbers of power symbols, which KiCad does not show and the importer does. The library's search words go:
        the board has none, and the editor's DRC compares them."""
        for _, _, records in self.docs:
            records[:] = [r for r in records if not (r[0]["type"] == "ATTR" and str(r[1]["key"]).startswith("ki_"))]
        for _, records in [*self.of("SYMBOL"), *self.of("SCH_PAGE")]:
            for head, fields in records:
                if head["type"] == "ATTR" and fields["key"] == "Designator" and str(fields["value"]).startswith("#"):
                    fields["valueVisible"] = False

    def lay_joined(self) -> None:
        """The copper that joins pads of one part. EasyEDA's name for copper of several nets is bridging copper."""
        (_, records), = self.of("PCB")
        ids = {layer: 2 if layer == self.source.sent.layers[-1] else 14 + layer if layer else 1 for layer in self.source.sent.layers}
        for i, (layer, ring, nets) in enumerate(self.source.joined):
            points = [(_m(x), _m(y)) for x, y in ring]
            records.append([{"type": "FILL", "ticket": 1, "id": f"makepcbjoin{i}"}, {
                "partitionId": None, "groupId": "", "netName": nets[0] if len(nets) == 1 else "", "layerId": ids[layer], "width": 0.2,
                "fillStyle": "SOLID", "path": [[*points[0], "L", *(v for p in [*points[1:], points[0]] for v in p)]], "locked": False,
                "zIndex": len(records), "isBridgingCopper": len(nets) > 1, "networkList": nets if len(nets) > 1 else [],
                "refs": None, "specialColor": None}])

    def rules(self) -> None:
        """KiCad's clearances, widths, vias, net classes, pairs and custom rules: the importer leaves EasyEDA's defaults."""
        b, limits = self.source.sent, ((self.source.settings.get("board") or {}).get("design_settings") or {}).get("rules") or {}
        kinds = {c["name"]: c for c in (self.source.settings.get("net_settings") or {}).get("classes") or []}
        usual, floor = kinds.get("Default") or {}, float(limits.get("min_clearance") or 0.0)
        safe = max(float(usual.get("clearance") or 0.2), floor)
        around: Counter[float] = Counter()  # EasyEDA has one gap for all pours: the largest planes set it
        for p in b.pours:
            around[max(p.clearance or 0.0, safe)] += polygon_area(p.outline)
        pour = around.most_common(1)[0][0] if around else safe
        if len(around) > 1:
            self.source.changed[f"pours keep {', '.join(f'{v:g}' for v in sorted(around))} mm: all pour by {pour:g} mm"] += 1
        edge = limits.get("min_copper_edge_clearance")

        def spacing(context: dict[str, Any], gap: float) -> None:
            fit_rule("SAFE", context, b, gap, max(pour, gap), float(edge or max(pour, gap)))
            if edge is not None:  # one for all copper, may be 0
                rows = context["safeSpacing"][0]["content"]
                for i in kicad_rules.EDGES:
                    rows[i][:7] = [_m(float(edge))] * 7

        (_, records), = self.of("PCB")
        base: dict[str, dict[str, Any]] = {}
        for head, fields in records:
            if head["type"] == "RULE":
                rule, context = json.loads(head["id"])[1], fields["ruleContext"]
                base[rule] = fields
                if rule == "SAFE":
                    spacing(context, safe)
                    continue
                fit_rule(rule, context, b, safe, pour, 0.0)
                if rule == "TRACK":
                    context["track"]["content"][0]["stroDef"] = _m(float(usual.get("track_width") or 0.25))
                elif rule == "OTHER":  # KiCad has no rule of its own from a hole's pad to an SMD pad
                    context.update(thru2SmdClearance=0, holeClearance=_m(float(limits.get("min_hole_to_hole") or 0.25)))
        tables = kicad_rules.Tables(base, safe, spacing)
        for name in self.source.classes:
            tables.net_class(name, {**usual, **{k: v for k, v in (kinds.get(name) or {}).items() if v is not None}}, floor)
        named = kicad_rules.titles([(plus, minus) for plus, minus, _ in b.diff_pairs])
        kind = {net: ("NET_CLASS", name) for name, nets in self.source.classes.items() for net in nets}
        scope_of = {title: kind.get(plus, kicad_rules.ALL) for title, (plus, _) in named.items()}
        for scope in sorted({*scope_of.values()}):
            nets = {n for title, two in named.items() if scope_of[title] == scope for n in two}
            mine = {k: v for k, v in (kinds.get(scope[1]) or {}).items() if v is not None}
            tables.pair(scope, {**usual, **mine}, floor, min((s.width for s in b.segments if s.net in nets), default=None))
        custom = self.source.root.with_suffix(".kicad_dru")
        for one in kicad_rules.custom(custom.read_text(encoding="utf-8")) if custom.is_file() else ():
            tables.take(one, {*scope_of.values()}, {*kind.values(), *(("NET", s.net) for s in b.segments)})
        self.lost, self.source.changed = tables.lost, self.source.changed + tables.wider
        records += tables.records(self.source.classes, named, scope_of)
        # the importer mixes up which pour goes first where one zone lies on many layers
        pours = [f for h, f in records if h["type"] == "POUR"]
        ranks = {f["zIndex"]: (-self.kicad_pour(f).priority, polygon_area(self.kicad_pour(f).outline)) for f in pours}
        for i, f in enumerate(sorted(pours, key=lambda f: ranks[f["zIndex"]])):
            f["order"] = i + 1
        for head, fields in records:
            if head["type"] == "FILL" and fields["layerId"] == MULTI:
                fields["netName"] = ""  # a cut-out: the importer writes a scrap of KiCad's record here
        for head, fields in records:  # a via from the top to the bottom is no blind one, whatever its file calls it
            if head["type"] == "VIA" and fields["viaType"] == "BLIND" and fields.get("ruleName") == "F.Cu-B.Cu":
                fields.update(viaType="NORMAL", ruleName=None)
        (_, schematic), = self.of("SCH")
        for name, nets in self.source.classes.items():
            schematic.append([{"type": "NET_CLASS", "ticket": 1, "id": _json(["NET_CLASS", name])}, {"nets": nets}])

    def kicad_pour(self, record: dict[str, Any]) -> Pour:
        """The KiCad zone a poured area came from: of its net, the one whose box is nearest."""
        box = box_of([(x * MIL, y * MIL) for x, y in easyeda_pro._path(record["path"][0])[0]])
        same = [p for p in self.source.sent.pours if (p.net or "") == (record["netName"] or "")]
        if not same:
            raise ValueError(f"EasyEDA's importer made a pour of {record['netName']!r}, which KiCad does not have")
        return min(same, key=lambda p: max(abs(a - b) for a, b in zip(box, box_of(p.outline))))

    def stream(self) -> str:
        return _text([r for _, _, records in self.docs for r in records])


# ---- the comparison and the command

def compare(source: Source, project: Path) -> tuple[list[str], dict[str, int]]:
    """Differences between KiCad's files and `project` as makePCB reads each, and how much was compared."""
    there = easyeda_pro.read_board(project)
    there = replace(there, segments=[s for s in there.segments if s.length >= DUST])
    # a keep-out on all layers comes back as one on each
    here, there = (replace(b, keepouts=[(frozenset(b.layers) if on is None else on, area) for on, area in b.keepouts])
                   for b in (source.sent, there))
    ours, theirs = _objects(here), _objects(there)
    for objects, board in ((ours, here), (theirs, there)):
        objects["cut-outs"] = [((), box_of(ring)) for ring in board.stats["cutouts"]]
        objects["copper in footprints"] = [((owner, layer), shape.box) for owner, layer, shape in board.stats["footprint_copper"]]
    off = [line for what in ours for line in _off(ours[what], theirs[what], what)]
    off += _pins_off(source.pins, _pins(easyeda_pro.read_schematic(project)), "sheets")
    return off, {"pins": len(source.pins), **{k: len(v) for k, v in ours.items() if v}}


def disagreements(source: Source) -> list[str]:
    """Where KiCad's own sheets and board differ: both are carried over as they are."""
    pads = {(p.owner, p.number): p.net for p in source.sent.pads if p.part and p.number}
    parts = {ref for ref, _ in source.pins}
    return [f"{r}.{n}: {net} on the sheet, {pads[r, n]} on the board" for (r, n), net in source.pins.items()
            if (r, n) in pads and net != pads[r, n]] + \
        [f"{r}.{n}: {net} on the board, no such pin on the sheet" for (r, n), net in pads.items()
         if net and (r, n) not in source.pins and r in parts] + \
        [f"{r}: on the sheet, not on the board" for r in sorted(parts - {r for r, _ in pads} - source.absent)] + \
        [f"{r}: on the board, not on the sheet" for r in sorted({r for (r, _), net in pads.items() if net} - parts)]


def convert(board: Path, out: Path, editor: str, *, title: str | None = None, kicad_cli: str | None = None) -> dict[str, Any]:
    """Write the project at `out` and return the report. Raises ValueError and leaves `out` as it was when the
    project read back is not what KiCad's files hold."""
    if out.suffix.lower() not in (".epro2", ".eprj2"):
        raise ValueError("--out must end in .epro2 or .eprj2")
    title = title or out.stem
    if not re.fullmatch(r"[\w .()+-]+", title):
        raise ValueError(f"the title {title!r} is also a file's name: letters, digits, spaces and _.()+- only")
    editor = _local(editor)
    draft = out.with_name(f".{secrets.token_hex(6)}.epro2")
    made: Path | None = None
    try:
        with tempfile.TemporaryDirectory() as folder:
            source = read_source(board, _local(kicad_cli) if kicad_cli else _kicad(), Path(folder))
            copies = Copies(source)
            mended = Mended(run_importer(editor, copies, Path(folder)), copies, title, Path(folder))
        _pack(draft, title, mended.stream())
        off, counted = compare(source, draft)
        report: dict[str, Any] = {"written": str(out), "compared": counted}
        if not off and out.suffix.lower() == ".eprj2":
            wanted = {".".join(k): v for k, v in source.pins.items() if v and k[0] not in source.absent}
            made, report["editor"] = easyeda_editor.finish(editor, draft, title, {}, wanted)
            off, _ = compare(source, made)
            broken = {f.objects[0] for f in unrouted(Layout(source.sent)).findings}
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
    report["changed"] = [f"{n} x {what}" if n > 1 else what for what, n in source.changed.items()]
    report["source_sheets_and_board_differ"] = disagreements(source)
    report["not_carried"] = ["the poured copper itself: EasyEDA pours anew by its own rules", "the search words of KiCad's libraries",
                             *(f"the custom rule {name}: EasyEDA has no such condition or limit" for name in mended.lost)]
    return report


def _kicad() -> str:
    places = [Path("/mnt/c/Program Files/KiCad"), Path("C:/Program Files/KiCad")]
    installed = sorted((p for place in places for p in place.glob("*/bin/kicad-cli.exe")),
                       key=lambda p: [int(n) for n in re.findall(r"\d+", p.parts[-3])])
    found = shutil.which("kicad-cli") or (str(installed[-1]) if installed else "")
    if not found:
        raise ValueError("KiCad gives the netlist to compare with: install it or give --kicad-cli")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-kicad-easyeda", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path, help="the KiCad board (.kicad_pcb); its .kicad_sch and .kicad_pro lie beside it")
    parser.add_argument("--out", type=Path, required=True, help="the project to write: .epro2, or .eprj2 with its copper poured")
    parser.add_argument("--editor", required=True, help="path of easyeda-pro.exe, whose KiCad importer is used")
    parser.add_argument("--title", help="the project's name (default: the name of --out)")
    parser.add_argument("--kicad-cli", help="path of kicad-cli (default: on PATH, then the newest in Program Files)")
    args = parser.parse_args(argv)
    try:
        report = convert(args.board, args.out, args.editor, title=args.title, kicad_cli=args.kicad_cli)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
