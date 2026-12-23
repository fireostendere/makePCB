"""Turn an EasyEDA Pro project into a KiCad project: sheets, board, libraries and design rules.

makePCB reads the project and writes KiCad's files itself; KiCad then gives the netlist of the sheets, fills the zones,
saves the board and checks it. The folder appears only when KiCad's nets are those of the source's sheets and the board
read back is the source's board.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import easyeda_editor, easyeda_pro, kicad_board, kicad_rules
from .board_gates import Layout, unrouted
from .board_reader import Board, Pad
from .diptrace_easyeda import _off, _pins
from .easyeda_kicad_board import Written, flat
from .easyeda_kicad_sheets import Names, Sheets, escaped, file_name
from .easyeda_pro import MIL
from .geom import Point, Shape, point_in_polygon, polygon_area
from .kicad_easyeda import _facts, _kicad, _local, board_off, netlist
from .schematic_reader import Schematic

CHORD = 0.005  # of a round edge's size: how much a box around its chords may be short of it
SEVERE = {"error": "errors", "warning": "warnings"}


def moved(board: Board, dx: float, dy: float) -> Board:
    """The board as it lies in KiCad's frame."""
    to = lambda p: (p[0] + dx, p[1] + dy)  # noqa: E731
    shape = lambda s: replace(s, points=tuple(map(to, s.points)))  # noqa: E731
    return replace(
        board, outline=tuple(map(to, board.outline)), pads=[replace(p, shape=shape(p.shape), at=to(p.at)) for p in board.pads],
        segments=[replace(s, a=to(s.a), b=to(s.b)) for s in board.segments], pours=[replace(p, outline=tuple(map(to, p.outline))) for p in board.pours],
        holes=[(to(at), size, owner) for at, size, owner in board.holes], keepouts=[(on, shape(area)) for on, area in board.keepouts],
        stats={**board.stats, "cutouts": [[to(p) for p in ring] for ring in board.stats["cutouts"]],
               "footprint_copper": [(owner, layer, shape(s)) for owner, layer, s in board.stats["footprint_copper"]]})


def expected(board: Board, made: Written) -> Board:
    """The source's board under KiCad's names, with what makePCB's reader leaves out of it and this writes."""
    named = lambda name: made.nets.get(name, name) if name else None  # noqa: E731
    net = lambda name: None if (named(name) or "").startswith("unconnected-(") else named(name)  # noqa: E731
    nameless = {cid for cid, ref in made.refs.items() if not ref} | {"board"}
    owner = lambda name: "" if name in nameless else name  # noqa: E731
    pads = [replace(p, owner=owner(p.owner), net=net(p.net)) for p in board.pads]
    nets = {(p.owner, p.number): p.net for p in pads if p.part}
    layers = {layer: i for layer, i in made.index.items()}
    copper: list[tuple[str, int, Shape]] = []
    for (ref, layer, shape), home in zip(board.stats["footprint_copper"], made.homes, strict=True):
        if home is None:
            copper.append((owner(ref), layer, shape))
        else:
            pads.append(Pad(owner(ref), home, nets.get((owner(ref), home)), frozenset({layer}), shape, shape.centre()))
    mm = lambda p: (p[0] * MIL, p[1] * MIL)  # noqa: E731
    pads += [Pad(ref, home, nets.get((ref, home)), None, Shape((mm(at),), size * MIL / 2), mm(at), hole * MIL)
             for ref, home, _, at, hole, size in made.extra_pads]
    pads += [Pad("copper shape", str(r[1]), net(r[2]), frozenset({layers[r[3]]}), area, area.centre(), copper=True)
             for r in made.by_kind["TEARDROP"] if r[3] in layers for area in [Shape(tuple(map(mm, flat(r[4]))), filled=True)]]
    # KiCad keeps one of two areas that are the same; a dimension on a copper layer is copper
    pads = list({(p.net, p.layers, p.shape.points, p.shape.radius) if p.copper else i: p for i, p in enumerate(pads)}.values())
    pads += [Pad("copper shape", str(r[1]), None, frozenset({layers[r[3]]}), Shape((mm(a), mm(b)), (r[5] or 6.0) * MIL / 2), mm(a), copper=True)
             for r in made.by_kind["DIMENSION"] if r[3] in layers and r[2] == "LENGTH" and len(r[8]) >= 8
             for c in [[tuple(r[8][i:i + 2]) for i in range(0, 8, 2)]] for a, b in zip(c, c[1:])]
    sent = replace(board, pads=pads, diff_pairs=[], segments=[replace(s, net=named(s.net) or "") for s in board.segments],
                   pours=[replace(p, net=net(p.net)) for p in board.pours], stats={**board.stats, "footprint_copper": copper})
    return moved(sent, made.dx, -made.dy)


