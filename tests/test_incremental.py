"""Incremental check against the full check on a mutation corpus: the incremental result must hold
exactly the findings the full check reports as new against the before board, and every case it cannot
prove local must fall back to the full check and say why."""

from __future__ import annotations

import math
import random
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pytest

from easyeda_conv.board_reader import read_board
from makepcb.incremental import check
from makepcb.iteration import Snapshot
from makepcb.synthetic import Pcb

TRACES = [
    ("+5V", [(1.73, 5), (1.73, 8, 0, 0.5), (3.73, 10, 0, 0.5), (7, 10, 0, 0.5)]),
    ("SIG", [(9, 10), (13, 10, 0, 0.25)]),
    ("GND", [(15, 10), (17, 10, 0, 0.25, "via"), (17, 5, 3, 0.25), (4.27, 5, 3, 0.25)]),
    ("USB_DP", [(6, 19), (24, 19, 0, 0.2)]),
    ("USB_DM", [(6, 21), (24, 21, 0, 0.2)]),
    # a defect already on the board: a dangling +5V piece too near USB_DM. Its findings name USB_DM's trace
    # by number, and an edit to an earlier net shifts that number.
    ("+5V", [(10, 21.4), (14, 21.4, 0, 0.5)]),
]
NETS = ["+5V", "SIG", "GND", "USB_DP", "USB_DM"]


def board(traces=TRACES, vias=(), layers=("Top", "In1", "In2", "Bottom"), split: bool = False,
          bottom=(0.5, 0.5, 29.5, 29.5)) -> Pcb:
    """Four layers: a USB pair on Top over the In1 GND plane, +5V plane on In2, GND pour on Bottom.
    ``split``: In1 is two GND pours with a 1 mm gap at x = 15."""
    p = Pcb((30.0, 30.0))
    p.layer_names = list(layers)
    p.comp("J1", "Header", (3, 5), {1: "+5V", 2: "GND"}, silk=None)
    p.comp("R1", "Chip", (8, 10), {1: "+5V", 2: "SIG"}, silk=None)
    p.comp("R2", "Chip", (14, 10), {1: "SIG", 2: "GND"}, silk=None)
    p.comp("U1", "Chip", (6, 20), {1: "USB_DP", 2: "USB_DM"}, angle=math.pi / 2, silk=None)
    p.comp("U2", "Chip", (24, 20), {1: "USB_DP", 2: "USB_DM"}, angle=math.pi / 2, silk=None)
    p.diff_pairs = [("USB_DP", "USB_DM")]
    for net, points in traces:
        p.trace(net, points)
    for net, at in vias:
        p.via(net, at)
    for box in ([(0.5, 0.5, 14.5, 29.5), (15.5, 0.5, 29.5, 29.5)] if split else [None]):
        p.pour(1, net="GND", box=box)
    p.pour(2, net="+5V")
    p.pour(3, net="GND", box=bottom)
    return p


def plus(*extra, base=TRACES) -> list:
    return [*base, *extra]


def full_new(before: Snapshot, after: Snapshot) -> Counter:
    """The reference: every gate of route_checks on both whole boards, freshly refilled."""
    old = Counter((g.id, f) for g in before.route_checks for f in g.findings)
    return Counter((g.id, f) for g in after.route_checks for f in g.findings) - old


def snapshots(tmp_path: Path, before: Pcb, after: Pcb, rules=(None, None)) -> tuple[Snapshot, Snapshot]:
    return (Snapshot(read_board(before.write(tmp_path, "before.dipxml")), rules[0]),
            Snapshot(read_board(after.write(tmp_path, "after.dipxml")), rules[1]))


def equivalent(tmp_path: Path, before: Pcb, after: Pcb, nets, box, rules=(None, None)):
    a, b = snapshots(tmp_path, before, after, rules)
    result = check(a, b, nets, box)
    assert result.new == full_new(a, b)
    return result


def gates(result) -> set[str]:
    return {gate for gate, _ in result.new}


