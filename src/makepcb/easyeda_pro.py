"""EasyEDA Pro projects read into the same Board the DipTrace reader gives.

A project is a set of documents, each a list of JSON rows (``["LINE", id, ...]``). It is saved as an
``.epro`` archive (one file per document) or as the editor's own ``.eprj`` database (one row per
document). Lengths in a board are mil with Y up; everything here is turned into mm.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import sqlite3
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .board_reader import Board, BoardText, Pad, Pour, Segment
from .geom import Point, Shape, transform

SUFFIXES = (".epro", ".eprj")
MIL = 0.0254
ARC_STEP = math.radians(15)  # an arc is laid as chords no longer than this turn
TOP, BOTTOM, OUTLINE, MULTI = 1, 2, 11, 12
SIDE_LAYERS = {3: "Top Silk", 4: "Bottom Silk", 9: "Top Assy", 10: "Bottom Assy"}
FLIP = {1: 2, 2: 1, 3: 4, 4: 3, 5: 6, 6: 5, 7: 8, 8: 7, 9: 10, 10: 9}

Rows = list[list[Any]]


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


def _rows(text: str) -> Rows:
    if text.startswith("base64"):  # the editor's database packs a document: gzip, then base64 behind this word
        text = gzip.decompress(base64.b64decode(text[6:])).decode("utf-8")
    rows = []
    for line in text.splitlines():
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
        finally:
            db.close()
        return project
    if not zipfile.is_zipfile(path):
        raise ValueError(f"{path}: not an EasyEDA Pro project (.epro archive or .eprj database)")
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if "project.json" not in names:
            raise ValueError(f"{path}: no project.json; this EasyEDA archive is not the .epro export")
        index = json.loads(archive.read("project.json"))
        for uuid, title in (index.get("pcbs") or {}).items():
            project.names[uuid] = title if isinstance(title, str) else str(title)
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
        steps = 24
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
    steps = max(2, math.ceil(abs(sweep) / ARC_STEP))
    inner = [(centre[0] + radius * math.cos(start + sweep * k / steps),
              centre[1] + radius * math.sin(start + sweep * k / steps)) for k in range(1, steps)]
    return [a, *inner, b]


def _mm(points: list[Point]) -> tuple[Point, ...]:
    return tuple((x * MIL, y * MIL) for x, y in points)


def _pad_outline(shape: list[Any] | None, unknown: Counter[str]) -> list[Point] | tuple[Point, Point, float]:
    """Local outline in mil: a polygon, or (p, q, radius) for a round or obround land."""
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
    return [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]


def _attrs(rows: Rows) -> dict[str, dict[str, Any]]:
    """Attribute rows of a board by their owner: {component id: {key: value}}."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row[0] == "ATTR" and len(row) > 8:
            found.setdefault(row[3] or "", {})[row[7]] = row[8]
    return found


