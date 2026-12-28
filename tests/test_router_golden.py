"""Golden regression: the router's output with every opt-in search option off, pinned by digest.

Each case routes a fixed board and hashes what route() returns (its routes as edits, the nets left in pieces) and
the log lines it writes (the per-net stats). Refactoring and optimisation may not change a single one of them.
Fields the log gained after these digests were pinned are taken out before hashing: the stage timings (t-*) and
the give-up reasons (deadline, no-path, fail-*); every other character of every line still counts.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import random
import re
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from makepcb.router import PairGuard, Policy, Search, _edit, route
from makepcb.synthetic import QFN_LAND, Pcb

BOX = (0.5, 0.5, 19.5, 19.5)
FIXTURE = Path(__file__).parent / "fixtures" / "attiny85-arduino-clone-pcb.dipxml"
WALL = '<Shape Id="{k}" Type="Rectangle" AllLayers="Y" Layer="Route Keepout"><Points><Point X="{x0}" Y="{y0}"/>' \
       '<Point X="{x1}" Y="{y1}"/></Points></Shape>'


def _round_wall(tmp):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (2, 8), {1: "D", 2: "C"}, silk=None)
    pcb.comp("R4", "Chip", (18, 8), {1: "C", 2: "E"}, silk=None)
    pcb.trace("C", [(3, 8), (17, 8, 0, 0.25)])
    return read_board(pcb.write(tmp)), ["SIG"], BOX, {"policy": Policy(width=0.25, via_pad=0.6, via_drill=0.3)}


def _cross(tmp):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "S1"}, silk=None)
    pcb.comp("R2", "Chip", (15, 15), {1: "S1", 2: "B"}, silk=None)
    pcb.comp("R3", "Chip", (4, 15), {1: "C", 2: "S2"}, silk=None)
    pcb.comp("R4", "Chip", (15, 4), {1: "S2", 2: "D"}, silk=None)
    return read_board(pcb.write(tmp)), ["S1", "S2"], BOX, {
        "policy": Policy(width=0.25, via_pad=0.6, via_drill=0.3, layer_dir={0: "h", 1: "v"})}


def _guard(tmp):
    pcb = Pcb()
    pcb.diff_pairs = [("D_P", "D_N")]
    pcb.comp("R1", "Chip", (3, 10), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (17, 10), {1: "SIG", 2: "B"}, silk=None)
    pcb.comp("P1", "Chip", (10, 2), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.comp("P2", "Chip", (10, 18), {1: "D_P", 2: "D_N"}, silk=None)
    pcb.trace("D_P", [(9, 2), (9, 18, 0, 0.2)])
    pcb.trace("D_N", [(11, 2), (11, 18, 0, 0.2)])
    return read_board(pcb.write(tmp)), ["SIG"], BOX, {"policy": Policy(width=0.2, via_pad=0.6, via_drill=0.3),
                                                      "guard": PairGuard()}


def _narrow(tmp):
    pcb = Pcb()
    pcb.clearance = 0.09
    pcb.comp("U1", "Row3", (6, 10), {1: "A", 2: "VCC", 3: "B"}, silk=None)
    pcb.comp("R1", "Chip", (14, 10), {1: "VCC", 2: "C"}, silk=None)
    return read_board(pcb.write(tmp)), ["VCC"], BOX, {
        "policy": Policy(width=0.1), "policies": {"VCC": Policy(width=0.3, via_pad=0.45, via_drill=0.2)}}


def _walled(tmp, hi=20, **kw):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)
    pcb.shapes.append(WALL.format(k=0, x0=9, y0=0, x1=11, y1=hi))
    return read_board(pcb.write(tmp)), ["SIG"], BOX, kw


def _qfn(tmp):
    """A QFN's thermal pad, lanes out of its pins and a halo: the router's mask options."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "N1", 2: "N2", 3: "N3", 4: "N4", 5: "N5", 6: "N6", 7: "N7", 8: "N8",
                                     9: "GND"}, silk=None)
    for k, (x, y) in enumerate([(3, 8), (3, 12), (8, 3), (12, 3), (17, 8), (17, 12), (8, 17), (12, 17)], start=1):
        pcb.comp(f"R{k}", "Chip", (x, y), {1: f"N{k}", 2: f"X{k}"}, silk=None)
    pcb.comp("C1", "Chip", (14, 14), {1: "GND", 2: "N9"}, silk=None)
    rules = tmp / "rules.json"
    rules.write_text(json.dumps({"land_patterns": {"QFN8-EP": {**QFN_LAND, "parts": ["U1"]}}}))
    return read_board(pcb.write(tmp)), ["GND", *(f"N{k}" for k in range(1, 9))], BOX, {
        "rules": rules, "policy": Policy(width=0.15, lane=0.6, halo=0.2)}


def _guides(tmp):
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("J2", "Chip", (16, 8), {1: "SIG", 2: "B"}, silk=None)
    rules = tmp / "guides.json"
    corridors = [{"layer": "Top", "box": b} for b in ([4, 7, 8, 12], [7, 11, 13, 12], [12, 7, 16, 12])]
    rules.write_text(json.dumps({"route_guides": {"SIG": {"corridors": corridors, "via_windows": []}}}))
    return read_board(pcb.write(tmp)), ["SIG"], (2, 4, 18, 14), {"rules": rules}


def _pairs(tmp):
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 4), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.comp("U1", "Chip", (14, 15), {1: "USB_DP", 2: "USB_DM"}, silk=None)
    pcb.comp("R3", "Chip", (9, 9), {1: "X", 2: "Y"}, silk=None)
    pcb.diff_pairs.append(("USB_DP", "USB_DM"))
    return read_board(pcb.write(tmp)), ["USB_DM", "USB_DP"], BOX, {
        "policy": Policy(width=0.2, via_pad=0.6, via_drill=0.3), "pairs": True}