# A slot cut under the pair on In1 by a foreign trace changes no copper of the pair or near it on its
# own layer: only the plane's refill and the pair over it (the return path) bring the pair in.
LOCAL = {
    "add a trace ending in the air": (plus(("SIG", [(9, 10), (9, 13, 0, 0.25)])), {"SIG"}, (8, 9, 10, 14),
                                      {"PCB-STUB"}, set()),
    "clearance violation next to an untouched net": (
        plus(("SIG", [(10, 18.6), (20, 18.6, 0, 0.25)])), {"SIG"}, (9, 18, 21, 19), {"PCB-CLEARANCE"}, {"USB_DP"}),
    "via through the inner planes": (
        plus(("SIG", [(11, 10), (11, 12, 0, 0.25, "via"), (11, 14, 3, 0.25)])), {"SIG"}, (10, 9, 12, 15),
        set(), {"GND", "+5V"}),
    "foreign trace slots the plane under the pair": (
        plus(("SIG", [(12, 16), (12, 24, 1, 0.3)])), {"SIG"}, (11, 15, 13, 25), {"PCB-REFPLANE"},
        {"GND", "USB_DP", "USB_DM"}),
    "narrow a signal trace below the fab": (
        [*TRACES[:1], ("SIG", [(9, 10), (13, 10, 0, 0.08)]), *TRACES[2:]], {"SIG"}, (8, 9, 14, 11),
        {"PCB-FAB", "PCB-FABLIMITS", "PCB-WIDTH"}, set()),
    "widen a supply trace": (
        [("+5V", [(1.73, 5), (1.73, 8, 0, 0.8), (3.73, 10, 0, 0.8), (7, 10, 0, 0.8)]), *TRACES[1:]], {"+5V"},
        (0, 4, 8, 11), set(), set()),
}


@pytest.mark.parametrize("name", LOCAL)
def test_hand_mutation_is_checked_incrementally_and_matches_the_full_check(name: str, tmp_path: Path) -> None:
    traces, nets, box, expected, scoped = LOCAL[name]
    result = equivalent(tmp_path, board(), board(traces), nets, box)
    assert result.mode == "incremental" and not result.reasons
    assert expected <= gates(result)
    assert scoped <= set(result.scope["checked_nets"]) | {row["net"] for row in result.scope["refilled_pours"]}
    assert result.scope["full_gates"] == ["PCB-VIAS"]


def test_trace_over_a_plane_split(tmp_path: Path) -> None:
    short = [*TRACES[:3], ("USB_DP", [(6, 19), (12, 19, 0, 0.2)]), ("USB_DM", [(6, 21), (12, 21, 0, 0.2)]),
             *TRACES[5:]]
    result = equivalent(tmp_path, board(short, split=True), board(split=True), {"USB_DP", "USB_DM"}, (5, 18, 25, 22))
    assert result.mode == "incremental" and "PCB-REFPLANE" in gates(result)


def test_trace_that_cuts_a_ground_island(tmp_path: Path) -> None:
    def split(at: float) -> Pcb:
        p = Pcb()
        p.comp("J1", "Header", (3, 10), {1: "GND"})
        p.comp("J2", "Header", (16, 10), {1: "GND"})
        p.pour(1, box=(1, 1, 19, 19))
        p.trace("FOREIGN", [(10, 0.5), (10, at, 1, 0.3)])
        return p

    result = equivalent(tmp_path, split(9), split(19.5), {"FOREIGN"}, (9, 0, 11, 20))
    assert result.mode == "incremental" and "PCB-UNROUTED" in gates(result)
    assert [row["net"] for row in result.scope["refilled_pours"]] == ["GND"]


def test_ratlines_send_unrouted_to_the_full_check(tmp_path: Path) -> None:
    before, after = board(), board(plus(("SIG", [(9, 10), (9, 13, 0, 0.25)])))
    before.ratlines = after.ratlines = "<Ratline/>"
    result = equivalent(tmp_path, before, after, {"SIG"}, (8, 9, 10, 14))
    assert result.scope["full_gates"] == ["PCB-UNROUTED", "PCB-VIAS"]


def test_rule_value_change_with_identical_copper_falls_back(tmp_path: Path) -> None:
    r0, r1 = tmp_path / "r0.json", tmp_path / "r1.json"
    r0.write_text("{}")
    r1.write_text('{"signal_width_mm": 0.3}')
    result = equivalent(tmp_path, board(), board(), set(), None, rules=(r0, r1))
    assert result.mode == "full" and result.reasons == ["external rules changed"]
    assert gates(result) == {"PCB-WIDTH"}  # SIG at 0.25 mm is now off the signal width


def test_stackup_change_with_identical_copper_falls_back(tmp_path: Path) -> None:
    result = equivalent(tmp_path, board(), board(layers=("Top", "In1", "Inner2", "Bottom")), set(), None)
    assert result.mode == "full"
    assert "outline, layer stack or exported board policy changed" in result.reasons


