"""EasyEDA Pro projects read into the same Board and Schematic the DipTrace readers give.

A project is a set of documents, each a list of JSON rows (``["LINE", id, ...]``). It is saved as an
``.epro`` archive (one file per document) or as the editor's own ``.eprj`` database (one row per
document). Editor 3 and 4 keep a stream of records with named fields instead: in an ``.epro2`` archive as it
is, in an ``.eprj2`` database as its saved history (easyeda_history), in an ``.eprj3`` folder cut into a file a page.
Lengths are mil in a board and 0.01 inch in a sheet, Y up; everything here is turned into mm.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import re
import sqlite3
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import easyeda_history
from .board_reader import Board, BoardText, Pad, Pour, Segment, rounded_rectangle
from .geom import Point, Shape, point_segment_distance, polygon_area, seamed, signed_area, transform
from .schematic_reader import Net, Part, Pin, Schematic, Sheet, Wire, WireEnd

SUFFIXES = (".epro", ".eprj", ".eprj2", ".epro2", ".eprj3")
MIL = 0.0254
ARC_STEP = math.radians(15)  # an arc is laid as chords no longer than this turn
SAG = 0.01 / MIL  # and no further from it than 0.01 mm
TOP, BOTTOM, OUTLINE, MULTI = 1, 2, 11, 12
SIDE_LAYERS = {3: "Top Silk", 4: "Bottom Silk", 9: "Top Assy", 10: "Bottom Assy"}
FLIP = {1: 2, 2: 1, 3: 4, 4: 3, 5: 6, 6: 5, 7: 8, 8: 7, 9: 10, 10: 9}
ORIGINS = [f"{x}_{y}" for x in ("LEFT", "CENTER", "RIGHT") for y in ("TOP", "MIDDLE", "BOTTOM")]  # of a text, from 1

Rows = list[list[Any]]
Records = dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]]  # (type, id) -> the record's head, its fields


@dataclass
class Project:
    path: Path
    sha256: str
    boards: dict[str, Rows] = field(default_factory=dict)  # document id -> rows
    sheets: dict[str, Rows] = field(default_factory=dict)  # "<schematic id>/<sheet>" -> rows
    footprints: dict[str, Rows] = field(default_factory=dict)
    symbols: dict[str, Rows] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # document id -> title
    devices: dict[str, dict[str, str]] = field(default_factory=dict)  # device id -> its attributes
    pairs: dict[str, str] = field(default_factory=dict)  # board id -> the id of its schematic, where the file says
    records: dict[str, tuple[dict[str, Any], Records]] = field(default_factory=dict)  # board id -> its head and records,
    #                                                                 when the project is a stream; empty for rows
    ticket: int = 0  # the stream's highest record number


def is_project(path: Path) -> bool:
    return path.name.lower().partition("#")[0].endswith(SUFFIXES)


def _named(path: Path, name: str | None) -> tuple[Path, str | None]:
    """`project.eprj#PCB2` names one board of a project for every tool that takes just a path."""
    stem, mark, fragment = path.name.partition("#")
    return (path.with_name(stem), name or fragment) if mark else (path, name)


def _rows(text: str) -> Rows:
    if text.startswith("base64"):  # the editor's database packs a document: gzip, then base64 behind this word
        text = gzip.decompress(base64.b64decode(text[6:])).decode("utf-8")
    rows = []
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("["):
            row = json.loads(line)
            if row:
                rows.append(row)
    return rows


def load(path: Path) -> Project:
    data = path.read_bytes()
    project = Project(path, hashlib.sha256(data).hexdigest())
    if data.startswith(b"SQLite format 3"):
        # immutable: the editor may hold the file open, and nothing here may write to it
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            try:
                stream = easyeda_history.read(db)
            except (sqlite3.Error, TypeError) as error:
                raise ValueError(f"{path}: the project's saved history cannot be read: {error}") from error
            if stream is not None:  # `documents` is then what the project was before its first save in editor 4
                _stream(project, stream)
                return project
            kinds = {1: project.sheets, 3: project.boards}
            for uuid, title, kind, text in db.execute("select uuid, title, docType, dataStr from documents"):
                if kind in kinds:
                    kinds[kind][uuid] = _rows(text)
                    project.names[uuid] = title
            for uuid, title, kind, text in db.execute("select uuid, title, docType, dataStr from components"):
                rows = _rows(text or "")
                if rows and rows[0][0] == "DOCTYPE":
                    {"FOOTPRINT": project.footprints, "SYMBOL": project.symbols}.get(rows[0][1], {})[uuid] = rows
                    project.names[uuid] = title
            for key, value, device in db.execute("select key, value, device_uuid from attributes"):
                project.devices.setdefault(device, {})[key] = value
            # editor 4 (.eprj2) says which sheets a board is made from: the board and the schematic name one pairing
            if db.execute("select 1 from sqlite_master where name = 'project_structures'").fetchone():
                for (text,) in db.execute("select structure from project_structures order by ticket"):
                    tree = json.loads(text)
                    for uuid, sheet in (tree.get("sheets") or {}).items():
                        if uuid in project.sheets and sheet.get("schematic_uuid"):
                            key = f"{sheet['schematic_uuid']}/{int(sheet.get('zIndex') or 0):04d}-{uuid}"
                            project.sheets[key] = project.sheets.pop(uuid)
                            project.names[key] = project.names.get(uuid, "")
                    of = {v.get("board"): k for k, v in (tree.get("schematics") or {}).items() if v.get("board")}
                    for uuid, pcb in (tree.get("pcbs") or {}).items():
                        if uuid in project.boards and pcb.get("board") in of:
                            project.pairs[uuid] = of[pcb["board"]]
            columns = lambda table: {row[1] for row in db.execute(f"pragma table_info({table})")}  # noqa: E731
            if "schematic_uuid" in columns("documents") and "boards" in columns("projects"):  # editors 1 to 3 say it so
                for uuid, schematic in db.execute("select uuid, schematic_uuid from documents where docType = 1"):
                    if uuid in project.sheets and schematic:
                        project.sheets[f"{schematic}/{uuid}"] = project.sheets.pop(uuid)
                        project.names[f"{schematic}/{uuid}"] = project.names.get(uuid, "")
                for (text,) in db.execute("select boards from projects"):
                    for pair in json.loads(text or "[]"):
                        if pair.get("pcb") in project.boards and pair.get("sch"):
                            project.pairs[pair["pcb"]] = pair["sch"]
        finally:
            db.close()
        return project
    if path.suffix.lower() == ".eprj3":  # the index of a folder with a file for each page and each board
        files = [p.read_bytes() for shape in ("sch/*/*.ecfg", "sch/*/*.esch2", "pcb/*.epcb2") for p in sorted(path.parent.glob(shape))]
        config = json.loads(data).get("config")  # until the editor saves the project for the first time
        project.sha256 = hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in (data, *files))).hexdigest()
        _stream(project, "\n".join([config if isinstance(config, str) else "", *(part.decode("utf-8") for part in files)]))
        return project
    if not zipfile.is_zipfile(path):
        raise ValueError(f"{path}: not an EasyEDA Pro project (.epro or .epro2 archive, .eprj or .eprj2 database, index of "
                         "an .eprj3 folder)")
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        stream = sorted(n for n in names if n.endswith(".epru"))
        if stream:  # the archive of editor 3: one stream of records with named fields
            _stream(project, archive.read(stream[0]).decode("utf-8"))
            return project
        if "project.json" not in names:
            raise ValueError(f"{path}: no project.json; this EasyEDA archive is not the .epro export")
        index = json.loads(archive.read("project.json"))
        for uuid, title in (index.get("pcbs") or {}).items():
            project.names[uuid] = title if isinstance(title, str) else str(title)
        for uuid, entry in (index.get("devices") or {}).items():
            if isinstance(entry, dict) and isinstance(entry.get("attributes"), dict):
                project.devices[uuid] = entry["attributes"]
        for uuid, doc in (index.get("schematics") or {}).items():
            for sheet in doc.get("sheets", []) if isinstance(doc, dict) else []:
                project.names[f"{uuid}/{sheet.get('id')}"] = str(sheet.get("name", ""))
        for pair in (index.get("boards") or {}).values():
            if isinstance(pair, dict) and pair.get("pcb") and pair.get("schematic"):
                project.pairs[str(pair["pcb"])] = str(pair["schematic"])
        for group in ("symbols", "footprints"):
            for uuid, entry in (index.get(group) or {}).items():
                project.names[uuid] = entry.get("title", "") if isinstance(entry, dict) else ""
        for name in sorted(names):
            folder, _, rest = name.partition("/")
            stem, dot, ext = rest.rpartition(".")
            target = {("PCB", "epcb"): project.boards, ("FOOTPRINT", "efoo"): project.footprints,
                      ("SYMBOL", "esym"): project.symbols, ("SHEET", "esch"): project.sheets}.get((folder, ext))
            if target is not None and dot:
                target[stem] = _rows(archive.read(name).decode("utf-8"))
    return project


def _as_in_the_stream(fields: dict[str, Any]) -> dict[str, Any]:
    """A record of a sheet or a symbol out of an .eprj3 folder, where Y points up: the stream has it down."""
    turned = {k: -v if re.fullmatch(r"y|\w+Y\d?", k) and isinstance(v, (int, float)) else v for k, v in fields.items()}
    if "points" in fields:
        turned["points"] = [{"x": p["x"], "y": -p["y"]} for p in fields["points"] or []]
    return turned


def _stream(project: Project, text: str) -> None:
    """Editor 3's and 4's records, `{"type", "id"}||{fields}|` a line, turned into the rows the older forms hold, so
    that one reader serves all. A stream is a log: a document may open many times, a later record of one type and id
    takes the place of the earlier, and one without fields removes it. A sheet and a symbol have Y down there and are
    turned over to match; what is turned counts its angle counter-clockwise, as it is seen, in both forms."""
    log: dict[tuple[str, str], tuple[dict[str, Any], Records]] = {}
    current: tuple[str, str] | None = None
    for line in text.split("\n"):  # not splitlines: a text may hold U+2028
        if not line.startswith("{"):
            continue
        record, end = json.JSONDecoder().raw_decode(line)  # a name may hold "||"
        if not line.startswith("||", end):
            continue
        body = line[end + 2:].rstrip("\r").rstrip("|")
        fields = json.loads(body) if body else None
        if fields and fields.get("yAxisDirection") == "up":
            fields = _as_in_the_stream(fields)
        kind, ident = str(record.get("type")), str(record.get("id"))
        project.ticket = max(project.ticket, int(record.get("ticket") or 0))
        if kind == "DOCHEAD":
            fields = fields or {}
            current = (str(fields.get("docType")), str(fields.get("uuid")))
            log[current] = (fields, log[current][1] if current in log else {})
        elif current is None:
            continue
        elif kind == "DELETE_DOC":
            log.pop(current, None)
            current = None  # what follows belongs to no document until the next one opens
        elif fields is None:
            log[current][1].pop((kind, ident), None)
        else:
            log.setdefault(current, ({"docType": current[0], "uuid": current[1]}, {}))[1][(kind, ident)] = (record, fields)
    docs = [(head, list(records.values())) for head, records in log.values()]
    project.records = {uuid: doc for (kind, uuid), doc in log.items() if kind == "PCB"}
    sheets: list[tuple[int, str, str, Rows]] = []
    board_of: dict[str, str] = {}  # schematic id or board document id -> the id of its "board" (a pairing)
    for head, records in docs:
        kind, uuid = head.get("docType"), str(head.get("uuid"))
        meta = next((f for r, f in records if r.get("type") == "META"), {})
        project.names[uuid] = str(meta.get("title", ""))
        rows: Rows = []
        if kind == "DEVICE":
            project.devices[uuid] = dict(meta.get("attributes") or {})
        elif kind == "SCH":
            board_of[uuid] = str(meta.get("board") or "")
        elif kind in ("PCB", "FOOTPRINT"):
            if kind == "PCB":
                board_of[uuid] = str(meta.get("board") or "")
            for r, f in records:
                t, i = r.get("type"), r.get("id")
                key = json.loads(i) if isinstance(i, str) and i.startswith("[") else None
                if t == "CANVAS":
                    rows.append(["CANVAS", f.get("originX"), f.get("originY"), f.get("unit")])
                elif t == "LAYER" and key:
                    rows.append(["LAYER", key[1], f.get("layerType"), f.get("layerName"), 3 if f.get("use") else 0])
                elif t == "LAYER_PHYS" and key:
                    rows.append(["LAYER_PHYS", key[1], f.get("material"), f.get("thickness"), f.get("permittivity"), f.get("lossTangent")])
                elif t == "COMPONENT":
                    rows.append(["COMPONENT", i, 0, f.get("layerId"), f.get("x"), f.get("y"), f.get("angle"), f.get("attrs") or {}, 0])
                elif t == "ATTR":
                    rows.append(["ATTR", i, 0, f.get("parentId") or "", f.get("layerId"), f.get("x"), f.get("y"), f.get("key"),
                                 f.get("value"), f.get("keyVisible"), f.get("valueVisible"), f.get("fontFamily"),
                                 f.get("fontSize"), f.get("strokeWidth"), f.get("bold"), f.get("italic"), _origin(f), f.get("angle"),
                                 f.get("reverse"), f.get("expansion"), f.get("mirror")])
                elif t == "STRING":
                    rows.append(["STRING", i, 0, f.get("layerId"), f.get("x"), f.get("y"), f.get("text"), f.get("fontFamily"),
                                 f.get("fontSize"), f.get("strokeWidth"), f.get("bold"), f.get("italic"), _origin(f), f.get("angle"),
                                 f.get("reverse"), f.get("expansion"), f.get("mirror")])
                elif t == "IMAGE":
                    rows.append(["IMAGE", i, 0, f.get("layerId"), f.get("startX"), f.get("startY"), f.get("width"), f.get("height"),
                                 f.get("angle"), f.get("mirror"), f.get("path")])
                elif t == "OBJ":
                    rows.append(["OBJ", i, 0, f.get("layerId"), f.get("fileName")])
                elif t == "DIMENSION":
                    rows.append(["DIMENSION", i, f.get("type"), f.get("layerId"), f.get("unit"), f.get("strokeWidth"),
                                 f.get("precision"), 1, f.get("coords")])
                elif t in ("FPC_FILL", "SHELL", "CREASE"):
                    rows.append([t, i])  # that it is there is all that is read of it
                elif t == "TEARDROP":
                    rows.append(["TEARDROP", i, f.get("netName"), f.get("layerId"), f.get("path")])
                elif t == "PAD":
                    hole, land = f.get("hole"), f.get("defaultPad") or {}
                    shape = ["POLY", land.get("path")] if "path" in land else \
                        [land.get("padType"), land.get("width"), land.get("height"), land.get("radius", 0)]
                    rows.append(["PAD", i, 0, f.get("netName"), f.get("layerId"), f.get("num"), f.get("centerX"), f.get("centerY"),
                                 f.get("padAngle"), [hole.get("holeType"), hole.get("width"), hole.get("height")] if hole else None,
                                 shape, f.get("specialPad") or [], f.get("padOffsetX"), f.get("padOffsetY"), f.get("relativeAngle"),
                                 f.get("plated", True), 0, f.get("topSolderExpansion"), f.get("bottomSolderExpansion"),
                                 f.get("topPasteExpansion"), f.get("bottomPasteExpansion")])
                elif t == "PAD_NET" and key:
                    rows.append(["PAD_NET", key[1], key[2], f.get("padNet")])
                elif t == "VIA":
                    rows.append(["VIA", i, 0, f.get("netName"), f.get("ruleName") if f.get("viaType") == "BLIND" else "",
                                 f.get("centerX"), f.get("centerY"), f.get("holeDiameter"), f.get("viaDiameter"), 0,
                                 f.get("topSolderExpansion"), f.get("bottomSolderExpansion")])
                elif t == "LINE":
                    rows.append(["LINE", i, 0, f.get("netName"), f.get("layerId"), f.get("startX"), f.get("startY"), f.get("endX"),
                                 f.get("endY"), f.get("width"), 0])
                elif t == "ARC" and "angle" in f:
                    rows.append(["ARC", i, 0, f.get("netName"), f.get("layerId"), f.get("startX"), f.get("startY"), f.get("endX"),
                                 f.get("endY"), f.get("angle"), f.get("width"), 0])
                elif t == "POLY":
                    rows.append(["POLY", i, 0, f.get("netName"), f.get("layerId"), f.get("width"), f.get("path"), 0])
                elif t == "FILL":
                    rows.append(["FILL", i, 0, f.get("netName"), f.get("layerId"), f.get("width"), 0, f.get("path")])
                elif t == "REGION" and f.get("regionType", "PROHIBIT") == "PROHIBIT":
                    # TRACK is the word for the older number 5, a stream carries either
                    rows.append(["REGION", i, 0, f.get("layerId"), f.get("width"),
                                 [5 if x == "TRACK" else x for x in f.get("prohibitType") or []], f.get("path")])
                elif t == "POUR":
                    rows.append(["POUR", i, 0, f.get("netName"), f.get("layerId"), f.get("width"), f.get("name"), f.get("order"),
                                 f.get("path"), [(f.get("pourType") or {}).get("pourType")], f.get("keepIsland")])
                elif t == "POURED" and key:
                    rows.append(["POURED", "", key[1]])
                elif t == "NET" and key:
                    rows.append(["NET", key[1], f.get("netType"), None, 1, f.get("differentialName"), f.get("isPositiveNet"), None])
                elif t == "RULE" and key:
                    context, default = f.get("ruleContext") or {}, int(f.get("ruleState", "DEFAULT") == "DEFAULT")
                    if key[1] == "SAFE" and context.get("safeSpacing"):
                        rows.append(["RULE", "1", key[2], default, ["mm", context["safeSpacing"][0].get("content")]])
                    elif key[1] == "TRACK" and (context.get("track") or {}).get("content"):
                        rows.append(["RULE", "3", key[2], default, ["mm", context["track"]["content"][0].get("stroMin")]])
                    elif key[1] == "BLIND":  # the older format has the same rows without names of their fields
                        rows.append(["RULE", "4", key[2], default, [
                            [b.get("name"), b.get("staLayerId"), b.get("endLayerId")]
                            for b in (context.get("blinds") or {}).get("content") or []]])
            (project.boards if kind == "PCB" else project.footprints)[uuid] = rows
        elif kind == "SYMBOL":
            rows.append(["HEAD", {"symbolType": meta.get("docType", PART)}])
            section = None
            old = {"Pin Number": "NUMBER", "Pin Name": "NAME"}
            for r, f in sorted((rf for rf in records if rf[0].get("type") not in ("META", "CANVAS", "PART", "ATTR")),
                               key=lambda rf: str(rf[1].get("partId"))):
                if f.get("partId") != section:
                    section = f.get("partId")
                    rows.append(["PART", section])
                if r.get("type") == "PIN":
                    rows.append(["PIN", r.get("id"), int(f.get("display", True)), None, f.get("x"), -(f.get("y") or 0), f.get("length"),
                                 f.get("rotation") or 0, None, PIN_SHAPES.get(str(f.get("pinShape")), 0)])
                else:
                    rows += _drawing(r, f)
            for r, f in records:
                if r.get("type") == "ATTR":
                    rows += _written(r, {**f, "key": old.get(f.get("key"), f.get("key"))})
            project.symbols[uuid] = rows
        elif kind == "SCH_PAGE":
            # a wire set anew stands after its lines in the log
            runs: dict[str, list[list[float]]] = {str(r.get("id")): [] for r, _ in records if r.get("type") == "WIRE"}
            for r, f in records:
                t = r.get("type")
                if t == "COMPONENT":
                    rows.append(["COMPONENT", r.get("id"), "" if str(f.get("partId", "")).startswith("pid") else f.get("partId"),
                                 f.get("x"), -(f.get("y") or 0), f.get("rotation"), 1 if f.get("isMirror") else 0])
                elif t == "ATTR":
                    rows += _written(r, f)
                elif t == "LINE" and str(f.get("lineGroup")) in runs:
                    runs[str(f["lineGroup"])].append([f.get("startX"), -(f.get("startY") or 0), f.get("endX"), -(f.get("endY") or 0)])
                else:
                    rows += _drawing(r, f)
            rows += [["WIRE", wire, run] for wire, run in runs.items()]
            sheets.append((int(meta.get("zIndex") or 0), str(meta.get("schematic") or ""), uuid, rows))
    for order, schematic, uuid, rows in sorted(sheets, key=lambda s: (s[1], s[0], s[2])):
        key = f"{schematic}/{order:04d}-{uuid}"
        project.sheets[key] = rows
        project.names[key] = project.names.get(uuid, "")
    by_pairing = {pairing: sch for sch, pairing in board_of.items() if sch not in project.boards and pairing}
    for board in project.boards:
        if board_of.get(board) in by_pairing:
            project.pairs[board] = by_pairing[board_of[board]]


def _origin(f: dict[str, Any]) -> int:
    return ORIGINS.index(str(f.get("origin"))) + 1 if f.get("origin") in ORIGINS else 3


def _down(y: Any) -> Any:
    return y if y is None else -y


def _font(r: dict[str, Any], f: dict[str, Any]) -> list[Any]:
    across, _, up = str(f.get("align") or "LEFT_BOTTOM").partition("_")
    return ["FONTSTYLE", f"font {r.get('id')}", f.get("fillColor"), f.get("color"), f.get("fontFamily"), f.get("fontSize"), f.get("italic"),
            f.get("underline"), f.get("strikeout"), f.get("fontWeight"), ["TOP", "MIDDLE", "BOTTOM"].index(up),
            ["LEFT", "CENTER", "RIGHT"].index(across)]


def _written(r: dict[str, Any], f: dict[str, Any]) -> Rows:
    """An attribute of a sheet or a symbol and the font it is written in."""
    return [_font(r, f), ["ATTR", r.get("id"), f.get("parentId"), f.get("key"), f.get("value"), f.get("keyVisible"), f.get("valueVisible"),
                          f.get("x"), _down(f.get("y")), f.get("rotation"), f"font {r.get('id')}"]]


def _drawing(r: dict[str, Any], f: dict[str, Any]) -> Rows:
    """A figure or a text of a sheet or a symbol, and the style it is drawn in."""
    t, i, v = r.get("type"), r.get("id"), f.get
    pen = f"pen {i}"
    style = ["LINESTYLE", pen, v("strokeColor"), v("strokeStyle"), v("fillColor"), v("strokeWidth"), v("fillStyle")]
    if t == "TEXT":
        return [_font(r, f), ["TEXT", i, v("x"), _down(v("y")), v("rotation"), v("value"), f"font {i}"]]
    if t == "RECT":
        return [style, ["RECT", i, v("dotX1"), _down(v("dotY1")), v("dotX2"), _down(v("dotY2")), v("radiusX"), v("radiusY"),
                        v("rotation"), pen]]
    if t == "POLY":
        return [style, ["POLY", i, [c for p in v("points") or [] for c in (p["x"], -p["y"])], v("closed"), pen]]
    if t == "BEZIER":
        return [style, ["BEZIER", i, [-c if n % 2 else c for n, c in enumerate(v("controls") or [])], pen]]
    if t == "CIRCLE":
        return [style, ["CIRCLE", i, v("centerX"), _down(v("centerY")), v("radius"), pen]]
    if t == "ELLIPSE":
        return [style, ["ELLIPSE", i, v("centerX"), _down(v("centerY")), abs(v("radiusX") or 0), abs(v("radiusY") or 0), v("rotation"), pen]]
    if t == "ARC":
        return [style, ["ARC", i, v("startX"), _down(v("startY")), v("referX"), _down(v("referY")), v("endX"), _down(v("endY")), pen]]
    if t == "OBJ":
        return [["OBJ", i, v("groupId"), v("startX"), _down(v("startY")), v("width"), v("height"), v("rotation"), v("isMirror"), v("content")]]
    if t == "TABLE":
        cells = [[f"cell {i}", i, c.get("value"), c.get("rowIndex"), c.get("columnIndex"), c.get("rowSpan"), c.get("colSpan")]
                 for c in v("tableCell") or []]
        return [["TABLE", i, v("startX"), _down(v("startY")), v("rowSizes"), v("colSizes")], *(["TABEL_CELL", *c] for c in cells)]
    return [[t, i]] if t in ("BUS", "BUSENTRY") else []


def _path(raw: list[Any]) -> tuple[list[Point], bool]:
    """Points of one drawn path in the file's own units, and whether it is a closed figure by kind."""
    if not raw:
        return [], False
    if raw[0] == "R":  # x, y of the top left corner, width, height, turn, corner radius
        x, y, w, h = raw[1:5]
        turn = math.radians(raw[5] if len(raw) > 5 and raw[5] else 0.0)
        ring = [(0.0, 0.0), (w, 0.0), (w, -h), (0.0, -h)]
        return [transform(p, at=(x, y), angle=turn) for p in ring], True
    if raw[0] == "CIRCLE":
        cx, cy, r = raw[1:4]
        steps = _chords(r, 2 * math.pi)
        return [(cx + r * math.cos(2 * math.pi * i / steps), cy + r * math.sin(2 * math.pi * i / steps))
                for i in range(steps)], True
    points: list[Point] = []
    mode, i = "L", 0
    while i < len(raw):
        item = raw[i]
        if isinstance(item, str):
            mode, i = item, i + 1
            continue
        if mode in ("ARC", "CARC") and points:
            sweep, end = math.radians(raw[i]), (raw[i + 1], raw[i + 2])
            points.extend(_arc(points[-1], end, sweep)[1:])
            i += 3
        else:
            points.append((raw[i], raw[i + 1]))
            i += 2
    return points, False