def board_differs(source: Board, made: Written, file: Path, nets_of_tracks: bool = True) -> tuple[list[str], dict[str, int]]:
    there = kicad_board.read_board(file)
    blank = lambda name: "" if name in made.board_refs else name  # noqa: E731
    pads = [replace(p, owner=blank(p.owner), net=None if (p.net or "").startswith("unconnected-(") else p.net) for p in there.pads]
    joined = {(owner, home) for (owner, _, _), home in zip(source.stats["footprint_copper"], made.homes, strict=True) if home}
    custom = {c for c in there.stats["custom"] if c not in joined}
    here = expected(source, made)

    def centred(board_pads: list[Pad]) -> list[Pad]:  # KiCad's drawn pad stands on a point of its copper, whichever
        return [replace(p, at=p.shape.centre()) if (p.owner, p.number) in there.stats["custom"] and not p.hole else p for p in board_pads]

    here = replace(here, pads=centred(here.pads), stats={**here.stats, "custom": custom})
    # where an edge touches itself, the pieces KiCad has of it also close into loops too small for any cut-out
    cut = [ring for ring in there.stats["cutouts"] if polygon_area(ring) > 0.01]
    there = replace(there, pads=centred(pads), diff_pairs=[], stats={**there.stats, "cutouts": cut})
    if not nets_of_tracks:
        here, there = (replace(b, segments=[replace(s, net="") for s in b.segments],
                               pads=[replace(p, net=None) if p.via else p for p in b.pads]) for b in (here, there))
    off = board_off(here, there)
    # each reader cuts a round edge into chords of its own, which leave out a little of its box
    boxes = [_facts(b, custom) for b in (here, there)]
    for what in ("outline", "cut-outs"):
        size = max((max(c - a, d - b) for _, (a, b, c, d) in boxes[0][what]), default=0.0)
        if what in off and not _off(boxes[0][what], boxes[1][what], what, max(0.01, min(size * CHORD, 0.2))):
            off.pop(what)
    if over_the_edge(source):  # KiCad's outline is then one ring with the cut-out, however its pieces are joined
        off = {what: lines for what, lines in off.items() if what not in ("outline", "cut-outs")}
    return [line for lines in off.values() for line in lines], {k: len(v) for k, v in _facts(here, custom).items() if v}


def over_the_edge(board: Board) -> int:
    """Cut-outs that reach over the board's edge."""
    return sum(len({point_in_polygon(p, board.outline) for p in ring}) == 2 for ring in board.stats["cutouts"]) if board.outline else 0


def renamed_tracks(before: Board, after: Board) -> dict[tuple[str, str], int]:
    """Tracks and vias that KiCad gave another net when it saved the board, as it does where two nets touch:
    (theirs, new one) -> how many."""
    spot = lambda p: (round(p[0], 3), round(p[1], 3))  # noqa: E731
    nets = lambda b: [((s.layer, *sorted((spot(s.a), spot(s.b)))), s.net) for s in b.segments] + [  # noqa: E731
        ((p.layers, spot(p.at)), p.net or "") for p in b.pads if p.via]
    was = dict(nets(before))
    return Counter((was[place], net) for place, net in nets(after) if was.get(place, net) != net)


def sheets_differ(schematic: Schematic, there: dict[tuple[str, str], str], names_of: Mapping[str, set[str]]) -> list[str]:
    """Nets of the source's sheets that KiCad does not have so: the same pins together, under a name the source gives them."""
    here = {pin: net for pin, net in _pins(schematic).items() if not pin[0].startswith("#")}  # no part to KiCad, but a flag
    mine, theirs = defaultdict(set), defaultdict(set)
    for pin, net in here.items():
        if net and pin in there:
            mine[net].add(pin)
    for pin, net in there.items():
        if pin in here:
            theirs[net].add(pin)
    shown = lambda pins: ", ".join(sorted(".".join(p) for p in pins)[:6])  # noqa: E731
    groups = {frozenset(pins) for pins in theirs.values()}
    off = [f"net {net}: KiCad does not join {shown(pins)}" for net, pins in mine.items() if frozenset(pins) not in groups]
    own = {frozenset(pins) for pins in mine.values()}
    off += [f"KiCad's net {net} joins {shown(pins)}" for net, pins in theirs.items() if len(pins) > 1 and frozenset(pins) not in own]
    named = {(schematic.parts[p].refdes, schematic.parts[p].pins[i].number) for net in schematic.nets if not net.name.startswith("$") for p, i in net.pins}
    off += [f"{'.'.join(pin)}: {here[pin]} in the source, {there[pin]} in KiCad" for pin in sorted(there.keys() & here.keys())
            if here[pin] and there[pin] not in {here[pin], *names_of.get(here[pin], ())} and pin in named]
    return off + [f"{'.'.join(pin)}: a pin KiCad does not have" for pin in sorted(here.keys() - there.keys())]