def test_zone_definition_change_falls_back(tmp_path: Path) -> None:
    result = equivalent(tmp_path, board(), board(bottom=(0.5, 0.5, 20, 29.5)), set(), None)
    assert result.mode == "full" and "pour definitions changed" in result.reasons


def test_net_class_change_falls_back(tmp_path: Path) -> None:
    a, b = snapshots(tmp_path, board(), board())
    tree = ET.parse(b.board.path)
    next(n for n in tree.findall("Board/Nets/Net") if n.findtext("Name") == "SIG").set("NetClass", "1")
    tree.write(b.board.path, encoding="utf-8")
    b = Snapshot(read_board(b.board.path))
    result = check(a, b, set(), None)
    assert result.new == full_new(a, b)
    assert result.mode == "full" and "net assignment or routing policy changed" in result.reasons


def test_an_edit_outside_its_declared_region_is_refused(tmp_path: Path) -> None:
    a, b = snapshots(tmp_path, board(), board(plus(("SIG", [(9, 10), (9, 13, 0, 0.25)]))))
    with pytest.raises(ValueError, match="outside the editable region"):
        check(a, b, {"SIG"}, (20, 20, 25, 25))  # the new trace is nowhere in the box
    with pytest.raises(ValueError, match="outside the editable region"):
        check(a, b, {"GND"}, None)  # not the net that was edited
    assert check(a, b, {"SIG"}, None).mode == "incremental"


def _random_edit(rng: random.Random, traces: list) -> tuple[list, list, set[str], tuple]:
    """One small edit: add a trace (sometimes through a via), add a lone via, change a width, delete a trace."""
    kind = rng.choice(["add", "add", "via", "width", "delete"])
    net = rng.choice(NETS)
    if kind in ("width", "delete"):
        k = rng.randrange(len(traces))
        net, points = traces[k]
        w = rng.choice([0.1, 0.2, 0.3, 0.6])
        changed = [points[0], *((*p[:3], w, *p[4:]) for p in points[1:])]
        edited = [*traces[:k], (net, changed), *traces[k + 1:]] if kind == "width" else traces[:k] + traces[k + 1:]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return edited, [], {net}, (min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1)
    x, y = rng.uniform(2, 28), rng.uniform(2, 28)
    if kind == "via":
        return traces, [(net, (round(x, 2), round(y, 2)))], {net}, (x - 1, y - 1, x + 1, y + 1)
    angle = rng.randrange(8) * math.pi / 4
    length = rng.uniform(1, 6)
    end = (round(min(28.5, max(1.5, x + length * math.cos(angle))), 2),
           round(min(28.5, max(1.5, y + length * math.sin(angle))), 2))
    layer, width = rng.randrange(4), rng.choice([0.15, 0.2, 0.25, 0.5])
    points = [(round(x, 2), round(y, 2)), (*end, layer, width)]
    if rng.random() < 0.3:
        points[-1] = (*end, layer, width, "via")
        points.append((end[0], round(min(28.5, end[1] + 2), 2), (layer + rng.randrange(1, 4)) % 4, width))
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return [*traces, (net, points)], [], {net}, (min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1)


def test_seeded_random_mutations_match_the_full_check(tmp_path: Path) -> None:
    rng = random.Random(20261220)
    before = Snapshot(read_board(board().write(tmp_path, "before.dipxml")))
    _ = before.route_checks  # a router keeps the before revision's checks; both arms reuse them
    path = tmp_path / "after.dipxml"
    modes: Counter[str] = Counter()
    found = 0
    spent = {"incremental": 0.0, "full": 0.0}
    for trial in range(100):
        traces, vias, nets, box = _random_edit(rng, TRACES)
        board(traces, vias).write(tmp_path, "after.dipxml")
        start = time.perf_counter()
        result = check(before, Snapshot(read_board(path)), nets, box)
        middle = time.perf_counter()
        reference = full_new(before, Snapshot(read_board(path)))
        spent["incremental"] += middle - start
        spent["full"] += time.perf_counter() - middle
        assert result.new == reference, (trial, traces[-1], vias)
        modes[result.mode] += 1
        found += bool(reference)
    print(f"\nrandom mutations: {dict(modes)}, {found} with new findings; incremental {spent['incremental']:.2f} s, "
          f"full {spent['full']:.2f} s, ratio {spent['incremental'] / spent['full']:.2f}")
    assert modes["incremental"] == 100  # copper-only edits: nothing here should need the full check
    assert found >= 30  # the corpus is not a run of clean no-ops