def read_board(path: Path, *, name: str | None = None) -> Board:
    """The board of an EasyEDA Pro project; `name` picks one when the project holds several."""
    project = load(path)
    if not project.boards:
        raise ValueError(f"{path} holds no board")
    wanted = [k for k in project.boards if name in (None, k, project.names.get(k))]
    if len(wanted) != 1:
        titles = sorted(project.names.get(k, k) for k in project.boards)
        raise ValueError(f"{path} holds {len(project.boards)} boards {titles}; name one of them")
    # a board file may open with footprints changed on this board alone, each a document of its own
    # whose HEAD names the part it belongs to ("<board id>_<component id>"); the board comes last
    own_footprints: dict[str, Rows] = {}
    rows: Rows = []
    for row in project.boards[wanted[0]]:
        if row[0] == "DOCTYPE":
            rows = []
        elif row[0] == "HEAD" and isinstance(row[1], dict) and "_" in str(row[1].get("uuid", "")):
            own_footprints[str(row[1]["uuid"]).rpartition("_")[2]] = rows
        rows.append(row)
    by_kind: dict[str, Rows] = {}
    for row in rows:
        by_kind.setdefault(row[0], []).append(row)

    # copper layers, top first: Top, the inner ones the board uses, Bottom
    used = {row[1] for row in by_kind.get("LAYER", []) if row[2] in ("TOP", "BOTTOM") or (row[2] == "SIGNAL" and row[4] & 1)}
    order = [TOP, *sorted(used - {TOP, BOTTOM}), BOTTOM]
    index = {layer: i for i, layer in enumerate(order)}
    layers = list(range(len(order)))
    titles = {row[1]: row[3] for row in by_kind.get("LAYER", [])}
    layer_names = {i: {TOP: "Top", BOTTOM: "Bottom"}.get(layer, titles.get(layer, f"Inner{i}"))
                   for layer, i in index.items()}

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

    def add_pad(row: list[Any], owner: str, number: str, net: str | None, place: Any, turn: float,
                under: bool) -> None:
        layer = FLIP.get(row[4], row[4]) if under else row[4]
        outline = _pad_outline(row[10], unknown)
        own = math.radians(row[8] or 0.0)
        at = place((row[6], row[7]))
        local = lambda p: place(transform(p, at=(row[6], row[7]), angle=own))  # noqa: E731
        if isinstance(outline, tuple):
            p, q, r = outline
            ends = (local(p), local(q))
            shape = Shape(_mm([ends[0]] if ends[0] == ends[1] else list(ends)), r * MIL)
        else:
            shape = Shape(_mm([local(p) for p in outline]), filled=True)
        hole = row[9]
        size = min(float(hole[1]), float(hole[2])) * MIL if hole else 0.0
        at_mm = (at[0] * MIL, at[1] * MIL)
        pads.append(Pad(owner, number, net, copper(layer), shape, at_mm, size, angle=turn + (-own if under else own)))
        if hole:
            holes.append((at_mm, size, owner))

    for comp in by_kind.get("COMPONENT", []):
        cid, layer, x, y, rot = comp[1], comp[3], comp[4], comp[5], comp[6] or 0.0
        mine = attrs.get(cid, {})
        refdes = str(mine.get("Designator") or cid)
        under = layer == BOTTOM
        bottom_parts += under
        turn = math.radians(rot)

        def place(p: Point, at: Point = (x, y), turn: float = turn, under: bool = under) -> Point:
            # a part on the bottom is its footprint mirrored in Y, then turned (118 of 118 pads of a real
            # two-sided board land on their own traces this way, 2 with the mirror in X)
            return transform(p, at=at, angle=turn, flip_y=under)

        device = project.devices.get(str(mine.get("Device") or ""), {})
        parts.append((refdes, str(mine.get("Value") or mine.get("Name") or device.get("Value") or "")))
        footprint = str(mine.get("Footprint") or device.get("Footprint") or "")
        source = own_footprints.get(cid) or project.footprints.get(footprint)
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

    for row in by_kind.get("VIA", []):
        at = (row[5] * MIL, row[6] * MIL)
        hole, size = row[7] * MIL, row[8] * MIL
        pads.append(Pad("via", "", row[3] or None, None, Shape((at,), size / 2), at, hole, via=True))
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
    _join_traces(segments)

    outline: tuple[Point, ...] = ()
    for row in by_kind.get("POLY", []):
        points, closed = _path(row[6])
        if row[4] == OUTLINE and len(points) >= 3 and len(points) > len(outline):
            outline = _mm(points[:-1] if points[0] == points[-1] else points)
        elif row[4] in SIDE_LAYERS and len(points) >= 2:
            strokes.append((SIDE_LAYERS[row[4]], Shape(_mm(points + points[:1] if closed else points), row[5] * MIL / 2),
                            f"board {SIDE_LAYERS[row[4]]} line #{row[1]}"))

    pours = []
    poured = Counter(row[2] for row in by_kind.get("POURED", []))
    for row in by_kind.get("POUR", []):
        ring = _path(row[8][0])[0] if row[8] else []
        if row[4] not in index or len(ring) < 3:
            continue
        # the saved fill (POURED) is not read: makePCB pours this copper itself when a check needs it
        pours.append(Pour(row[3] or None, index[row[4]], poured[row[1]] > 0, "4 spoke", _mm(ring),
                          None, int(row[7] or 0), line_width=float(row[5] or 0.0) * MIL or 0.1))

    rules = {(row[1], row[2]): row[4] for row in by_kind.get("RULE", []) if row[3]}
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
    stats.update(components=len(parts), bottom_components=bottom_parts, footprints_missing=missing, arc_segments_as_chords=arcs,
                 outline_arcs_as_chords=0, trace_points_with_via=0,
                 lines_off_copper=off_copper, pad_shapes_as_rectangle=unknown, nets=len(net_rows),
                 via_marks_not_drilled=0, copper_shapes=0, drc_done=False, design_errors=0,
                 pour_fills_not_read=sum(poured.values()), source="EasyEDA Pro")
    return Board(
        path=path, source_sha256=project.sha256, outline=outline, layers=layers, layer_names=layer_names,
        pads=pads, segments=segments, turns=[], pours=pours, texts=texts, strokes=strokes, holes=holes,
        ratlines=0, ratline_ends=[], clearances=clearances, silk_clearance=None, class_clearance=None,
        stats=stats, sizes=sizes, parts=parts, footprints=footprints,
    )


def _join_traces(segments: list[Segment]) -> None:
    """EasyEDA saves every straight run on its own; runs of a net that meet end to end are one trace."""
    parent = list(range(len(segments)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ends: dict[tuple[str, float, float], list[int]] = {}
    for i, seg in enumerate(segments):
        for p in (seg.a, seg.b):
            ends.setdefault((seg.net, round(p[0], 4), round(p[1], 4)), []).append(i)
    for group in ends.values():
        if len(group) == 2:  # a plain corner or a layer change; three and more is a branch, where traces part
            parent[find(group[0])] = find(group[1])
    ids: dict[int, int] = {}
    for i, seg in enumerate(segments):
        seg.trace = ids.setdefault(find(i), len(ids))
