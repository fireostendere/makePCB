"""The sheets of a KiCad 5 schematic (.sch) as sheets of today's KiCad (.kicad_sch), which kicad-cli can read.

KiCad's program converts them on opening, its command line does not. The symbols go through kicad-cli; the sheets
are written here."""

from __future__ import annotations

import json
import math
import re
import subprocess
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .easyeda_editor import _windows
from .kicad_board import _all, _one
from .native_readback import _TOKEN, parse

SHAPES = {"Input": "input", "Output": "output", "BiDi": "bidirectional", "3State": "tri_state", "UnSpc": "passive",
          "I": "input", "O": "output", "B": "bidirectional", "T": "tri_state", "U": "passive"}
SIDES = {"L": 180, "R": 0, "T": 90, "B": 270}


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


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _mm(mil: str | float) -> str:
    return f"{float(mil) * 0.0254:.4f}".rstrip("0").rstrip(".")


def overbars(text: str) -> str:
    """KiCad 5 switches a bar over the letters on and off with ~, today's KiCad writes ~{letters}."""
    if text == "~" or "~{" in text:
        return text
    out, barred = "", False
    for piece in re.findall(r"~~|~|[ })]|[^~ })]+", text):
        if piece == "~":
            out, barred = out + ("}" if barred else "~{"), not barred
        elif piece == "~~":
            out += "~"
        else:
            if barred and piece in " })":
                out, barred = out + "}", False
            out += piece
    return out + "}" * barred


def _long(stamp: str) -> str:
    """A time stamp of KiCad 5 as the uuid KiCad makes of it."""
    return f"00000000-0000-0000-0000-0000{int(stamp, 16):08x}"


def _placed(matrix: tuple[int, ...]) -> str:
    """The turn and mirror of a symbol whose library frame (y up) lies on the sheet (y down) by `matrix`."""
    for flip in ("", "x", "y"):
        for turn in (0, 90, 180, 270):
            c, s = round(math.cos(math.radians(turn))), round(math.sin(math.radians(turn)))
            sx, sy = -1 if flip == "y" else 1, 1 if flip == "x" else -1
            if (sx * c, -sx * s, sy * s, sy * c) == matrix:
                return f"{turn})" + (f" (mirror {flip})" if flip else "")
    raise ValueError(f"a symbol placed by the matrix {matrix}")


def _symbols(cache: Path, kicad_cli: str, work: Path) -> dict[str, str]:
    """The symbols KiCad 5 kept beside the schematic as records for a sheet, by their names with _ for : and /."""
    if not cache.is_file():
        raise ValueError(f"the symbols of a KiCad 5 schematic lie in {cache.name}, which is not beside it")
    old, new = work / "cache.lib", work / "cache.kicad_sym"
    old.write_bytes(cache.read_bytes())
    show = _windows if kicad_cli.lower().endswith(".exe") else str
    done = subprocess.run([kicad_cli, "sym", "upgrade", "-o", show(new), show(old)], capture_output=True, stdin=subprocess.DEVNULL,
                          timeout=300)
    if not new.is_file():
        raise ValueError(f"KiCad did not read {cache.name}: " + (done.stderr or done.stdout).decode(errors="replace")[-600:])
    text = new.read_text(encoding="utf-8")
    pieces = {_key(str(parse(text[a:b])[1])): text[a:b] for name, a, b in _children(text) if name == "symbol"}
    found = {}
    for key, piece in pieces.items():
        inside = pieces.get(_key(str((_one(parse(piece), "extends") or [""])[0])), piece)
        # another name of the same symbol: the body of the first with the texts of this one
        body = [inside[a:b] for what, a, b in _children(inside) if what != "property"]
        body += [piece[a:b] for what, a, b in _children(piece) if what == "property"]
        body = [re.sub(r'^\(symbol\s+"(?:[^"\\]|\\.)*(_\d+_\d+)"', lambda m: f"(symbol {_q(key + m[1])}", b) for b in body]
        found[key] = f"(symbol {_q('old:' + key)}\n" + "\n".join(body) + ")"
    return found