def disagreements(board: Board, schematic: Schematic) -> list[str]:
    """Where the source's own sheets and board differ: both are carried over as they are."""
    pads = {(p.owner, p.number): p.net for p in board.pads if p.part}
    pins = _pins(schematic)
    named = {n.name for n in schematic.nets if not n.name.startswith("$")}
    off = [f"{r}.{n}: {net} on the sheet, {pads[r, n]} on the board" for (r, n), net in sorted(pins.items())
           if (r, n) in pads and net in named and pads[r, n] != net]
    parts = {r for r, _ in pins}
    off += [f"{r}.{n}: {net} on the board, no such pin on the sheet" for (r, n), net in sorted(pads.items()) if net and r in parts and (r, n) not in pins]
    by_net = defaultdict(set)
    for pin, net in pins.items():
        if net and net not in named and pin in pads:
            by_net[net].add(pads[pin])
    off += [f"{net} of the sheets is on the board {', '.join(sorted(map(str, there)))}" for net, there in sorted(by_net.items()) if len(there) > 1]
    placed = {r for r, _ in pads}
    return off + [f"{r}: on the sheet, not on the board" for r in sorted(parts - placed)] + \
        [f"{r}: on the board, not on the sheet" for r in sorted(placed - parts - {"board"})]


def checked(folder: Path, title: str, sheets: bool, kicad_cli: str) -> dict[str, Any]:
    """KiCad fills the zones, saves the board and checks it against its rules and its sheets."""
    show = easyeda_editor._windows if kicad_cli.lower().endswith(".exe") else str
    board = folder / f"{title}.kicad_pcb"
    with tempfile.TemporaryDirectory() as work:
        target = Path(work) / "drc.json"
        done = subprocess.run([kicad_cli, "pcb", "drc", "--refill-zones", "--save-board", *(["--schematic-parity"] if sheets else []), "--format", "json",
                               "--severity-all", "-o", show(target), show(board)], capture_output=True, stdin=subprocess.DEVNULL, timeout=900)
        if done.returncode or not target.is_file():
            raise ValueError("KiCad did not take the board: " + (done.stderr or done.stdout).decode(errors="replace").strip()[-600:])
        return json.loads(target.read_text(encoding="utf-8"))


