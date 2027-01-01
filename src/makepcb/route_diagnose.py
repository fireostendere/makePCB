"""Why the open connections of a board stay open: read-only evidence on the router's own grid and masks.

For every piece of a net still apart from the rest (the pieces as router._in_pieces counts them): its terminals,
whether a trace of the net can leave each on each allowed layer, the nearest legal via cell it reaches, and a reason
from REASONS. The masks are the router's at the narrowest width and via it may try for the net, so a piece whose
flood (8 moves, vias wherever one may stand, no turn rule: more than astar allows) never reaches the rest cannot be
joined without changing copper already on the board; the owners of the cells that close that flood are named, with
coordinates. A piece the flood joins to the rest gets route_reference's exact verdict instead. Never routes, never
changes the board.

The masks are router._masks itself, with the pair guard (`guard`), lanes (Policy.lane), route guides and thermal
pads of the rules file as route() applies them. Not modelled: impedance policies.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from pathlib import Path

import numpy as np

from . import route_reference
from .board_gates import JLCPCB_LIMITS, Layout, _fab_value, _pieces, _rules_data
from easyeda_conv.board_reader import Board
from .mains import mark
from .pour_fill import refill
from .router import (DIRS, MARGIN, Map, PairGuard, Policy, _lanes, _masks, _pairs, _seg_dist, _terminal_cells,
                     supply_policies)
from .route_guides import read_guides

KEEPOUT, EDGE, OBSTACLE, WINDOW = "<keepout>", "<edge>", "<obstacle>", "<window>"
REASONS = (
    "no_escape",             # no terminal of the piece can be left by a trace of the net on any allowed layer
    "no_via_site",           # closed in on its layers, and not one cell it reaches takes a via
    "enclosed_by_net",       # closed in, a net's copper among what closes it
    "enclosed_by_keepout",   # ... no net, a route keepout
    "edge",                  # ... the board edge
    "enclosed_by_obstacle",  # ... a hole or a pad of no net
    "window",                # ... only the side of the box the router searches
    "no_legal_path",         # the flood joins it, the exact search under astar's turn and via rules does not
    "cap_hit",               # the exact search gave up: proves nothing
    "routable",              # a legal way exists on the copper as it is: the router's order or budget left it
)
TILE_MM = 1.0


@dataclasses.dataclass
class Blocker:
    owner: str                                   # a net, KEEPOUT, EDGE, OBSTACLE or WINDOW
    layer: str
    cells: int                                   # cells of the ring that closes the piece it holds on this layer
    at: tuple[float, float]                      # the one of them nearest the rest of the net (mm)
    box: tuple[float, float, float, float]       # x0, y0, x1, y1 of them all (mm)
    cuts: bool                                   # this owner's copper alone gone (nets, keepouts), a way opens


@dataclasses.dataclass
class Terminal:
    ref: str                                     # "R5.1", or "trace"
    at: tuple[float, float]
    escape: dict[str, bool]                      # allowed layer it is on -> a trace of the net can leave it there


@dataclasses.dataclass
class Finding:
    net: str
    group: int                                   # the piece, ordered as the router orders them: 0 the largest
    reason: str                                  # one of REASONS
    terminals: list[Terminal]
    via_site: tuple[float, float] | None         # the legal via cell the piece reaches nearest its first terminal
    blockers: list[Blocker]


@dataclasses.dataclass
class Diagnosis:
    findings: list[Finding]
    congestion: dict[str, list[list[float]]]     # layer -> rows (from the box's y0) of TILE_MM tiles: share free
    pairs: list[tuple[str, str]]                 # differential pairs with a net still open

    def conflicts(self) -> dict[tuple[str, int], set[str]]:
        """Open piece (net, group) -> the nets whose copper closes it in."""
        out = {(f.net, f.group): {b.owner for b in f.blockers if not b.owner.startswith("<")} for f in self.findings}
        return {k: v for k, v in out.items() if v}


def _flood(passable: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]],
           allowed: list[int]) -> np.ndarray:
    """Every cell reached from the starts: 8 moves over passable cells, a layer change where a via may stand.
    Row runs, as router._reachable floods, but keeping the region."""
    seen = np.zeros_like(passable)
    work = list(starts)
    _, ny, nx = passable.shape

    def push(L: int, i: int, lo: int, cells: np.ndarray) -> None:
        work.extend((L, i, lo + int(k)) for k in np.flatnonzero(cells & ~np.r_[False, cells[:-1]]))

    while work:
        L, i, j = work.pop()
        if seen[L, i, j] or not passable[L, i, j]:
            continue
        row = passable[L, i]
        left, right = np.flatnonzero(~row[:j]), np.flatnonzero(~row[j + 1:])
        lo = int(left[-1]) + 1 if len(left) else 0
        hi = j + 1 + int(right[0]) if len(right) else nx
        seen[L, i, lo:hi] = True
        a, b = max(lo - 1, 0), min(hi + 1, nx)
        for ii in (i - 1, i + 1):
            if 0 <= ii < ny:
                push(L, ii, a, passable[L, ii, a:b] & ~seen[L, ii, a:b])
        for other in allowed:
            if other != L:
                push(other, i, lo, passable[other, i, lo:hi] & vfree[i, lo:hi] & ~seen[other, i, lo:hi])
    return seen


def _ring(region: np.ndarray) -> np.ndarray:
    """The cells next to the region (8 ways, same layer) outside it."""
    ny, nx = region.shape[1:]
    grown = np.zeros((region.shape[0], ny + 2, nx + 2), bool)
    for dj, di in DIRS:
        grown[:, 1 + di:ny + 1 + di, 1 + dj:nx + 1 + dj] |= region
    return grown[:, 1:-1, 1:-1] & ~region


def _without(board: Board, net: str) -> Board:
    """The board less the net's copper: on its Map, d1/n1 are the nearest other copper, as Map.foreign sees it."""
    own = {(round(p.at[0], 3), round(p.at[1], 3)) for p in board.pads if p.net == net and p.hole > 0}
    return dataclasses.replace(
        board, pads=[p for p in board.pads if p.net != net], segments=[s for s in board.segments if s.net != net],
        holes=[h for h in board.holes if (round(h[0][0], 3), round(h[0][1], 3)) not in own])