def paths_of(row: list[Any]) -> list[list[Any]]:
    """The outlines of a FILL: a list of paths, or in older files one path itself."""
    raw = row[7] if len(row) > 7 and row[7] else []
    return raw if raw and isinstance(raw[0], list) else [raw] if raw else []


def runs_of(raw: list[Any]) -> list[tuple[Point, Point, float]]:
    """A drawn path as its straight and circular runs: from, to, the turn in degrees (0 for a straight one)."""
    if not raw:
        return []
    if raw[0] == "CIRCLE":
        cx, cy, r = raw[1:4]
        return [((cx + r, cy), (cx - r, cy), 180.0), ((cx - r, cy), (cx + r, cy), 180.0)]
    if raw[0] == "R":
        x, y, w, h = raw[1:5]
        turn, r = math.radians(raw[5] or 0.0 if len(raw) > 5 else 0.0), min(raw[6] or 0.0 if len(raw) > 6 else 0.0, w / 2, h / 2)
        at = lambda *p: transform(p, at=(x, y), angle=turn)  # noqa: E731
        sides = [((r, 0.0), (w - r, 0.0)), ((w, -r), (w, r - h)), ((w - r, -h), (r, -h)), ((0.0, r - h), (0.0, -r))]
        found = [(at(*a), at(*b), 0.0) for a, b in sides]
        if r > 0:
            found = [run for i, side in enumerate(found) for run in (side, (side[1], found[(i + 1) % 4][0], -90.0))]
        return [run for run in found if math.dist(run[0], run[1]) > 1e-9]
    found, here, mode, i = [], None, "L", 0
    while i < len(raw):
        if isinstance(raw[i], str):
            mode, i = raw[i], i + 1
        elif here is None:
            here, i = (raw[0], raw[1]), i + 2
        elif mode in ("ARC", "CARC"):
            end = raw[i + 1], raw[i + 2]
            found.append((here, end, float(raw[i])))
            here, i = end, i + 3
        elif mode == "C":  # a cubic curve: two handles and the end
            handles = here, *((raw[i + k], raw[i + k + 1]) for k in (0, 2, 4))
            for step in range(1, 9):
                u = step / 8
                share = (1 - u) ** 3, 3 * u * (1 - u) ** 2, 3 * u * u * (1 - u), u ** 3
                end = sum(s * q[0] for s, q in zip(share, handles)), sum(s * q[1] for s, q in zip(share, handles))
                found.append((here, end, 0.0))
                here = end
            i += 6
        else:
            end = raw[i], raw[i + 1]
            found.append((here, end, 0.0))
            here, i = end, i + 2
    return [run for run in found if run[0] != run[1]]