def convert(project: Path, out: Path, *, kicad_cli: str | None = None) -> dict[str, Any]:
    """Write the KiCad project into the new folder `out` and return the report. Raises ValueError and leaves no folder when
    KiCad's project is not the source's."""
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"{out} exists and is not empty: name a new folder")
    title, cli = file_name(out.name), _local(kicad_cli) if kicad_cli else _kicad()
    path, name = easyeda_pro._named(project, None)
    source = easyeda_pro.load(path)
    if not source.boards and not source.sheets:
        raise ValueError(f"{path} holds neither a board nor a sheet")
    key = easyeda_pro._board_key(source, name) if source.boards else None
    keys = easyeda_pro._sheets_of(source, name) if source.sheets else []
    space = uuid.uuid5(uuid.NAMESPACE_URL, title)
    uid = lambda what: str(uuid.uuid5(space, repr(what)))  # noqa: E731
    changed, lost, names = Counter[str](), Counter[str](), Names()
    footprint_name = lambda ident: names.of(ident, file_name(source.names.get(ident) or "footprint"))  # noqa: E731
    report: dict[str, Any] = {"written": str(out), "compared": {}}
    draft = out.with_name(f".{secrets.token_hex(6)}")
    draft.mkdir(parents=True)
    try:
        there: dict[tuple[str, str], str] = {}
        sheets = schematic = None
        if keys:
            schematic = easyeda_pro.read_schematic(path, name=name)
            sheets = Sheets(source, schematic, keys, title, uid, footprint_name, changed, lost)
            for file, text in sheets.files().items():
                (draft / file).write_text(text, encoding="utf-8")
            there = {(n.get("ref") or "", n.get("pin") or ""): net.get("name") or ""
                     for net in netlist(draft / f"{title}.kicad_sch", cli).findall("nets/net") for n in net.findall("node")}
            if off := sheets_differ(schematic, there, sheets.names_of):
                raise ValueError("KiCad's netlist is not the source's:\n  " + "\n  ".join(off[:20]))
            pins = _pins(schematic)
            report["compared"]["pins"] = len(pins)
            for ours, theirs in sorted({(net, there[pin]) for pin, net in pins.items() if net in sheets.names_of and pin in there}):
                if theirs != ours and theirs in sheets.names_of[ours]:
                    changed[f"net {ours}, which the sheets call {theirs} too: KiCad takes that name"] += 1
        libraries = [("sym_lib_table", "sym-lib-table", "kicad_sym")] if keys else []
        settings: dict[str, Any] = {"meta": {"filename": f"{title}.kicad_pro", "version": 3}}
        if key is not None:
            board = easyeda_pro.read_board(path, name=name)
            if over := over_the_edge(board):
                lost["cut-outs that reach over the board's edge: KiCad takes the outline for a broken one until they are made one line"] = over
            made = Written(source, key, title, uid, sheets.parts if sheets else {}, {pin: escaped(net) for pin, net in there.items()},
                           footprint_name, changed, lost)
            file = draft / f"{title}.kicad_pcb"
            file.write_text(made.text_of(), encoding="utf-8")
            settings, custom = made.settings()
            (draft / f"{title}.kicad_dru").write_text(custom, encoding="utf-8")
            for ident, called in list(names.given.items()):
                if ident in source.footprints and called not in made.library:
                    made.library[called] = made.library_text(called, source.footprints[ident])
            (draft / f"{title}.pretty").mkdir()
            for called, text in made.library.items():
                (draft / f"{title}.pretty" / f"{called}.kicad_mod").write_text(text, encoding="utf-8")
            libraries.append(("fp_lib_table", "fp-lib-table", "pretty"))
            off, counted = board_differs(board, made, file)
            report["compared"] |= counted
        if sheets:
            settings["sheets"] = [[sheets.root, "Root"]] + ([[p.path.rpartition("/")[2], p.name] for p in sheets.pages] if len(sheets.pages) > 1 else [])
        (draft / f"{title}.kicad_pro").write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        for kind, table, ending in libraries:
            (draft / table).write_text(f'({kind}\n  (version 7)\n  (lib (name "{title}")(type "KiCad")(uri "${{KIPRJMOD}}/{title}.{ending}")(options "")(descr ""))\n)\n',
                                       encoding="utf-8")
        if key is not None:
            joined: dict[tuple[str, str], int] = {}
            if not off:
                written = kicad_board.read_board(file)
                found = checked(draft, title, bool(keys), cli)
                off, _ = board_differs(board, made, file)  # as KiCad saved it
                if off and (joined := renamed_tracks(written, kicad_board.read_board(file))):
                    off, _ = board_differs(board, made, file, nets_of_tracks=False)
                    report["SHORTED_IN_THE_SOURCE"] = [f"{a} touches {b}: KiCad gives {n} of its tracks and vias the net {b}"
                                                       for (a, b), n in sorted(joined.items())]
            if off:
                raise ValueError("the board read back is not the source's:\n  " + "\n  ".join(off))
            count = lambda level: dict(Counter(v["type"] for v in found["violations"] if v["severity"] == level))  # noqa: E731
            nets = {m for v in found["unconnected_items"] for i in v["items"] for m in re.findall(r"\[(.*?)\]", i["description"])}
            shorted = {net.replace("{slash}", "/") for pair in joined for net in pair}
            broken = {made.nets.get(f.objects[0], f.objects[0]).replace("{slash}", "/") for f in unrouted(Layout(board)).findings} if nets else set()
            report["kicad_check"] = {**{word: count(level) for level, word in SEVERE.items()},
                                     "sheets_and_board": dict(Counter(v["type"] for v in found.get("schematic_parity", []))),
                                     "open_in_the_source_too": sorted(nets & broken), "OPEN_ONLY_HERE": sorted(nets - broken - shorted)}
            if schematic:
                report["source_sheets_and_board_differ"] = disagreements(board, schematic)
            known = {frozenset(p) for p in kicad_rules.pairs(made.nets.values())}
            if odd := [f"{a} / {b}" for a, b, _ in board.diff_pairs if frozenset((made.nets.get(a, a), made.nets.get(b, b))) not in known]:
                lost[f"differential pairs that KiCad does not know by their names ({', '.join(odd)})"] = len(odd)
        for leftover in ("*.kicad_prl", "fp-info-cache"):
            for spare in draft.glob(leftover):
                spare.unlink()
        if out.exists():
            out.rmdir()  # empty, as looked at above
        draft.rename(out)
    finally:
        shutil.rmtree(draft, ignore_errors=True)
    counted_words = lambda what: [f"{n} x {text}" if n > 1 else text for text, n in what.items()]  # noqa: E731
    report["changed"] = counted_words(changed)
    report["not_carried"] = ["3D models: the project names them, their shapes are in EasyEDA's library", *counted_words(lost)]
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-easyeda-kicad", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path, help="the EasyEDA Pro project (.eprj2, .epro2, .eprj, .epro); project.eprj2#Board names one of several boards")
    parser.add_argument("--out", type=Path, required=True, help="the new folder to write; its name is the KiCad project's")
    parser.add_argument("--kicad-cli", help="path of kicad-cli, version 10 (default: on PATH, then the newest in Program Files)")
    args = parser.parse_args(argv)
    try:
        report = convert(args.project, args.out, kicad_cli=args.kicad_cli)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