def _key(name: str) -> str:
    return re.sub(r"\{colon\}|\{slash\}|[:/]", "_", name).lstrip("~").lower()


class _Sheet:
    def __init__(self, file: Path) -> None:
        self.file, self.lines = file, file.read_text(encoding="utf-8", errors="replace").splitlines()
        self.uses: list[str] = []  # the paths of time stamps it is used under
        self.children = [(record["F"][1][0], record["U"][0][0]) for record in self.blocks("$Sheet")]

    def blocks(self, kind: str) -> Iterator[dict[str, list[list[str]]]]:
        """The records of a kind, each as its lines by their first letters."""
        inside: dict[str, list[list[str]]] | None = None
        for line in self.lines:
            if line.startswith(kind):
                inside = defaultdict(list)
            elif inside is not None and line.startswith("$End"):
                yield inside
                inside = None
            elif inside is not None and line.strip():
                words = _words(line)
                if line[0] == "\t":
                    inside["matrix"].append(words)
                elif words[0].startswith("F"):
                    inside["F"].append(words[1:])
                else:
                    inside[words[0]].append(words[1:])


def _words(line: str) -> list[str]:
    return [json.loads(w) if w[0] == '"' and _json(w) else w.strip('"') for w in re.findall(r'"(?:[^"\\]|\\.)*"\S*|\S+', line)]


def _json(word: str) -> bool:
    try:
        json.loads(word)
        return True
    except ValueError:
        return False


def _effects(size: str, justify: str = "", hidden: bool = False, bold: bool = False, italic: bool = False) -> str:
    size = _mm(size)
    return (f"(effects (font (size {size} {size}){' (bold yes)' * bold}{' (italic yes)' * italic})"
            f"{f' (justify {justify})' if justify else ''}{' (hide yes)' * hidden})")


def upgraded(root: Path, kicad_cli: str, work: Path, lost: Counter[str]) -> Path:
    """The schematic written anew in `work`: the root sheet, with the others beside it. `lost` counts what is left out."""
    symbols = _symbols(root.with_name(root.stem + "-cache.lib"), kicad_cli, work)
    sheets: dict[Path, _Sheet] = {}

    def visit(file: Path, path: str, above: tuple[Path, ...]) -> None:
        if file in above:
            raise ValueError(f"sheet {file.name} holds itself")
        if not file.is_file():
            raise ValueError(f"the sheet {file.name} is not there")
        sheet = sheets.setdefault(file, _Sheet(file))
        sheet.uses.append(path)
        for child, stamp in sheet.children:
            visit((file.parent / child).resolve(), f"{path}/{stamp}", (*above, file))

    visit(root.resolve(), "", ())
    names: dict[Path, str] = {}
    for file in sheets:  # two folders may hold sheets of one name
        names[file] = file.stem if file.stem not in names.values() else f"{file.stem} {len(names)}"
    top = uuid.uuid5(uuid.NAMESPACE_OID, root.stem)
    pages = {use: i + 1 for i, use in enumerate(use for sheet in sheets.values() for use in sheet.uses)}
    for file, sheet in sheets.items():
        text = _sheet_text(sheet, symbols, str(top), names, pages, root.stem, lost)
        (work / f"{names[file]}.kicad_sch").write_text(text, encoding="utf-8")
    return work / f"{names[root.resolve()]}.kicad_sch"