def tracks_apart(rows: Rows) -> Rows:
    """Older editors keep some tracks as drawn paths: those as the lines and arcs they are made of."""
    copper = {row[1] for row in rows if row[0] == "LAYER" and row[2] in ("TOP", "BOTTOM", "SIGNAL")}
    found: Rows = []
    for row in rows:
        if row[0] != "POLY" or row[4] not in copper:
            found.append(row)
            continue
        for i, (a, b, turn) in enumerate(runs_of(row[6])):
            found.append(["ARC", f"{row[1]}.{i}", *row[2:5], *a, *b, turn, row[5]] if turn else
                         ["LINE", f"{row[1]}.{i}", *row[2:5], *a, *b, row[5]])
    return found


def _chords(radius: float, sweep: float) -> int:
    """How many chords an arc is laid as."""
    return math.ceil(abs(sweep) / min(ARC_STEP, 2 * math.acos(max(0.0, 1 - SAG / radius)) if radius > 0 else ARC_STEP) - 1e-9)


def _arc(a: Point, b: Point, sweep: float) -> list[Point]:
    """Chords of the circular arc from a to b that turns by `sweep` radians (counter-clockwise positive)."""
    chord = math.dist(a, b)
    if chord < 1e-9 or abs(sweep) < 1e-9:
        return [a, b]
    radius = chord / (2 * math.sin(abs(sweep) / 2))
    mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    to_centre = radius * math.cos(sweep / 2) * (1 if sweep > 0 else -1)
    nx, ny = -(b[1] - a[1]) / chord, (b[0] - a[0]) / chord
    centre = (mid[0] + nx * to_centre, mid[1] + ny * to_centre)
    start = math.atan2(a[1] - centre[1], a[0] - centre[0])
    steps = max(2, _chords(radius, sweep))
    inner = [(centre[0] + radius * math.cos(start + sweep * k / steps),
              centre[1] + radius * math.sin(start + sweep * k / steps)) for k in range(1, steps)]
    return [a, *inner, b]


