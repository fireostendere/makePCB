"""A supply's copper made as wide as its current needs wherever there is room. The router gives a joint one width, so one tight spot (a pad beside
its via) thinned the whole way from the input to the switch of the Fixture m40 board: 1.1 mm for 10 mm where 1.4 stood free but for the last one."""
from __future__ import annotations

import dataclasses
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from .board_gates import Layout, _carried, _fed_through, _net_copper, _rules
from easyeda_conv.board_reader import Board, Pad
from .cleanup import FabSpace, apply
from easyeda_conv.geom import Point, Shape, distance
from .model import GateResult
from .plan import _Laid
from .router import NECK_MM, Branches, Policy, Route, _edit, _narrow_side, branches

LEAST_MM = 1.0           # a wide piece is no shorter
STEP_MM = 0.1
SHORT_CHAIN_MM = 1.4     # a capacitor link this short has the width its pins allow
CAP_MM = 3.0             # so far from a trace a capacitor's way to its pin is looked at
STEPS = (1.0, 0.85, 0.7, 0.55)          # of the width asked for


def fatten(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy, rules: Path | None) -> list[Route]:
    for _ in range(3):              # wider copper leads the current another way, and that is then the way to widen
        new = _once(board, routes, box, spec, policy, rules)
        if len(new) == len(routes):
            break
        routes = new
    return routes


def _once(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy, rules: Path | None) -> list[Route]:
    nets = sorted({r.net for r in routes})
    feeds = branches(board, nets, rules)
    if not feeds and all(r.width >= policy.width - 0.01 for r in routes if r.layers):
        return routes
    amps = _amps(board, routes, policy, feeds, rules)
    space = FabSpace(board, spec, box)
    laid = _Laid(space)
    for k, r in enumerate(routes):
        laid.lay(str(k), [r])
    out: list[Route] = []
    for k, r in enumerate(routes):
        drawn = max((amps.get(_key(r.net, layer, a, b), 0.0) for a, b, layer in zip(r.points, r.points[1:], r.layers)), default=0.0)
        need = feeds[r.net].width(drawn) if r.net in feeds and drawn > 0.0 else policy.width if r.layers and r.net not in feeds else 0.0
        long = sum(math.dist(a, b) for a, b in zip(r.points, r.points[1:]))
        if r.net in feeds and r.width >= feeds[r.net].needs(drawn) - 0.005:      # it carries that already: wider in places is only uneven (even.py)
            need = 0.0
        if need < r.width + 0.005 or long < (SHORT_CHAIN_MM if r.chain else NECK_MM if r.net not in feeds else 0.0):       # short: the neck at a fine pin, a finger
            out.append(r)
            continue
        laid.lift(str(k))
        pins = [p for p in board.pads if p.net == r.net and not p.via and (r.net in feeds or _narrow_side(p) < need)]
        thin = r.width < 0.45 * need
        rest = [*out, *routes[k + 1:]]
        past = _bypassed(board, [r, *rest], [r], policy) if r.net in feeds else set()
        for size in (1.0, 0.8, 0.6):           # as wide as keeps it off the net's other traces on the way from a capacitor to its pin
            new = _wider(space, r, need * size, pins, LEAST_MM if r.net in feeds and not thin else 2 * STEP_MM, (*STEPS, 0.45, 0.35, 0.25) if thin else STEPS)
            if r.net not in feeds or not _bypassed(board, [*new, *rest], new, policy) - past:
                break
        else:
            new = [r]
        laid.lay(str(k), new)
        out += new
    return out


def _bypassed(board: Board, routes: list[Route], about: list[Route], policy: Policy) -> set[str]:
    """The capacitors near these pieces of a net whose pin its copper reaches past them, by the test of PCB-DECOUPLING."""
    net, parts = about[0].net, Counter(p.owner for p in board.pads if not p.via)
    ways = [Shape((a, b), r.width / 2) for r in about for a, b in zip(r.points, r.points[1:])]
    pads = [p for p in board.pads if p.net == net]
    caps = [p for p in pads if re.fullmatch(r"C\d+", p.owner or "") and parts[p.owner] == 2 and any(distance(w, p.shape) <= CAP_MM for w in ways)]
    pins = [p for p in pads if not p.via and p.owner and (parts[p.owner] >= 3 or re.fullmatch(r"L\d+", p.owner))]
    if not caps or not pins:
        return set()
    alone = apply(dataclasses.replace(board, pads=pads, segments=[x for x in board.segments if x.net == net], turns=[], pours=[]), [_edit(r, policy) for r in routes if r.net == net])
    copper = [*alone.pads, *alone.segments]
    return {c.owner for c in caps if not _fed_through(alone, copper, c, min(pins, key=lambda p: distance(c.shape, p.shape)))}