def _sheet_text(sheet: _Sheet, symbols: dict[str, str], top: str, names: dict[Path, str], pages: dict[str, int], project: str,
                lost: Counter[str]) -> str:
    def new(*what: object) -> str:
        return f'(uuid "{uuid.uuid5(uuid.UUID(top), " ".join(map(str, (sheet.file.name, len(out), *what))))}")'

    def path(use: str) -> str:
        return "".join(["/", top, *("/" + _long(s) for s in use.split("/")[1:])])

    out: list[str] = []
    used: dict[str, str] = {}
    paper, size = "A4", next((line.split() for line in sheet.lines if line.startswith("$Descr")), ["", "A4"])
    if size[1] == "User":
        paper = f'"User" {_mm(size[2])} {_mm(size[3])}'
    else:
        paper = _q(size[1]) + (" portrait" if "portrait" in size else "")
    title = {k: next((_words(line)[1] for line in sheet.lines if line.startswith(k + " ") and len(_words(line)) > 1), "")
             for k in ("Title", "Date", "Rev", "Comp", "Comment1", "Comment2", "Comment3", "Comment4")}
    for part in sheet.blocks("$Comp"):
        name, ref = part["L"][0][:2]
        key = _key(name)
        if key not in symbols:
            raise ValueError(f"{sheet.file.name}: the symbol {name} of {ref} is not in the library KiCad 5 kept beside the schematic")
        used[key] = symbol = symbols[key]
        # KiCad 5 named a supply after the pin of its symbol, today's KiCad after the value shown
        supply = re.search(r'\(pin power_in\b.*?\(name "((?:[^"\\]|\\.)+)"', symbol, re.S) if ref.startswith("#") else None
        unit, style, stamp = part["U"][0][:3]
        x, y = map(float, part["P"][0][:2])
        matrix = tuple(int(v) for v in part["matrix"][-1][:4])
        fields, seen = [], set()
        known = {"0": "Reference", "1": "Value", "2": "Footprint", "3": "Datasheet"}
        for number, value, turn, fx, fy, height, flags, across, style_ in (f[:9] for f in part["F"]):
            dx, dy = float(fx) - x, float(fy) - y
            own = next((f[9] for f in part["F"] if f[0] == number and len(f) > 9), "")
            label = known.get(number) or own or f"Field{number}"
            if label in seen:
                continue
            seen.add(label)
            value = supply[1] if supply and label == "Value" else "" if value == "~" else value
            justify = " ".join(w for w in ({"L": "left", "R": "right"}.get(across), {"T": "top", "B": "bottom"}.get(style_[:1])) if w)
            fields.append(f'(property {_q(label)} {_q(value)} (at {_mm(x + matrix[0] * dx + matrix[1] * dy)} '
                          f'{_mm(y + matrix[2] * dx + matrix[3] * dy)} {90 if turn == "V" else 0}) '
                          + _effects(height, justify, flags[-1:] != "0", "B" in style_[2:], "I" in style_[1:2]) + ")")
        own_refs = {a[0].partition("=")[2].strip('"'): (a[1].partition("=")[2].strip('"'), a[2].partition("=")[2].strip('"'))
                    for a in part["AR"]}
        uses = "".join(f"(path {_q(path(use))} (reference {_q(r)}) (unit {u}))" for use in sheet.uses
                       for r, u in [own_refs.get(f"{use}/{stamp}", (ref, unit))])
        out.append(f'(symbol (lib_id {_q("old:" + key)}) (at {_mm(x)} {_mm(y)} {_placed(matrix)} (unit {unit})'
                   f'{" (convert 2)" if style == "2" else ""} (in_bom yes) (on_board yes) (dnp no) (uuid "{_long(stamp)}") '
                   + " ".join(fields) + f" (instances (project {_q(project)} {uses})))")
    for box in sheet.blocks("$Sheet"):
        (x, y, w, h), stamp = map(_mm, box["S"][0][:4]), box["U"][0][0]
        child = (sheet.file.parent / box["F"][1][0]).resolve()
        pins = "".join(f"(pin {_q(overbars(f[0]))} {SHAPES[f[1]]} (at {_mm(f[3])} {_mm(f[4])} {SIDES[f[2]]}) {new('pin', i)} "
                       f"{_effects(f[5], 'left' if f[2] in 'RT' else 'right')})" for i, f in enumerate(box["F"][2:]))
        uses = "".join(f"(path {_q(path(use))} (page \"{pages[f'{use}/{stamp}']}\"))" for use in sheet.uses)
        out.append(f'(sheet (at {x} {y}) (size {w} {h}) (stroke (width 0) (type solid)) (fill (color 0 0 0 0)) (uuid "{_long(stamp)}") '
                   f'(property "Sheetname" {_q(box["F"][0][0])} (at {x} {y} 0) {_effects("50", "left bottom")}) '
                   f'(property "Sheetfile" {_q(names[child] + ".kicad_sch")} (at {x} {y} 0) {_effects("50", "left top", True)}) {pins}'
                   f"(instances (project {_q(project)} {uses})))")
    inside = False
    lines = iter(sheet.lines)
    for line in lines:
        words = line.split()
        if line.startswith("$Bitmap"):
            lost["pictures on the sheets"] += 1
        if line.startswith(("$Comp", "$Sheet", "$Bitmap", "$Descr")):
            inside = True
        elif line.startswith("$End"):
            inside = False
        if inside or not words:
            continue
        if words[0] in ("Wire", "Entry"):
            a, b, c, d = map(float, next(lines).split()[:4])
            points = f"(pts (xy {_mm(a)} {_mm(b)}) (xy {_mm(c)} {_mm(d)}))"
            if words[0] == "Entry":
                out.append(f"(bus_entry (at {_mm(a)} {_mm(b)}) (size {_mm(c - a)} {_mm(d - b)}) (stroke (width 0) (type default)) {new()})")
            elif (a, b) != (c, d):
                kind = {"Wire": "wire", "Bus": "bus"}.get(words[1], "polyline")
                out.append(f"({kind} {points} (stroke (width 0) (type {'dash' if kind == 'polyline' else 'default'})) {new()})")
        elif words[0] == "Connection":
            out.append(f"(junction (at {_mm(words[2])} {_mm(words[3])}) (diameter 0) (color 0 0 0 0) {new()})")
        elif words[0] == "NoConn":
            out.append(f"(no_connect (at {_mm(words[2])} {_mm(words[3])}) {new()})")
        elif words[0] == "Text":
            kind, x, y, turn, height = words[1:6]
            text = next(lines).replace("\\n", "\n")
            quarter = int(turn) if kind in ("Label", "Notes") else {0: 2, 2: 0}.get(int(turn), int(turn))
            place = f"(at {_mm(x)} {_mm(y)} {90 * quarter})"
            effects = _effects(height, ("left" if quarter < 2 else "right") + (" bottom" if kind in ("Label", "Notes") else ""),
                               italic="Italic" in words, bold=words[-1].isdecimal() and int(words[-1]) > 0)
            if kind == "Notes":
                out.append(f"(text {_q(text)} {place} {effects} {new()})")
            else:
                word = {"Label": "label", "GLabel": "global_label", "HLabel": "hierarchical_label"}[kind]
                shape = "" if kind == "Label" else f" (shape {SHAPES[words[6]]})"
                out.append(f"({word} {_q(overbars(text))}{shape} {place} {effects} {new()})")
    own = top if sheet.uses[0] == "" else uuid.uuid5(uuid.UUID(top), sheet.file.name)
    comments = "".join(f"(comment {i} {_q(title[f'Comment{i}'])})" for i in range(1, 5))
    return (f'(kicad_sch (version 20231120) (generator "makepcb") (uuid "{own}") (paper {paper})\n(title_block (title {_q(title["Title"])}) '
            f'(date {_q(title["Date"])}) (rev {_q(title["Rev"])}) (company {_q(title["Comp"])}) {comments})\n(lib_symbols\n'
            + "\n".join(used.values()) + ")\n" + "\n".join(out)
            + ('\n(sheet_instances (path "/" (page "1")))' if sheet.uses[0] == "" else "") + ")\n")