def _rings(paths: list[list[Point]], reach: float = 5.0) -> list[list[Point]]:
    """Closed rings out of drawn pieces: an outline is often many separate lines that only meet at their ends,
    and not exactly (a real board closes with a 2.2 mil gap); `reach` is in mil."""
    rings: list[list[Point]] = []
    pieces = [list(path) for path in paths]
    for near in (0.1, reach):  # those that do meet go first: a piece may be shorter than the reach
        waiting, pieces = pieces, []
        while waiting:
            chain, grown = waiting.pop(), True
            while grown and (len(chain) <= 3 or math.dist(chain[0], chain[-1]) > near):
                grown = False
                for i in range(len(waiting) - 1, -1, -1):  # the next one was mostly drawn next
                    other = waiting[i]
                    for fits, flip in ((other[0], False), (other[-1], True)):
                        if math.dist(chain[-1], fits) <= near:
                            chain += (other[::-1] if flip else other)[math.dist(chain[-1], fits) < 1e-6:]
                            waiting.pop(i)
                            grown = True
                            break
                    if grown:
                        break
            (rings if len(chain) > 3 and math.dist(chain[0], chain[-1]) <= near else pieces).append(chain)
    return [ring[:-1] if math.dist(ring[0], ring[-1]) < 1e-6 else ring for ring in rings]


def _mm(points: list[Point]) -> tuple[Point, ...]:
    return tuple((x * MIL, y * MIL) for x, y in points)


