"""Write a makepcb.edits.v1 proposal into a copy of an EasyEDA Pro project.

The source is never changed. The copy is read back and must hold exactly the board the proposal describes,
or it is deleted. Poured copper saved in the project is left as it was: rebuild the pours in EasyEDA after
opening the copy.

  makepcb-easyeda-apply project.eprj#PCB1 plan.json --out edited.eprj
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import itertools
import json
import math
import os
import secrets
import shutil
import sqlite3
import sys
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from easyeda_conv import easyeda_history, easyeda_pro
from .cleanup import apply
from easyeda_conv.easyeda_pro import MIL, copper_layers
from .placement import _turn

TOLERANCE = 2e-3  # mm: a saved coordinate against one that went through the board model


def _member(archive: zipfile.ZipFile, key: str) -> str:
    """The archive's file that holds the board: the stream of an .epro2, the board's own file of an .epro."""
    stream = sorted(n for n in archive.namelist() if n.endswith(".epru"))
    return stream[0] if stream else f"PCB/{key}.epcb"


def _save(source: Path, destination: Path, project: easyeda_pro.Project, key: str, edits: list[dict[str, Any]]) -> None:
    streamed = key in project.records
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as old, zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as new:
            member = _member(old, key)
            text = old.read(member).decode("utf-8")
            text = text.rstrip("\n") + "\n" + records(project, key, edits) if streamed else rewrite(text, edits)
            for item in old.infolist():
                new.writestr(item, text.encode("utf-8") if item.filename == member else old.read(item.filename))
        return
    shutil.copyfile(source, destination)
    db = sqlite3.connect(destination)
    try:
        if streamed:  # one more save after the last one, as the editor adds its own; nothing saved before is touched
            easyeda_history.append(db, records(project, key, edits), secrets.token_hex(16), secrets.token_bytes(16))
        else:
            text = db.execute("select dataStr from documents where uuid = ?", (key,)).fetchone()[0]
            packed = text.startswith("base64")
            if packed:
                text = gzip.decompress(base64.b64decode(text[6:])).decode("utf-8")
            text = rewrite(text, edits)
            if packed:
                text = "base64" + base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii")
            db.execute("update documents set dataStr = ? where uuid = ?", (text, key))
        db.commit()
    finally:
        db.close()


def records(project: easyeda_pro.Project, key: str, edits: list[dict[str, Any]]) -> str:
    """The edits as records to put after a stream: what is removed, what is new, and the parts that moved."""
    head, before = project.records[key]
    rows = project.boards[key]
    gone, added, moved = _change(rows, edits, lambda: secrets.token_hex(8))
    now = int(time.time() * 1000)
    ticket = project.ticket
    body: list[str] = []

    def put(kind: str, ident: str, fields: dict[str, Any] | None) -> None:
        nonlocal ticket
        ticket += 1
        start = json.dumps({"type": kind, "ticket": ticket, "id": ident}, ensure_ascii=False, separators=(",", ":"))
        body.append(f"{start}||" + ("" if fields is None else json.dumps(fields, ensure_ascii=False, separators=(",", ":"))) + "|")

    for i in sorted(gone):
        put(rows[i][0], rows[i][1], None)
    common = {"partitionId": "", "groupId": 0}
    for row in added:
        if row[0] == "LINE":
            put("LINE", row[1], {**common, "netName": row[3], "layerId": row[4], "startX": row[5], "startY": row[6],
                                 "endX": row[7], "endY": row[8], "width": row[9], "locked": False, "zIndex": -1})
        else:
            put("VIA", row[1], {**common, "netName": row[3], "ruleName": "", "centerX": row[5], "centerY": row[6],
                                "holeDiameter": row[7], "viaDiameter": row[8], "viaType": "NORMAL", "topSolderExpansion": None,
                                "bottomSolderExpansion": None, "locked": False, "zIndex": -1, "unusedInnerLayers": []})
    for i in sorted(moved):
        row = rows[i]
        x, y, angle = (row[4], row[5], row[6]) if row[0] == "COMPONENT" else (row[5], row[6], row[17])
        put(row[0], row[1], {**before[(row[0], str(row[1]))][1], "x": x, "y": y, "angle": angle})
    opening = json.dumps({"type": "DOCHEAD", "ticket": ticket + 1}, separators=(",", ":"))
    head = {**head, "client": secrets.token_hex(8), "updateTime": now, "version": str(now)}
    edit = {"type": "EDIT_HEAD"}
    return "\n".join([f"{json.dumps(edit, separators=(',', ':'))}||" + json.dumps(
        {**{"uuid": "", "username": "", "nickname": ""}, **{k: v for k, v in (head.get("user") or {}).items() if k != "avatar"},
         "updateTime": now}, ensure_ascii=False, separators=(",", ":")) + "|",
        f"{opening}||{json.dumps(head, ensure_ascii=False, separators=(',', ':'))}|", *body]) + "\n"


def rewrite(text: str, edits: list[dict[str, Any]]) -> str:
    """The board document with the edits made, row by row; rows no edit names are kept byte for byte."""
    lines = text.removesuffix("\n").split("\n")
    rows: list[Any] = []
    start = 0  # the board itself is the last document of the file
    for i, line in enumerate(lines):
        row = json.loads(line) if line.strip().startswith("[") else None
        rows.append(row)
        if row and row[0] == "DOCTYPE":
            start = i
    last = max((int(str(row[1])[1:]) for row in rows[start:] if row and isinstance(row[1], str)
                and row[1].startswith("e") and row[1][1:].isdigit()), default=0)
    ids = itertools.count(last + 1)
    gone, added, moved = _change(rows, edits, lambda: f"e{next(ids)}", start)
    for i in moved:
        lines[i] = json.dumps(rows[i], ensure_ascii=False, separators=(",", ":"))
    kept = [line for i, line in enumerate(lines) if i not in gone]
    kept += [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in added]
    return "\n".join(kept) + ("\n" if text.endswith("\n") else "")


def _change(rows: list[Any], edits: list[dict[str, Any]], new_id: Callable[[], str],
            start: int = 0) -> tuple[set[int], list[list[Any]], set[int]]:
    """Make the edits on a board's rows from `start` on: (rows removed, rows to add, rows changed in place)."""
    live = [i for i in range(start, len(rows)) if rows[i]]
    index, names = copper_layers([rows[i] for i in live if rows[i][0] == "LAYER"])
    layer_id = {names[place]: layer for layer, place in index.items()}
    gone: set[int] = set()
    added: list[list[Any]] = []
    moved: set[int] = set()

    def mil(v: float) -> float:
        return round(v / MIL, 4)

    def same(a: tuple[float, float], x: float, y: float) -> bool:
        return math.dist(a, (x * MIL, y * MIL)) <= TOLERANCE

    def drop_run(net: str, layer: str, points: list[Any], what: str) -> None:
        for a, b in zip(points, points[1:]):
            a, b = tuple(a), tuple(b)
            hit = next((i for i in live if i not in gone and rows[i][0] == "LINE" and (rows[i][3] or "") == net
                        and rows[i][4] == layer_id[layer]
                        and ((same(a, rows[i][5], rows[i][6]) and same(b, rows[i][7], rows[i][8]))
                             or (same(b, rows[i][5], rows[i][6]) and same(a, rows[i][7], rows[i][8])))), None)
            if hit is None:
                hit = next((k for k, row in enumerate(added) if row and row[0] == "LINE" and row[3] == net
                            and row[4] == layer_id[layer] and {(row[5], row[6]), (row[7], row[8])}
                            == {(mil(a[0]), mil(a[1])), (mil(b[0]), mil(b[1]))}), None)
                if hit is None:
                    raise ValueError(f"{what} of {net} on {layer}: no track from {a} to {b} in the project")
                added[hit] = []
            else:
                gone.add(hit)

    def lay(net: str, layer: str, a: Any, b: Any, width: float) -> None:
        added.append(["LINE", new_id(), 0, net, layer_id[layer], mil(a[0]), mil(a[1]), mil(b[0]), mil(b[1]), mil(width), 0])

    for edit in edits:
        op = edit.get("op")
        if op == "move":
            hit = next((i for i in live if rows[i][0] == "ATTR" and len(rows[i]) > 8 and rows[i][7] == "Designator"
                        and rows[i][8] == edit["ref"]), None)
            if hit is None:
                raise ValueError(f"move of {edit['ref']}: no such part in the project")
            part = rows[hit][3]
            under = any(rows[i][0] == "COMPONENT" and rows[i][1] == part and rows[i][3] == easyeda_pro.BOTTOM for i in live)
            about, deg, dx, dy = tuple(edit["about"]), edit.get("rotate", 0.0), edit["dx"], edit["dy"]
            for i in live:
                row = rows[i]
                if row[0] == "COMPONENT" and row[1] == part:
                    x, y = _turn((row[4] * MIL, row[5] * MIL), about, deg, dx, dy)
                    row[4], row[5], row[6] = mil(x), mil(y), ((row[6] or 0) + deg) % 360
                elif row[0] == "ATTR" and row[3] == part and row[5] is not None and row[6] is not None:
                    x, y = _turn((row[5] * MIL, row[6] * MIL), about, deg, dx, dy)
                    row[5], row[6] = mil(x), mil(y)
                    if len(row) > 17:  # a mark under the board is mirrored: it turns the other way
                        row[17] = (row[17] or 0) + (-deg if under else deg)
                else:
                    continue
                moved.add(i)
        elif op == "add":
            points, layers = edit["points"], edit["layers"]
            layers = [names[x] if isinstance(x, int) else x for x in layers]
            for (a, b), layer in zip(zip(points, points[1:]), layers):
                lay(edit["net"], layer, a, b, edit["width"])
            spots = edit["vias"] if "vias" in edit else \
                [points[k + 1] for k in range(len(layers) - 1) if layers[k] != layers[k + 1]]
            for at in spots:
                added.append(["VIA", new_id(), 0, edit["net"], "", mil(at[0]), mil(at[1]), mil(edit["via"]["drill"]),
                              mil(edit["via"]["pad"]), 0, None, None, 0, []])
        elif op == "remove":
            if edit.get("points"):
                drop_run(edit["net"], edit["layer"], edit["points"], "remove")
            for at in edit.get("vias", []):
                hit = next((i for i in live if i not in gone and rows[i][0] == "VIA" and (rows[i][3] or "") == edit["net"]
                            and same(tuple(at), rows[i][5], rows[i][6])), None)
                if hit is None:
                    raise ValueError(f"remove of {edit['net']}: no via at {at} in the project")
                gone.add(hit)
        elif op is None:
            drop_run(edit["net"], edit["layer"], edit["old"], "edit")
            for a, b in zip(edit["new"], edit["new"][1:]):
                lay(edit["net"], edit["layer"], a, b, edit["width"])
        else:
            raise ValueError(f"unknown edit {op!r}")
    return gone, [row for row in added if row], moved