def diagnose(board: Board, box: tuple[float, float, float, float], nets: list[str] | None = None, *,
             rules: Path | None = None, policy: Policy | None = None, policies: dict[str, Policy] | None = None,
             guard: PairGuard | None = None, cap: int = 20_000) -> Diagnosis:
    """Arguments as router.route's (`nets` None: every net with a pad); `cap`: states for each exact search."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    spec = spec if isinstance(spec, dict) else {}
    base = policy or Policy()
    board = mark(board, rules)
    nets = nets or sorted({p.net for p in board.pads if p.net and not p.via})
    auto: set[str] = set()
    if policies is None:
        policies = supply_policies(board, nets, rules, base)
        auto = set(policies)
    m = Map(board, box, spec)
    from .board_gates import _thermal_pads
    masks = {"guard": guard, "guards": {}, "lanes": _lanes(board, box, spec, base),
             "thermal": [p for _name, p in _thermal_pads(board, data)],
             "guides": read_guides(board, data["route_guides"]) if "route_guides" in data else {}}
    pieces = _pieces(Layout(refill(board, set(nets))), True)
    edge_grow = max(0.0, (_fab_value(spec, "copper_to_edge_mm", len(m.layers) > 2) or 0.2) - m.space)
    findings: list[Finding] = []
    for net in nets:
        nodes_of: dict[int, list[int]] = defaultdict(list)
        pad_of = {}
        for node, p in enumerate(board.pads):
            if p.net == net and (p.drilled or not p.via):
                nodes_of[pieces[node]].append(node)
                pad_of[node] = p
        for k, s in enumerate(board.segments):
            if s.net == net:
                nodes_of[pieces[len(board.pads) + k]].append(len(board.pads) + k)
        # open as router._in_pieces counts it: every layer, at the narrowest width the net may take
        inside = min(policies.get(net, base).width, base.width)
        groups = sorted((g for g in nodes_of.values() if _terminal_cells(m, board, g, pad_of, inside, m.layers)[0]),
                        key=len, reverse=True)
        if len(groups) > 1:
            pol = base if net in auto else policies.get(net, base)     # an automatic supply falls back to base
            findings += _net(board, m, net, groups, pad_of, pol, base, spec, edge_grow, cap, masks)
    known = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
    open_nets = {f.net for f in findings}
    pairs = [(a, b) for a, b, _gap in _pairs(board, sorted(known)) if a in open_nets or b in open_nets]
    return Diagnosis(findings, _congestion(board, m, base), pairs)


def _net(board: Board, m: Map, net: str, groups: list[list[int]], pad_of: dict, pol: Policy, base: Policy,
         spec: dict, edge_grow: float, cap: int, masks: dict) -> list[Finding]:
    # the most room the router can have for this net: its narrowest width (router.route's fall-backs)
    width = max(pol.min_width, min(pol.width, base.width))
    allowed = [m.li[x] for x in (pol.layers or m.layers) if x in m.li and x not in board.plane_layers]
    names = [m.layers[L] for L in allowed]
    need, _vneed, _fd, _mask, _via, free, vfree, _pen, region = _masks(
        m, m, board, net, dataclasses.replace(pol, width=width), allowed, base, guard=masks["guard"],
        guards=masks["guards"], lanes=masks["lanes"], thermal=masks["thermal"], guide=masks["guides"].get(net))
    starts, dirs, raw = [], [], []
    for g in groups:
        d: dict = {}
        cells = _terminal_cells(m, board, g, pad_of, width, names, free, d)[0]
        starts.append(cells if region is None else [c for c in cells if region[c]])
        dirs.append(d)
        raw.append(_terminal_cells(m, board, g, pad_of, width, names)[0])
    passable = free.copy()
    for cells in starts:          # a trace of the net the route may end on need not be clear itself (router too)
        for c in cells:
            passable[c] = True
    # the pieces the flood joins: (region, groups)
    comps: list[tuple[np.ndarray, list[int]]] = []
    for k, cells in enumerate(starts):
        home = [c for c, (reg, _) in enumerate(comps) if cells and all(reg[s] for s in cells)]
        if home:
            comps[home[0]][1].append(k)
            continue
        reg = _flood(passable, vfree, cells, allowed) if cells else np.zeros_like(free)
        ks = [k]
        for c in reversed(range(len(comps))):
            if any(starts[o] and reg[starts[o][0]] for o in comps[c][1]):
                ks += comps.pop(c)[1]
        comps.append((reg, sorted(ks)))
    main = max(range(len(comps)), key=lambda c: (int(comps[c][0].sum()), -comps[c][1][0]))
    goal = np.zeros_like(free)
    for k in comps[main][1]:
        for c in starts[k]:
            goal[c] = True
    toward = np.argwhere(goal)[:, 1:]
    toward = toward[::max(1, len(toward) // 64)]
    om: Map | None = None
    out: list[Finding] = []
    for c, (region, ks) in enumerate(comps):
        reachable = np.argwhere(region.any(axis=0) & vfree) if len(allowed) > 1 else np.empty((0, 2), int)
        blockers: list[Blocker] = []
        if c == main:
            reason_of = {}
            for k in ks[1:]:     # to the others of the piece, as the router joins each piece to the tree
                ends = np.zeros_like(free)
                goal_dir: dict = {}
                for o in ks:
                    if o != k:
                        for cell in starts[o]:
                            ends[cell] = True
                        goal_dir.update(dirs[o])
                found = route_reference.search(m, free, vfree, starts[k], ends, dataclasses.replace(pol, width=width),
                                               allowed, start_dir=dirs[k], goal_dir=goal_dir, cap=cap)
                reason_of[k] = {"ok": "routable", "unreachable": "no_legal_path", "cap": "cap_hit"}[found.reason]
        else:
            om = om or Map(_without(board, net), (m.x0, m.y0, m.x1, m.y1), spec)
            own_raw = [cell for k in ks for cell in raw[k]]
            blockers = _blockers(m, om, region, own_raw, free, vfree, allowed, need, goal, toward, edge_grow)
            if not region.any():
                reason = "no_escape"
            elif len(allowed) > 1 and not len(reachable):
                reason = "no_via_site"
            else:
                kinds = {b.owner if b.owner.startswith("<") else "net" for b in blockers}
                reason = next(r for kind, r in (("net", "enclosed_by_net"), (KEEPOUT, "enclosed_by_keepout"),
                                                (EDGE, "edge"), (OBSTACLE, "enclosed_by_obstacle"),
                                                (WINDOW, "window")) if kind in kinds)
            reason_of = {k: reason for k in ks}
        for k, reason in reason_of.items():
            terms = []
            for node in groups[k]:
                p = pad_of.get(node)
                seg = None if p is not None else board.segments[node - len(board.pads)]
                on = ({seg.layer} if seg else set(m.layers) if p.layers is None else p.layers) & set(names)
                terms.append(Terminal(f"{p.owner}.{p.number}" if p else "trace", p.at if p else seg.a, {
                    board.layer_name(x): bool(_terminal_cells(m, board, [node], pad_of, width, [x], free)[0])
                    for x in sorted(on)}))
            site = None
            if len(reachable) and region.any():
                i0, j0 = m.ij(*terms[0].at)
                i, j = reachable[int(np.argmin(np.hypot(reachable[:, 0] - i0, reachable[:, 1] - j0)))]
                site = m.xy(int(i), int(j))
            out.append(Finding(net, k, reason, terms, site, blockers))
    return sorted(out, key=lambda f: f.group)


def _blockers(m: Map, om: Map, region: np.ndarray, raw: list, free: np.ndarray, vfree: np.ndarray,
              allowed: list[int], need: float, goal: np.ndarray, toward: np.ndarray,
              edge_grow: float) -> list[Blocker]:
    """Who holds the cells that close the region (its terminals' own blocked entries when it is empty). A net or the
    keepouts is kept when taking it away alone lets the flood out (`cuts`: as far as the rest of the net); a net
    that only stands inside the region is dropped, unless no net or keepout lets it out alone (several together)."""
    ring = _ring(region) if region.any() else np.zeros_like(region)
    if not region.any():
        for cell in raw:
            ring[cell] = not free[cell]
    L, I, J = np.nonzero(ring)
    keep = om.keep + om.space if om.keep is not None else np.full(om.d1.shape, np.inf, np.float32)
    names = {v: n for n, v in om.ids.items()}
    x, y = m.x0 + J * m.res, m.y0 + I * m.res
    ol = list(m.board.outline)
    to_edge = (np.min([_seg_dist(x, y, a, b) for a, b in zip(ol, ol[1:] + ol[:1])], axis=0)
               if len(ol) > 1 and len(L) else np.full(len(L), np.inf))
    owner = [KEEPOUT if keep[c] <= om.d1[c] else names[int(om.n1[c])] if om.n1[c] >= 0
             else EDGE if abs(max(e - edge_grow, 0.0) - float(om.d1[c])) < 1e-3 else OBSTACLE
             for c, e in zip(zip(L, I, J), to_edge)]
    cells: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
    for o, l_, i, j in zip(owner, L, I, J):
        cells[o, int(l_)].append((int(i), int(j)))
    border = np.zeros(region.shape[1:], bool)
    border[[0, -1], :] = border[:, [0, -1]] = True
    for l_, i, j in np.argwhere(region & border):
        cells[WINDOW, int(l_)].append((int(i), int(j)))
    verdict: dict[str, tuple[bool, bool]] = {}     # owner -> (lets the flood out, reaches the rest)
    for o in {o for o, _ in cells if o == KEEPOUT or not o.startswith("<")}:
        only = ((keep < need) & (om.d1 >= need) if o == KEEPOUT
                else (om.n1 == om.ids[o]) & (om.d2 >= need) & (keep >= need))
        opened = free | only
        opened[[x for x in range(len(m.layers)) if x not in allowed]] = False
        seeds = [c for c in raw if opened[c]] + [tuple(c) for c in np.argwhere(region)[:1]]
        grown = _flood(opened | region | goal, vfree, seeds, allowed)
        cuts = bool((grown & goal).any())
        verdict[o] = (cuts or bool((grown & ~region & ~only).any()), cuts)
    if not any(out for out, _ in verdict.values()):
        verdict = {o: (True, False) for o in verdict}
    found = []
    for (o, l_), ij in sorted(cells.items()):
        if o in verdict and not verdict[o][0]:
            continue
        a = np.array(ij)
        k = (int(np.argmin(np.min(np.hypot(a[:, None, 0] - toward[None, :, 0], a[:, None, 1] - toward[None, :, 1]),
                                  axis=1))) if len(toward) else 0)
        (x0, y0), (x1, y1) = m.xy(*map(int, a.min(axis=0))), m.xy(*map(int, a.max(axis=0)))
        found.append(Blocker(o, m.board.layer_name(m.layers[l_]), len(ij), m.xy(*ij[k]), (x0, y0, x1, y1),
                             verdict.get(o, (True, False))[1]))
    return found


def _congestion(board: Board, m: Map, base: Policy) -> dict[str, list[list[float]]]:
    """Per layer and TILE_MM tile: the share of cells a trace of the base width of a new net may take."""
    t = max(1, round(TILE_MM / m.res))
    fd = m.d1 if m.keep is None else np.minimum(m.d1, m.keep + m.space)
    ok = (fd >= base.width / 2 + m.space + MARGIN).astype(np.uint16)
    rows, cols = np.arange(0, m.ny, t), np.arange(0, m.nx, t)
    count = np.add.reduceat(np.add.reduceat(ok, rows, axis=1).astype(np.int64), cols, axis=2)
    size = np.outer(np.diff(np.r_[rows, m.ny]), np.diff(np.r_[cols, m.nx]))
    return {board.layer_name(layer): (count[k] / size).round(3).tolist() for k, layer in enumerate(m.layers)}