def _pad_outline(shape: list[Any] | None, unknown: Counter[str]) -> list[Point] | tuple[Point, Point, float]:
    """Outline in mil, a drawn land's in its footprint's frame and any other in the pad's: a polygon, or
    (p, q, radius) for a round or obround land."""
    kind = shape[0] if shape else "?"
    if kind == "POLY":
        return _path(shape[1])[0]
    if kind not in ("RECT", "ELLIPSE", "OVAL", "ROUND"):
        unknown[str(kind)] += 1
        return [(-2.0, -2.0), (2.0, -2.0), (2.0, 2.0), (-2.0, 2.0)]
    w, h = float(shape[1]), float(shape[2])
    if kind == "OVAL" or (kind in ("ELLIPSE", "ROUND") and abs(w - h) < 1e-6):
        r, half = min(w, h) / 2, abs(w - h) / 2
        along = (half, 0.0) if w >= h else (0.0, half)
        return ((-along[0], -along[1]), along, r)
    if kind in ("ELLIPSE", "ROUND"):
        return [(w / 2 * math.cos(2 * math.pi * i / 24), h / 2 * math.sin(2 * math.pi * i / 24)) for i in range(24)]
    # the corner is a percentage of half the short side, whatever the format's reference says: measured in the editor's Gerber
    return rounded_rectangle(w, h, min(float(shape[3] or 0) if len(shape) > 3 else 0.0, 100.0) / 100 * min(w, h) / 2)