def _copper(board: Any) -> tuple[list[Any], list[Any], list[Any]]:
    """Tracks, vias and the parts' pads: what each is, and its points, a size among them as (size, 0)."""
    return ([((s.net, s.layer), (s.a, (s.width, 0.0), s.b)) for s in board.segments],
            [((p.net or "",), (p.at, (p.hole, 0.0), p.at)) for p in board.pads if p.via],
            [((p.owner, p.number), (p.at,)) for p in board.pads if p.part])


def _differ(wanted: list[Any], found: list[Any]) -> list[Any]:
    """What only one of the two holds. What an edit laid went through the file's unit and back, so it is measured:
    rounded, a point halfway between two steps would fall to either."""
    left: dict[Any, list[Any]] = defaultdict(list)
    for what, points in (Counter(found) - Counter(wanted)).elements():
        left[what].append(points)
    odd = []
    for what, points in (Counter(wanted) - Counter(found)).elements():
        hit = next((other for other in left[what] if any(all(math.dist(p, q) <= TOLERANCE for p, q in zip(points, way))
                                                         for way in (other, other[::-1]))), None)
        if hit is None:
            odd.append((what, points))
        else:
            left[what].remove(hit)
    return odd + [(what, points) for what, rest in left.items() for points in rest]


def write_edits(source: Path, edits: list[dict[str, Any]], destination: Path) -> None:
    """`source` may name one board as project.eprj#PCB1. Raises ValueError and leaves no file when the copy read
    back is not the board the edits describe; a file that stood at `destination` is then still the old one."""
    real, name = easyeda_pro._named(source, None)
    if destination.resolve() == real.resolve() or destination.exists() and destination.samefile(real):
        raise ValueError("the source project is never written: give another --out")
    before = hashlib.sha256(real.read_bytes()).hexdigest()
    project = easyeda_pro.load(real)
    key = easyeda_pro._board_key(project, name)
    draft = destination.with_name(f".{secrets.token_hex(6)}{destination.suffix}")
    try:
        _save(real, draft, project, key, edits)
        if hashlib.sha256(real.read_bytes()).hexdigest() != before:
            raise ValueError("the source project changed while it was read")
        wanted = _copper(apply(easyeda_pro.read_board(source), edits))
        found = _copper(easyeda_pro.read_board(draft, name=name))
        for what, a, b in zip(("tracks", "vias", "pads"), wanted, found):
            if odd := _differ(a, b):
                raise ValueError(f"the written project's {what} are not the proposal's: {odd[:3]}")
        os.replace(draft, destination)
    finally:
        draft.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-easyeda-apply", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path, help="EasyEDA Pro .epro, .epro2, .eprj or .eprj2, no .eprj3; project.eprj#BOARD names one board")
    parser.add_argument("plan", type=Path, help="a makepcb.edits.v1 proposal made from this very project")
    parser.add_argument("--out", type=Path, required=True, help="the copy to write; never the project itself")
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        real, _name = easyeda_pro._named(args.project, None)
        if real.suffix.lower() == ".eprj3":
            raise ValueError("an .eprj3 project is a folder of files and is only read here: have it as .eprj2 or .epro2 and plan from that")
        if plan.get("schema") != "makepcb.edits.v1" or not isinstance(plan.get("edits"), list):
            raise ValueError("the plan is not a makepcb.edits.v1 proposal")
        if plan.get("source_sha256") != hashlib.sha256(real.read_bytes()).hexdigest():
            raise ValueError("the plan was made from another revision of this project")
        if not plan["edits"]:
            raise ValueError("the plan holds no edit: nothing to write")
        write_edits(args.project, plan["edits"], args.out)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"written": str(args.out), "edits": len(plan["edits"]),
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      "next": "open the copy in EasyEDA Pro, rebuild the copper pours, run its DRC"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