def _amps(board: Board, routes: list[Route], policy: Policy, feeds: dict[str, Branches], rules: Path | None) -> dict[tuple[str, int, tuple[float, ...]], float]:
    """What each piece of these supplies' copper carries (by _key)."""
    amps: dict[tuple[str, int, tuple[float, ...]], float] = {}
    if not feeds:
        return amps
    whole = apply(board, [_edit(r, policy) for r in routes])
    layout = Layout(whole)
    limits, _oz, _rise, paths = _rules(rules)
    for net in feeds:
        carried, _ = _carried(layout, _net_copper(layout, {net}), net, paths[net], limits[net], GateResult("", ""))
        for node, a in carried.items():
            s = whole.segments[node - len(whole.pads)]
            amps[_key(net, s.layer, s.a, s.b)] = a
    return amps


def _key(net: str, layer: int, a: Point, b: Point) -> tuple[str, int, tuple[float, ...]]:
    p, q = sorted(((round(a[0], 3), round(a[1], 3)), (round(b[0], 3), round(b[1], 3))))
    return net, layer, (*p, *q)


def _wider(space: FabSpace, r: Route, need: float, pins: list[Pad], least: float = LEAST_MM, sizes: tuple[float, ...] = STEPS) -> list[Route]:
    """The route cut into pieces: of every run its longest part with room for it as wide as it may be, up to `need`."""
    def clear(a: Point, b: Point, w: float, layer: int) -> bool:
        shape = Shape((a, b), w / 2)           # into a pin it goes as it was, unless that is far too thin; and never wider than the pin
        return space.segment_ok(shape, layer, r.net) and not any(p.on(layer) and (_narrow_side(p) < w or r.width >= 0.45 * need) and distance(shape, p.shape) <= 0.0 for p in pins)

    pieces: list[tuple[float, Point, Point, int]] = []

    def cut(a: Point, b: Point, layer: int, steps: tuple[float, ...]) -> None:
        long = math.dist(a, b)
        count = max(1, int(long / STEP_MM))
        at = lambda k: (a[0] + (b[0] - a[0]) * k / count, a[1] + (b[1] - a[1]) * k / count)  # noqa: E731
        for n, w in enumerate(math.floor(need * s * 100 + 1e-6) / 100 for s in steps):
            if w < r.width + 0.005:
                break
            free = [clear(at(k), at(k), w, layer) for k in range(count + 1)]
            runs, start = [], None
            for k in range(count + 2):
                if k <= count and free[k]:
                    start = k if start is None else start
                elif start is not None:
                    runs.append((start, k - 1))
                    start = None
            off = math.ceil((w / 2 + 0.15) * count / long) if long else 0
            fits = [(lo if lo == 0 else max(lo, off), hi if hi == count else min(hi, count - off)) for lo, hi in runs]
            fits = [(lo, hi) for lo, hi in fits if (hi - lo) * long / count >= least and clear(at(lo), at(hi), w, layer)]
            if fits:
                lo, hi = max(fits, key=lambda f: f[1] - f[0])
                c, d = ((round(at(k)[0], 4), round(at(k)[1], 4)) if 0 < k < count else (a, b)[k == count] for k in (lo, hi))
                if lo:
                    cut(a, c, layer, steps[n + 1:])
                pieces.append((w, c, d, layer))
                if hi < count:
                    cut(d, b, layer, steps[n + 1:])
                return
        pieces.append((r.width, a, b, layer))

    for a, b, layer in zip(r.points, r.points[1:], r.layers):
        cut(a, b, layer, sizes)
    # a thin piece the round ends of its wider neighbours cover joins nothing: it is made as wide as they are, or the shorter of them as thin
    for _ in range(4 * len(pieces)):
        for k, (w, a, b, layer) in enumerate(pieces):
            wide = [n for n in (k - 1, k + 1) if 0 <= n < len(pieces) and pieces[n][3] == layer and pieces[n][0] > w + 1e-6]
            if wide and math.dist(a, b) < sum(pieces[n][0] for n in wide) / 2 + 0.1:
                up = min(pieces[n][0] for n in wide)
                n = min(wide, key=lambda n: math.dist(*pieces[n][1:3]))
                k, w = (k, up) if clear(a, b, up, layer) else (n, w)
                pieces[k] = (w, *pieces[k][1:])
                break
        else:
            break
    out: list[Route] = []
    for w, a, b, layer in pieces:
        if out and abs(out[-1].width - w) < 1e-6 and out[-1].points[-1] == a:
            out[-1].points.append(b)
            out[-1].layers.append(layer)
        else:
            out.append(dataclasses.replace(r, width=w, points=[a, b], layers=[layer], vias=[]))
    for v in r.vias:
        home = next((p for p in out if any(math.dist(v, q) < 1e-3 for q in p.points)), None)
        if home is None:                 # a via within a run: leave the route as it is
            return [r]
        home.vias.append(v)
    return out