def _attrs(rows: Rows) -> dict[str, dict[str, Any]]:
    """Attribute rows of a board by their owner: {component id: {key: value}}."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row[0] == "ATTR" and len(row) > 8:
            found.setdefault(row[3] or "", {})[row[7]] = row[8]
    return found


def copper_layers(rows: Rows) -> tuple[dict[int, int], dict[int, str]]:
    """Copper layers, top first: {the file's layer id: its place}, {place: name}. Top, the inner ones the board
    uses, Bottom."""
    used = {row[1] for row in rows if row[2] in ("TOP", "BOTTOM") or (row[2] == "SIGNAL" and row[4] & 1)}
    order = [TOP, *sorted(used - {TOP, BOTTOM}), BOTTOM]
    index = {layer: i for i, layer in enumerate(order)}
    titles = {row[1]: row[3] for row in rows}
    return index, {i: {TOP: "Top", BOTTOM: "Bottom"}.get(layer, titles.get(layer, f"Inner{i}"))
                   for layer, i in index.items()}


def _board_key(project: Project, name: str | None) -> str:
    if not project.boards:
        raise ValueError(f"{project.path} holds no board")
    wanted = [k for k in project.boards if name is None or name.lower() in (k.lower(), project.names.get(k, "").lower())]
    if len(wanted) != 1:
        titles = sorted(project.names.get(k, k) for k in project.boards)
        raise ValueError(f"{project.path} holds {len(project.boards)} boards {titles}; name one of them: "
                         f"{project.path.name}#{titles[0]}")
    return wanted[0]


def board_rows(project: Project, key: str) -> tuple[Rows, dict[str, Rows]]:
    """A board's own rows, and the footprints changed on it alone by the component that has them. Those are documents of
    their own: before the board in its file, their HEAD naming "<board id>_<component id>", or under that name in a stream."""
    own = {name.rpartition("_")[2]: rows for name, rows in project.footprints.items() if name.startswith(f"{key}_")}
    rows: Rows = []
    for row in project.boards[key]:
        if row[0] == "DOCTYPE":
            rows = []
        elif row[0] == "HEAD" and isinstance(row[1], dict) and "_" in str(row[1].get("uuid", "")):
            own[str(row[1]["uuid"]).rpartition("_")[2]] = rows
        rows.append(row)
    return tracks_apart(rows), own


def flag_name(project: Project, mine: dict[str, Any], symbol: Rows) -> str:
    """The net a power flag or a port stands for: an attribute that is there and empty is as its symbol or its device
    says; one without the attributes stands for none."""
    own = [mine[k] for k in ("Global Net Name", "Name") if k in mine]
    if not own or any(own):
        return str(next(filter(None, own), ""))
    said = next((r[4] for r in symbol if r[0] == "ATTR" and not r[2] and r[3] == "Global Net Name"), "")
    return str(said or project.devices.get(str(mine.get("Device") or ""), {}).get("Name") or "")


def read_board(path: Path, *, name: str | None = None) -> Board:
    """The board of an EasyEDA Pro project; `name` picks one when the project holds several."""
    given = path
    path, name = _named(path, name)
    project = load(path)
    wanted = [_board_key(project, name)]
    rows, own_footprints = board_rows(project, wanted[0])
    by_kind: dict[str, Rows] = {}
    for row in rows:
        by_kind.setdefault(row[0], []).append(row)

    index, layer_names = copper_layers(by_kind.get("LAYER", []))
    layers = list(range(len(index)))

    def copper(layer: int) -> frozenset[int] | None:
        return None if layer == MULTI else frozenset({index[layer]}) if layer in index else frozenset()

    unknown: Counter[str] = Counter()
    stats: dict[str, Any] = {}
    pads: list[Pad] = []
    holes: list[tuple[Point, float, str]] = []
    texts: list[BoardText] = []
    strokes: list[tuple[str, Shape, str]] = []
    parts: list[tuple[str, str]] = []
    footprints: dict[str, tuple[str, bool]] = {}
    attrs = _attrs(rows)
    pad_net = {(row[1], str(row[2])): row[3] or None for row in by_kind.get("PAD_NET", [])}
    bottom_parts = missing = 0
    drawn_in_footprints: list[tuple[str, int, Shape]] = []  # part, copper layer, area
    cut: list[list[Point]] = []  # cut-outs of the board

    def add_pad(row: list[Any], owner: str, number: str, net: str | None, place: Any, turn: float,
                under: bool) -> None:
        layer = FLIP.get(row[4], row[4]) if under else row[4]
        outline = _pad_outline(row[10], unknown)
        own = math.radians(row[8] or 0.0)
        at = place((row[6], row[7]))
        # a polygon land is drawn where it lies in the footprint, turned already; other lands about the pad's own centre
        drawn = bool(row[10]) and row[10][0] == "POLY"
        local = lambda p: place(p if drawn else transform(p, at=(row[6], row[7]), angle=own))  # noqa: E731
        if isinstance(outline, tuple):
            p, q, r = outline
            ends = (local(p), local(q))
            shape = Shape(_mm([ends[0]] if ends[0] == ends[1] else list(ends)), r * MIL)
        else:
            shape = Shape(_mm([local(p) for p in outline]), filled=True)
        hole = row[9]
        size = min(float(hole[1]), float(hole[2])) * MIL if hole else 0.0  # a KiCad import gives SMD pads a hole of 0
        if size and len(row) > 13 and (row[12] or row[13]):  # the hole off the land's centre, in the pad's own frame
            at = place(transform((row[12] or 0.0, row[13] or 0.0), at=(row[6], row[7]), angle=own))
        at_mm = (at[0] * MIL, at[1] * MIL)
        if size:
            holes.append((at_mm, size, owner))
            box = shape.box
            if len(row) > 15 and not row[15] and max(box[2] - box[0], box[3] - box[1]) <= max(hole[1], hole[2]) * MIL + 1e-3:
                return  # not plated and no land around it: a hole without copper
        pads.append(Pad(owner, number, net, copper(layer), shape, at_mm, size, angle=turn + (-own if under else own)))

    def device_of(mine: dict[str, Any]) -> dict[str, str]:
        return project.devices.get(str(mine.get("Device") or ""), {})

    for comp in by_kind.get("COMPONENT", []):
        cid, layer, x, y, rot = comp[1], comp[3], comp[4], comp[5], comp[6] or 0.0
        mine = attrs.get(cid, {})
        refdes = str(mine.get("Designator") or cid)
        under = layer == BOTTOM
        bottom_parts += under
        turn = math.radians(rot)

        footprint = str(mine.get("Footprint") or device_of(mine).get("Footprint") or "")
        source = own_footprints.get(cid) or project.footprints.get(footprint)
        # a part's x, y is where its footprint's origin lies, and the origin may be off the drawing's 0, 0
        origin = next(((r[1] or 0.0, r[2] or 0.0) for r in source or () if r[0] == "CANVAS"), (0.0, 0.0))

        def place(p: Point, at: Point = (x, y), turn: float = turn, under: bool = under, origin: Point = origin) -> Point:
            # a part on the bottom is its footprint mirrored in Y, then turned (118 of 118 pads of a real
            # two-sided board land on their own traces this way, 2 with the mirror in X)
            return transform((p[0] - origin[0], p[1] - origin[1]), at=at, angle=turn, flip_y=under)

        device = device_of(mine)
        parts.append((refdes, str(mine.get("Value") or mine.get("Name") or device.get("Value") or "")))
        if source is None:
            missing += 1
            continue
        title = next((r[8] for r in source if r[0] == "ATTR" and r[7] == "Footprint"), "") or \
            project.names.get(footprint, "")
        footprints[refdes] = (str(title), under)
        for row in source:
            if row[0] == "PAD":
                number = str(row[5])
                add_pad(row, refdes, number, pad_net.get((cid, number)), place, turn, under)
            elif row[0] == "FILL" and row[4] == MULTI and paths_of(row) and paths_of(row)[0][0] == "CIRCLE":
                _, hx, hy, r = paths_of(row)[0][:4]  # a hole without copper
                at = place((hx, hy))
                holes.append(((at[0] * MIL, at[1] * MIL), 2 * r * MIL, refdes))
            elif row[0] == "FILL" and row[4] == MULTI and paths_of(row):
                cut.append(_mm([place(p) for p in _path(paths_of(row)[0])[0]]))
            elif row[0] == "FILL" and row[4] in (TOP, BOTTOM) and paths_of(row):
                drawn_in_footprints.append((refdes, index[FLIP[row[4]] if under else row[4]],
                                            Shape(_mm([place(p) for p in _path(paths_of(row)[0])[0]]), filled=True)))
            elif row[0] == "POLY" and row[4] in (TOP, BOTTOM):
                points, closed = _path(row[6])
                if len(points) >= 2:
                    drawn_in_footprints.append((refdes, index[FLIP[row[4]] if under else row[4]], Shape(
                        _mm([place(p) for p in (points + points[:1] if closed else points)]), row[5] * MIL / 2)))
            elif row[0] == "POLY" and row[4] in SIDE_LAYERS:
                side = SIDE_LAYERS[FLIP[row[4]] if under else row[4]]
                points, closed = _path(row[6])
                if len(points) >= 2:
                    ring = [place(p) for p in points]
                    strokes.append((side, Shape(_mm(ring + ring[:1] if closed else ring), row[5] * MIL / 2),
                                    f"{refdes} {side} outline #{row[1]}"))
        mark = next((r for r in rows if r[0] == "ATTR" and r[3] == cid and r[7] == "Designator"), None)
        if mark is not None and mark[10] and mark[5] is not None and mark[4] in SIDE_LAYERS:
            height = (mark[12] or 0.0) * MIL
            texts.append(BoardText(SIDE_LAYERS[mark[4]], refdes, refdes, Shape(_mm([(mark[5], mark[6])])),
                                   height or None, math.radians(mark[17] or 0.0), mark[4] in (4, 10), False))
    for row in by_kind.get("PAD", []):  # a pad drawn on the board itself, part of no footprint
        add_pad(row, "board", str(row[5]), row[3] or None, lambda p: p, 0.0, False)
        pads[-1].copper = False

    spans: dict[str, frozenset[int] | None] = {}  # a blind via's rule -> the layers it joins
    for row in by_kind.get("RULE", []):
        for name, *ends in (b[:3] for b in row[4] or [] if isinstance(b, list)) if row[1] == "4" else ():
            if len(ends) == 2 and set(ends) <= index.keys():
                span = frozenset(range(min(index[e] for e in ends), max(index[e] for e in ends) + 1))
                spans[name] = None if len(span) == len(index) else span
    for row in by_kind.get("VIA", []):
        at = (row[5] * MIL, row[6] * MIL)
        hole, size = row[7] * MIL, row[8] * MIL
        pads.append(Pad("via", "", row[3] or None, spans.get(row[4]), Shape((at,), size / 2), at, hole, via=True))
        holes.append((at, hole, "via"))

    segments: list[Segment] = []
    arcs = off_copper = 0
    for row in by_kind.get("LINE", []):
        if row[4] not in index:
            if row[4] in SIDE_LAYERS:
                strokes.append((SIDE_LAYERS[row[4]], Shape(_mm([(row[5], row[6]), (row[7], row[8])]), row[9] * MIL / 2),
                                f"board {SIDE_LAYERS[row[4]]} line #{row[1]}"))
            else:
                off_copper += 1
            continue
        segments.append(Segment(row[3] or "", index[row[4]], row[9] * MIL, *_mm([(row[5], row[6]), (row[7], row[8])]),
                                len(segments)))
    for row in by_kind.get("ARC", []):  # id, group, net, layer, start, end, sweep in degrees, width
        if row[4] not in index:
            off_copper += 1
            continue
        arcs += 1
        sweep = math.radians(row[9])
        chords = _mm(_arc((row[5], row[6]), (row[7], row[8]), sweep))
        radius = math.dist(chords[0], chords[-1]) / (2 * math.sin(abs(sweep) / 2)) if abs(sweep) > 1e-9 else 0.0
        share = radius * abs(sweep) / (len(chords) - 1) if radius else None
        trace = len(segments)
        segments.extend(Segment(row[3] or "", index[row[4]], row[10] * MIL, a, b, trace, True, share)
                        for a, b in zip(chords, chords[1:]))
    segments = _join_traces(segments)

    edge: list[list[Point]] = []
    for row in by_kind.get("POLY", []):
        points, closed = _path(row[6])
        if row[4] == OUTLINE and len(points) >= 2:
            edge.append(points + points[:1] if closed else points)
        elif row[4] in SIDE_LAYERS and len(points) >= 2:
            strokes.append((SIDE_LAYERS[row[4]], Shape(_mm(points + points[:1] if closed else points), row[5] * MIL / 2),
                            f"board {SIDE_LAYERS[row[4]]} line #{row[1]}"))

    drawn_copper = 0
    for row in by_kind.get("FILL", []):  # id, group, net, layer, line width, ?, [outline, holes...]
        if row[4] == MULTI and paths_of(row) and paths_of(row)[0][0] == "CIRCLE":  # a hole without copper
            _, hx, hy, r = paths_of(row)[0][:4]
            holes.append(((hx * MIL, hy * MIL), 2 * r * MIL, "board"))
        elif row[4] == MULTI and paths_of(row):  # a cut-out of the board
            cut.append(_mm(_path(paths_of(row)[0])[0]))
        rings = [r for path in paths_of(row) if len(r := _path(path)[0]) >= 3] if row[4] in index else []
        if rings:
            # EasyEDA cuts out what goes round the other way than the outline; one that goes round with it stays copper
            shape = Shape(_mm(seamed(rings[0], [r for r in rings[1:] if (signed_area(r) > 0) != (signed_area(rings[0]) > 0)])), filled=True)
            pads.append(Pad("copper shape", str(row[1]), row[3] or None, frozenset({index[row[4]]}), shape, shape.centre(),
                            copper=True))
            drawn_copper += 1

    keepouts = []
    for row in by_kind.get("REGION", []):  # id, group, layer, line width, what it prohibits, [outline]
        ring = _path(row[6][0])[0] if len(row) > 6 and row[6] else []
        # of what a region prohibits (EasyEDA's format pages) only routing keeps copper out: 1 routing and fills, 5 routing.
        # A region that prohibits pours alone (7) or parts (2) is no copper keep-out
        if len(ring) >= 3 and {1, 5} & set(row[5] or ()) and (row[3] in index or row[3] == MULTI):
            keepouts.append((None if row[3] == MULTI else frozenset({index[row[3]]}), Shape(tuple(_mm(ring)), filled=True)))

    rings = _rings(edge)
    # shortcut: cut-outs inside the board (the smaller rings) stay in the stats, the Board has one outline
    outline = _mm(max(rings, key=lambda r: abs(polygon_area(r)))) if rings else ()

    pours = []
    poured = Counter(row[2] for row in by_kind.get("POURED", []))
    for row in by_kind.get("POUR", []):
        ring = _path(row[8][0])[0] if row[8] else []
        if row[4] not in index or len(ring) < 3:
            continue
        # the saved fill (POURED) is not read: makePCB pours this copper itself when a check needs it
        pours.append(Pour(row[3] or None, index[row[4]], poured[row[1]] > 0, "4 spoke", _mm(ring),
                          None, int(row[7] or 0), line_width=float(row[5] or 0.0) * MIL or 0.1))

    rules = {(row[1], row[2]): row[4] for row in reversed(by_kind.get("RULE", [])) if row[3]}
    clearances: dict[int | None, dict[str, float]] = {}
    sizes: dict[int | None, dict[str, float]] = {}
    for (kind, _name), value in rules.items():
        if kind == "1" and len(value) > 1 and value[1] and value[1][0]:
            # the safe-clearance table is a triangle by object kind; its first cell is track to track
            gap = float(value[1][0][0]) * MIL
            clearances[None] = {key: gap for key in ("TraceToTrace", "TraceToVia", "TraceToPad", "TraceToSmd",
                                                     "ViaToVia", "ViaToPad", "ViaToSmd")}
        elif kind == "3" and len(value) > 1:
            sizes[None] = {"MinTrace": float(value[1]) * MIL}
    net_rows = by_kind.get("NET", [])
    halves: dict[str, dict[bool, str]] = {}
    for row in net_rows:  # name, ?, ?, ?, the pair it belongs to, 1 for the pair's positive net
        if len(row) > 6 and row[5]:
            halves.setdefault(str(row[5]), {})[bool(row[6])] = str(row[1])
    diff_pairs = [(pair[True], pair[False], 0.0) for pair in halves.values() if len(pair) == 2]
    stats.update(components=len(parts), bottom_components=bottom_parts, footprints_missing=missing, arc_segments_as_chords=arcs,
                 outline_arcs_as_chords=0, trace_points_with_via=0,
                 lines_off_copper=off_copper, pad_shapes_as_rectangle=unknown, nets=len(net_rows),
                 via_marks_not_drilled=0, copper_shapes=drawn_copper, drc_done=False, design_errors=0,
                 pour_fills_not_read=sum(poured.values()), source="EasyEDA Pro",
                 footprint_copper=drawn_in_footprints,
                 cutouts=cut + [_mm(r) for r in sorted(rings, key=lambda r: abs(polygon_area(r)))[:-1]])
    return Board(
        path=given, source_sha256=project.sha256, outline=outline, layers=layers, layer_names=layer_names,
        pads=pads, segments=segments, turns=[], pours=pours, texts=texts, strokes=strokes, holes=holes,
        ratlines=0, ratline_ends=[], clearances=clearances, silk_clearance=None, class_clearance=None,
        stats=stats, sizes=sizes, parts=parts, footprints=footprints, diff_pairs=diff_pairs, keepouts=keepouts,
    )


def _join_traces(segments: list[Segment]) -> list[Segment]:
    """EasyEDA saves every straight run on its own, in any order and either way round; runs of a net that meet end to
    end are one trace. The gates read a trace's ends off its first and last segment and its bends off neighbours, so
    its runs come out head to tail, and two files with the same tracks give the same traces in the same order."""
    def node(seg: Segment, p: Point) -> tuple[str, float, float]:
        return seg.net, round(p[0], 4), round(p[1], 4)

    for seg in segments:
        seg.a, seg.b = sorted((seg.a, seg.b))
    runs = sorted(segments, key=lambda s: (s.net, s.a, s.b, s.layer, s.width, s.arc, s.arc_length or 0.0))
    ends: dict[tuple[str, float, float], list[int]] = {}
    for i, seg in enumerate(runs):
        for p in (seg.a, seg.b):
            ends.setdefault(node(seg, p), []).append(i)
    # two runs: a plain corner or a layer change; three and more is a branch, where traces part
    joint = {at for at, met in ends.items() if len(met) == 2}
    free = [(i, p) for i, seg in enumerate(runs) for p in (seg.a, seg.b) if node(seg, p) not in joint]
    left = set(range(len(runs)))
    out: list[Segment] = []
    trace = 0
    for i, p in free + [(i, seg.a) for i, seg in enumerate(runs)]:  # what has no free end is a ring
        if i not in left:
            continue
        step: int | None = i
        while step is not None:
            left.remove(step)
            seg = runs[step]
            if node(seg, seg.a) != node(seg, p):
                seg.a, seg.b = seg.b, seg.a
            seg.trace, p = trace, seg.b
            out.append(seg)
            step = next((j for j in ends[node(seg, p)] if j in left), None) if node(seg, p) in joint else None
        trace += 1
    return out


GRID = 0.254  # a sheet's unit, 0.01 inch, in mm
TOUCH = 1e-3  # sheet units: the points compared are rounded to 0.001, which parts off the grid do not lie on
PART, POWER, PORT = 2, 18, 19  # symbolType: a component, a power or ground flag, a named net port
PIN_SHAPES = {"NONE": 0, "CLOCK": 1, "INVERTED": 2, "INVERTED_CLOCK": 3}
PIN_KINDS = {"IN": "Input", "OUT": "Output", "BI": "Bidirectional", "Passive": "Passive", "Power": "Power"}


def _symbol(rows: Rows) -> tuple[int, dict[str, list[tuple[list[Any], dict[str, Any]]]]]:
    """A symbol's kind and its pins by section: {section name: [(pin row, {attribute: value})]}."""
    kind = next((int(r[1].get("symbolType", PART)) for r in rows if r[0] == "HEAD" and isinstance(r[1], dict)), PART)
    sections: dict[str, list[tuple[list[Any], dict[str, Any]]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    section = ""
    for row in rows:
        if row[0] == "PART":
            section = str(row[1] or "")
        elif row[0] == "PIN":
            by_id[row[1]] = {}
            sections.setdefault(section, []).append((row, by_id[row[1]]))
        elif row[0] == "ATTR" and row[2] in by_id:
            by_id[row[2]][row[3]] = row[4]
    return kind, sections


def _sheets_of(project: Project, name: str | None) -> list[str]:
    """The sheets of the schematic that belongs to the board `name` (every sheet when the project has one board)."""
    if len(project.boards) <= 1:
        return sorted(project.sheets, key=lambda k: (len(k), k))
    board = _board_key(project, name)
    if board in project.pairs:
        return sorted((k for k in project.sheets if k.startswith(project.pairs[board] + "/")), key=lambda k: (len(k), k))
    # the project database does not say which sheets a board is made from: those most of whose parts are on it
    rows = project.boards[board]
    on_board = {row[8] for row in rows if row[0] == "ATTR" and row[7] == "Designator"}
    chosen: dict[str, list[str]] = {}  # schematic -> its sheets; one is the board's, two may both have a U1
    shared: Counter[str] = Counter()
    for key, sheet in project.sheets.items():
        named = {row[4] for row in sheet if row[0] == "ATTR" and row[3] == "Designator" and row[4]}
        if named and 2 * len(named & on_board) >= len(named):
            schematic = key.rpartition("/")[0]
            chosen.setdefault(schematic, []).append(key)
            shared[schematic] += len(named & on_board)
    return sorted(chosen[max(shared, key=lambda s: shared[s])], key=lambda k: (len(k), k)) if shared else []


def read_schematic(path: Path, *, name: str | None = None) -> Schematic:
    """The sheets of an EasyEDA Pro project as one schematic; `name` is the board whose schematic is wanted when
    the project holds several. The file names a net only on its wires and flags; which pin is on which net is
    worked out here from where the pins and wires lie."""
    path, name = _named(path, name)
    project = load(path)
    chosen = _sheets_of(project, name)
    if not chosen:
        raise ValueError(f"{path} holds no schematic sheet" + (f" for the board {name!r}" if name else ""))
    sheets: dict[str, Sheet] = {}
    parts: dict[str, Part] = {}
    patterns: dict[str, tuple[str, dict[str, str]]] = {}
    pad_places: dict[str, dict[str, Point]] = {}
    no_symbol: list[str] = []
    for_board: dict[bool, set[str]] = {True: set(), False: set()}
    flipped = 0
    # one electrical node per pin and per wire; `name` holds what the drawing calls a node
    parent: dict[Any, Any] = {}
    name: dict[Any, str] = {}

    def find(node: Any) -> Any:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def join(a: Any, b: Any) -> None:
        parent[find(a)] = find(b)

    drawn: list[tuple[str, Any, tuple[Point, Point]]] = []  # sheet, wire node, one straight run in mm
    placed: dict[tuple[str, str], str] = {}  # sheet, a part's id in the file -> its id here
    for number, key in enumerate(chosen):
        sheet = str(number)
        rows = project.sheets[key]
        sheets[sheet] = Sheet(sheet, project.names.get(key, key), None)
        attrs: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row[0] == "ATTR":
                attrs.setdefault(row[2], {})[row[3]] = row[4]
        tips: dict[tuple[float, float], list[Any]] = {}
        for comp in (r for r in rows if r[0] == "COMPONENT"):
            cid, section, x, y, rot, mirror = comp[1], str(comp[2] or ""), comp[3], comp[4], comp[5] or 0.0, bool(comp[6])
            mine = attrs.get(cid, {})
            device = project.devices.get(str(mine.get("Device") or ""), {})
            source = project.symbols.get(str(mine.get("Symbol") or device.get("Symbol") or ""))
            if source is None:
                no_symbol.append(str(mine.get("Designator") or cid))
                continue
            kind, sections = _symbol(source)
            if kind not in (PART, POWER, PORT):
                continue  # the sheet's frame, a drawing
            if kind == PART:
                keep = str(mine.get("Convert to PCB") or device.get("Convert to PCB") or "").lower() != "no"
                for_board[keep].add(str(mine.get("Designator") or cid))
            net_name = flag_name(project, mine, source) if kind != PART else ""
            footprint = str(mine.get("Footprint") or device.get("Footprint") or "")
            part = Part(str(len(parts) + 1), str(mine.get("Designator") or net_name or cid), sheet, kind != PART,
                        str(mine.get("Symbol") or device.get("Symbol") or ""), section, str(mine.get("Value") or device.get("Value") or ""),
                        str(mine.get("Name") or device.get("Name") or project.names.get(str(mine.get("Device")), "")),
                        (x * GRID, y * GRID), pattern=footprint if kind == PART else "",
                        library_pin_count=sum(len(v) for v in sections.values()))
            parts[part.id] = part
            placed[sheet, cid] = part.id
            flipped += mirror and bool(rot)
            # a mirrored symbol is turned first and then mirrored left to right: the same as mirroring it and
            # turning it the other way (every pin of a real sheet lands on the net its board names this way)
            turn = math.radians(-rot if mirror else rot)
            for row, facts in sections.get(section) or next(iter(sections.values()), []):
                # the point a wire lands on is the pin's own x, y; its line runs `length` from there into the symbol
                tip = transform((row[4], row[5]), at=(x, y), angle=turn, flip_x=mirror)
                reach = math.radians(row[7] or 0.0)
                base = transform((row[4] + row[6] * math.cos(reach), row[5] + row[6] * math.sin(reach)),
                                 at=(x, y), angle=turn, flip_x=mirror)
                pin = Pin(part, len(part.pins), str(facts.get("NUMBER") or ""), str(facts.get("NAME") or ""), None,
                          (base[0] * GRID, base[1] * GRID), (tip[0] * GRID, tip[1] * GRID), power=kind == POWER,
                          kind=PIN_KINDS.get(str(facts.get("Pin Type")), ""), pad=str(facts.get("NUMBER") or ""))
                part.pins.append(pin)
                node = ("pin", part.id, pin.index)
                find(node)
                tips.setdefault((round(tip[0], 3), round(tip[1], 3)), []).append(node)
                if net_name:
                    name[node] = net_name
            if kind == PART and footprint in project.footprints and footprint not in patterns:
                pads = [r for r in project.footprints[footprint] if r[0] == "PAD"]
                patterns[footprint] = (project.names.get(footprint, ""), {str(r[5]): str(r[5]) for r in pads})
                pad_places[footprint] = {str(r[5]): (r[6] * MIL, r[7] * MIL) for r in pads}
        runs: list[tuple[Any, Point, Point]] = []
        for wire in (r for r in rows if r[0] == "WIRE"):
            node = ("wire", sheet, wire[1])
            find(node)
            label = str(attrs.get(wire[1], {}).get("NET") or "")
            if label:
                name[node] = label
            for x1, y1, x2, y2 in wire[2]:
                runs.append((node, (x1, y1), (x2, y2)))
                drawn.append((sheet, node, ((x1 * GRID, y1 * GRID), (x2 * GRID, y2 * GRID))))
        for point, nodes in tips.items():
            for other in nodes[1:]:  # pins that lie tip on tip
                join(nodes[0], other)
            for node, a, b in runs:
                if point_segment_distance(point, a, b) < TOUCH:
                    join(nodes[0], node)
        ends: dict[tuple[float, float], Any] = {}
        for node, a, b in runs:  # two wires meet where an end of one lies on the other
            for p in (a, b):
                join(node, ends.setdefault((round(p[0], 3), round(p[1], 3)), node))
        for node, a, b in runs:
            for point, other in ends.items():
                if find(other) != find(node) and point_segment_distance(point, a, b) < TOUCH:
                    join(node, other)
    # nodes of one name are one net, on every sheet
    named: dict[str, Any] = {}
    for node, label in name.items():
        join(node, named.setdefault(label, node))
    groups: dict[Any, list[Any]] = {}
    for node in list(parent):
        groups.setdefault(find(node), []).append(node)
    title = {find(node): label for node, label in sorted(name.items(), key=lambda kv: str(kv[0]), reverse=True)}
    nets: list[Net] = []
    records: dict[str, list[tuple[str, str]]] = {}  # net -> sheet and id of its wires in the file
    unnamed = 0
    order = sorted(groups.items(), key=lambda kv: (title.get(kv[0], "~"), sorted(map(str, kv[1]))))
    for root, nodes in order:
        pins = sorted((n[1], n[2]) for n in nodes if n[0] == "pin")
        wires = [(sheet, run) for sheet, node, run in drawn if find(node) == root]
        if root not in title and (not pins or (len(pins) == 1 and not wires)):
            continue  # a pin nothing reaches has no net
        if root not in title:
            unnamed += 1
        net = Net(str(len(nets) + 1), title.get(root) or f"$N{unnamed}", [(part, index) for part, index in pins], [])
        records[net.name] = [(n[1], n[2]) for n in nodes if n[0] == "wire"]
        for part, index in pins:
            parts[part].pins[index].net = net.name
        for sheet, run in wires:
            ends2 = []
            for p in run:
                on_pin = next(((part, index) for part, index in pins
                               if parts[part].sheet == sheet and math.dist(parts[part].pins[index].tip, p) < 1e-6), None)
                other = next((i for i, (s2, r2) in enumerate(wires) if s2 == sheet and r2 is not run and
                              point_segment_distance(p, *r2) < 1e-6), None)
                ends2.append(WireEnd("Pin", int(on_pin[0]), on_pin[1], None) if on_pin else
                             WireEnd("Wire", other, None, None) if other is not None else WireEnd("Free", None, None, None))
            net.wires.append(Wire(net.name, net.id, len(net.wires), sheet, run, (ends2[0], ends2[1])))
        nets.append(net)
    supply = frozenset(p.pins[0].net for p in parts.values() if p.port and p.pins and p.pins[0].power and p.pins[0].net)
    stats = {"shapes_as_bounding_box": Counter(), "parts_flipped_and_rotated": flipped, "pin_numbers_not_modelled": 0,
             "default_font_pt": 0.0, "parts_without_symbol": no_symbol, "ambiguous_records": [], "unnamed_nets": unnamed,
             "wire_records": records, "part_records": placed,
             "source": "EasyEDA Pro", "not_for_board": sorted(for_board[False] - for_board[True])}
    return Schematic(path, project.sha256, sheets, parts, nets, [], [], [], supply, frozenset(), stats,
                     patterns=patterns, pad_places=pad_places)
