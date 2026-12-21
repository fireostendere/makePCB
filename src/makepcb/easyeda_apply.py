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
import json
import math
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any

from . import easyeda_pro
from .cleanup import apply
from .easyeda_pro import MIL, copper_layers
from .placement import _turn

TOLERANCE = 2e-3  # mm: a saved coordinate against one that went through the board model


def _document(path: Path, name: str | None) -> tuple[str, str, bool]:
    """(key, text, packed) of the board document."""
    project = easyeda_pro.load(path)
    key = easyeda_pro._board_key(project, name)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            return key, archive.read(f"PCB/{key}.epcb").decode("utf-8"), False
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        text = db.execute("select dataStr from documents where uuid = ?", (key,)).fetchone()[0]
    finally:
        db.close()
    packed = text.startswith("base64")
    return key, gzip.decompress(base64.b64decode(text[6:])).decode("utf-8") if packed else text, packed


def _save(source: Path, destination: Path, key: str, text: str, packed: bool) -> None:
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as old, zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as new:
            for item in old.infolist():
                new.writestr(item, text.encode("utf-8") if item.filename == f"PCB/{key}.epcb" else old.read(item.filename))
        return
    shutil.copyfile(source, destination)
    db = sqlite3.connect(destination)
    try:
        data = "base64" + base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii") if packed else text
        db.execute("update documents set dataStr = ? where uuid = ?", (data, key))
        db.commit()
    finally:
        db.close()


def rewrite(text: str, edits: list[dict[str, Any]]) -> str:
    """The board document with the edits made, row by row; rows no edit names are kept byte for byte."""
    lines = text.splitlines()
    rows: list[Any] = []
    start = 0
    for i, line in enumerate(lines):
        row = json.loads(line) if line.strip().startswith("[") else None
        rows.append(row)
        if row and row[0] == "DOCTYPE":
            start = i  # the board itself is the last document of the file
    live = [i for i in range(start, len(lines)) if rows[i]]
    index, names = copper_layers([rows[i] for i in live if rows[i][0] == "LAYER"])
    layer_id = {names[place]: layer for layer, place in index.items()}
    last = max((int(str(rows[i][1])[1:]) for i in live if isinstance(rows[i][1], str) and str(rows[i][1])[1:].isdigit()
                and str(rows[i][1]).startswith("e")), default=0)
    gone: set[int] = set()
    added: list[list[Any]] = []

    def new_id() -> str:
        nonlocal last
        last += 1
        return f"e{last}"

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
            about, deg, dx, dy = tuple(edit["about"]), edit.get("rotate", 0.0), edit["dx"], edit["dy"]
            for i in live:
                row = rows[i]
                if row[0] == "COMPONENT" and row[1] == part:
                    x, y = _turn((row[4] * MIL, row[5] * MIL), about, deg, dx, dy)
                    row[4], row[5], row[6] = mil(x), mil(y), ((row[6] or 0) + deg) % 360
                elif row[0] == "ATTR" and row[3] == part and row[5] is not None and row[6] is not None:
                    x, y = _turn((row[5] * MIL, row[6] * MIL), about, deg, dx, dy)
                    row[5], row[6] = mil(x), mil(y)
                else:
                    continue
                lines[i] = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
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
    kept = [line for i, line in enumerate(lines) if i not in gone]
    kept += [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in added if row]
    return "\n".join(kept) + ("\n" if text.endswith("\n") else "")


def _copper(board: Any) -> tuple[list[Any], list[Any], list[Any]]:
    r = lambda p: (round(p[0], 2), round(p[1], 2))  # noqa: E731
    return (sorted((s.net, s.layer, *sorted((r(s.a), r(s.b))), round(s.width, 3)) for s in board.segments),
            sorted((p.net or "", r(p.at), round(p.hole, 3)) for p in board.pads if p.via),
            sorted((p.owner, p.number, r(p.at)) for p in board.pads if p.part))


def write_edits(source: Path, edits: list[dict[str, Any]], destination: Path) -> None:
    """`source` may name one board as project.eprj#PCB1. Raises ValueError and leaves no file when the copy read
    back is not the board the edits describe."""
    real, name = easyeda_pro._named(source, None)
    if real.suffix.lower() == ".epro2":
        raise ValueError("an .epro2 archive is read, not written: export the project from EasyEDA Pro as .epro")
    if destination.resolve() == real.resolve():
        raise ValueError("the source project is never written: give another --out")
    before = hashlib.sha256(real.read_bytes()).hexdigest()
    key, text, packed = _document(real, name)
    _save(real, destination, key, rewrite(text, edits), packed)
    try:
        if hashlib.sha256(real.read_bytes()).hexdigest() != before:
            raise ValueError("the source project changed while it was read")
        wanted = _copper(apply(easyeda_pro.read_board(source), edits))
        found = _copper(easyeda_pro.read_board(destination, name=name))
        for what, a, b in zip(("tracks", "vias", "pads"), wanted, found):
            if a != b:
                odd = [x for x in a if x not in b][:3] + [x for x in b if x not in a][:3]
                raise ValueError(f"the written project's {what} are not the proposal's: {odd}")
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-easyeda-apply", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path, help="EasyEDA Pro .epro or .eprj; project.eprj#BOARD names one board")
    parser.add_argument("plan", type=Path, help="a makepcb.edits.v1 proposal made from this very project")
    parser.add_argument("--out", type=Path, required=True, help="the copy to write; never the project itself")
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        real, _name = easyeda_pro._named(args.project, None)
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