def _partial(tmp):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 4), {1: "SIG", 2: "B"}, silk=None)
    pcb.comp("R5", "Chip", (10, 15), {1: "SIG", 2: "Z"}, silk=None)
    ring = [(7.5, 13.5), (12.5, 13.5), (12.5, 16.5), (7.5, 16.5), (7.5, 13.5)]
    for layer in (0, 1):
        pcb.trace("W", [ring[0], *((x, y, layer, 0.25) for x, y in ring[1:])])
    return read_board(pcb.write(tmp)), ["SIG"], BOX, {
        "policy": Policy(width=0.25, via_pad=0.6, via_drill=0.3), "max_tries": 1, "partial": True}


def congested(tmp, seed: int = 7, n: int = 7, gaps: int = 2, budget: int = 100_000, rounds: int | None = 10):
    """Seeded crossing nets: a column of parts each side, their nets in shuffled order, a keepout wall between them
    with a few gaps. A control for the router, not a benchmark."""
    rng = random.Random(seed)
    pcb = Pcb()
    ys = [2.5 + k * (15.0 / (n - 1)) for k in range(n)]
    order = list(range(n))
    rng.shuffle(order)
    for k, y in enumerate(ys):
        pcb.comp(f"L{k}", "Chip", (3, round(y, 2)), {1: f"A{k}", 2: f"N{k}"}, silk=None)
        pcb.comp(f"R{k}", "Chip", (17, round(ys[order[k]], 2)), {1: f"N{k}", 2: f"B{k}"}, silk=None)
    cuts = sorted(rng.sample(range(1, 9), gaps))
    y0 = 0.0
    for k, c in enumerate(cuts):
        pcb.shapes.append(WALL.format(k=k, x0=9.5, y0=y0, x1=10.5, y1=c * 2.0))
        y0 = c * 2.0 + 1.2
    pcb.shapes.append(WALL.format(k=len(cuts), x0=9.5, y0=y0, x1=10.5, y1=20))
    return read_board(pcb.write(tmp)), [f"N{k}" for k in range(n)], BOX, {
        "policy": Policy(width=0.25, via_pad=0.6, via_drill=0.3), "budget": budget, "rounds": rounds}


def stripped_fixture():
    """The DipTrace fixture with its traces and vias taken away: every net to route again."""
    board = read_board(FIXTURE)
    return dataclasses.replace(board, segments=[], pads=[p for p in board.pads if not p.via])


def _fixture(tmp, box=(0.0, 0.0, 42.2, 13.9), **kw):
    board = stripped_fixture()
    nets = sorted({p.net for p in board.pads if p.net and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]})
    return board, nets, box, {"policy": Policy(width=0.25), **kw}


CASES = {
    "round_wall": _round_wall,
    "cross": _cross,
    "guard": _guard,
    "narrow": _narrow,
    "wall_closed": lambda tmp: _walled(tmp, rounds=100, patience=40),
    "wall_escalate": lambda tmp: _walled(tmp, hi=15),
    "wall_local_only": lambda tmp: _walled(tmp, hi=15, search=Search(escalate=False)),
    "small_budget": lambda tmp: _walled(tmp, hi=12, budget=4000),
    "qfn_masks": _qfn,
    "guides": _guides,
    "pairs": _pairs,
    "partial": _partial,
    "congested": congested,
    "fixture_left": lambda tmp: _fixture(tmp, box=(0.0, 0.0, 21.0, 13.9), search=Search(power_first=True)),
    "fixture": _fixture,
}

ADDED = re.compile(r", (t-[a-z]+=[0-9.]+|deadline=\d+|no-path=\d+|fail-[a-z-]+=\d+)")


def run(name: str, tmp: Path) -> tuple[str, list, list[str], list[str]]:
    board, nets, box, kw = CASES[name](tmp)
    lines: list[str] = []
    routes, left = route(board, nets, box, log=lines.append, **kw)
    base = kw.get("policy") or Policy()
    edits = [_edit(r, base) for r in routes]
    lines = [ADDED.sub("", line) for line in lines]
    blob = json.dumps({"edits": edits, "left": left, "log": lines}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16], edits, left, lines


# 2026-12-22: congested, fixture, fixture_left and qfn_masks pinned anew. The router now puts trace ends and vias on the centre lines of what they
# meet (cleanup.py): the same nets joined, lengths within 0.4 %, drawing findings (angles, jogs, pad entries, via joints, appendix) 48 -> 35.
# fixture and fixture_left once more: wide copper no longer looks for a way over its own narrow pins; the same copper is laid, the log's counts differ.
# 2026-12-23: congested once more: between ways of equal length the sum's last digit chose, and sum() of floats differs before Python 3.12; now the first is taken.
PINNED = {
    "congested": "db6b9cf976e92d05",
    "cross": "d4b9c0feb9f329dd",
    "fixture": "1fc57e02ec2a7fef",
    "fixture_left": "801e48f9924b4a84",
    "guard": "52fe0c0a9ef1bb2c",
    "guides": "97056f02f6515da2",
    "narrow": "6af4b9293444bd85",
    "pairs": "2f84c13c7828a869",
    "partial": "7cc9ab3d29a601f6",
    "qfn_masks": "b293459ce25633fd",
    "round_wall": "56d560a84382a751",
    "small_budget": "694d879dfd7f0b33",
    "wall_closed": "882abff69c9626a2",
    "wall_escalate": "668901553de0b1f6",
    "wall_local_only": "81597fb798c790a4",
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_router_output_is_unchanged(name: str, tmp_path: Path) -> None:
    digest, _edits, _left, lines = run(name, tmp_path)
    assert digest == PINNED[name], (name, digest, lines[-3:])
