"""A coarse global router over tiles of the fine grid, whose result is a soft corridor for router.astar.

Each tile of `tile` x `tile` cells (the last row and column of tiles may be narrower) gets, per layer and direction
of travel, the number of tracks that fit through its narrowest cross-section of the fine free mask. Every
connection takes the cheapest path over tiles; tiles over capacity cost more each round, and keep a history cost
(PathFinder negotiation) for a few rounds. The negotiation stops on no overflow ("converged"), on the round cap
("round-cap"), or when the overflow total has not improved for `patience` rounds ("plateau": not converged).

A connection's corridor is its tile path grown by `margin` tiles, given as astar's `penalty` array: a cell outside it
costs `cost` more per move, none is forbidden. `fine_route` searches inside the corridor's box under that penalty and,
when that fails, falls back to the router's own unguided search, and says so.
"""

from __future__ import annotations

import dataclasses
import heapq
import math
from collections import Counter

import numpy as np

from .router import Map, Policy, Search, _reachable, _search, astar

Tile = tuple[int, int]
H, V = 0, 1          # direction of travel: along j (across columns), along i (across rows)
STEPS = ((0, 1, H), (0, -1, H), (1, 0, V), (-1, 0, V))


def capacity(free: np.ndarray, tile: int, pitch: int) -> np.ndarray:
    """Tracks per (layer, direction, tile row, tile column). A horizontal track crosses every column of the tile, so
    the column with the fewest free cells bounds it; free cells are track centres, so n of them in a column hold
    1 + (n - 1) // pitch tracks."""
    rows, cols = np.arange(0, free.shape[1], tile), np.arange(0, free.shape[2], tile)
    out = np.zeros((free.shape[0], 2, len(rows), len(cols)), np.int64)
    for L, layer in enumerate(free.astype(np.int64)):
        out[L, H] = np.minimum.reduceat(np.add.reduceat(layer, rows, axis=0), cols, axis=1)
        out[L, V] = np.minimum.reduceat(np.add.reduceat(layer, cols, axis=1), rows, axis=0)
    return np.where(out > 0, 1 + (out - 1) // pitch, 0)


@dataclasses.dataclass
class Global:
    tile: int
    capacity: np.ndarray                  # (layers, 2, tile rows, tile columns), see capacity()
    paths: list[list[Tile] | None]        # per connection: tiles from its start to its goal; None: no coarse path
    overflow: int                         # tracks over capacity, summed, in the returned paths
    rounds: int
    stop: str                             # "converged", "round-cap" or "plateau"


def _usage(path: list[Tile], use: np.ndarray, sign: int) -> None:
    """Charge the tiles between the ends with the directions the path moves through them. A connection's own end
    tiles are not charged: its pins are there whatever the coarse route."""
    for a, t, b in zip(path, path[1:], path[2:]):
        for d in {H if a[0] == t[0] else V, H if t[0] == b[0] else V}:
            use[d, t[0], t[1]] += sign


def _path(cap: np.ndarray, use: np.ndarray, hist: np.ndarray, pres: float, a: Tile, b: Tile) -> list[Tile] | None:
    """A* over (tile, direction in); a move into a tile, and a turn in it, costs (1 + history) * (1 + overuse)."""
    ny, nx = cap.shape[1:]

    def price(d: int, t: Tile) -> float:
        i, j = t
        return (1.0 + hist[d, i, j]) * (1.0 + pres * max(0, use[d, i, j] + 1 - cap[d, i, j]))

    start = (a, 2)
    g = {start: 0.0}
    came: dict = {start: None}
    q = [(abs(a[0] - b[0]) + abs(a[1] - b[1]), 0.0, start)]
    while q:
        _f, gs, s = heapq.heappop(q)
        if gs > g[s]:
            continue
        t, d = s
        if t == b:
            out = []
            while s is not None:
                out.append(s[0])
                s = came[s]
            return out[::-1]
        for di, dj, d2 in STEPS:
            u = (t[0] + di, t[1] + dj)
            if not (0 <= u[0] < ny and 0 <= u[1] < nx):
                continue
            step = 0.0
            if t != a and d2 != d:                 # a turn in t uses its other direction too
                if not cap[d2, t[0], t[1]]:
                    continue
                step += price(d2, t)
            if u == b:
                step += 1.0
            elif not cap[d2, u[0], u[1]]:
                continue
            else:
                step += price(d2, u)
            ng = gs + step
            if ng < g.get((u, d2), math.inf):
                g[(u, d2)], came[(u, d2)] = ng, s
                heapq.heappush(q, (ng + abs(u[0] - b[0]) + abs(u[1] - b[1]), ng, (u, d2)))
    return None


def global_route(free: np.ndarray, connections: list[tuple[tuple[int, int], tuple[int, int]]], *, tile: int = 40,
                 pitch: int = 5, rounds: int = 8, patience: int = 2) -> Global:
    """Coarse paths for connections given as ((i, j), (i, j)) fine cells. `free`: (layers, ny, nx) track centres;
    `pitch`: cells from one track's centre to the next (width + gap). The paths of the round with least overflow."""
    cap = capacity(free, tile, pitch).sum(axis=0)
    use = np.zeros_like(cap)
    hist = np.zeros(cap.shape, np.float64)
    ends = [((a[0] // tile, a[1] // tile), (b[0] // tile, b[1] // tile)) for a, b in connections]
    paths: list[list[Tile] | None] = [None] * len(ends)
    best: tuple[int, int, list] = (-1, -1, [])
    pres = 0.5
    for r in range(rounds):
        for k, (a, b) in enumerate(ends):
            if paths[k] is not None:
                _usage(paths[k], use, -1)
            paths[k] = _path(cap, use, hist, pres, a, b)
            if paths[k] is not None:
                _usage(paths[k], use, 1)
        over = np.maximum(use - cap, 0)
        total = int(over.sum())
        if best[0] < 0 or total < best[0]:
            best = (total, r, list(paths))
        if total == 0:
            return Global(tile, cap, best[2], 0, r + 1, "converged")
        if r - best[1] >= patience:
            return Global(tile, cap, best[2], best[0], r + 1, "plateau")
        hist += over
        pres *= 2.0
    return Global(tile, cap, best[2], best[0], rounds, "round-cap")


def corridor(g: Global, k: int | list[int], shape: tuple[int, int, int], margin: int = 1,
             cost: float = 1.0) -> np.ndarray | None:
    """astar's penalty for connection k (or the union of several, a net's): 0 on the cells of its tile path grown by
    `margin` tiles, `cost` elsewhere (a read-only (layers, ny, nx) view). None: no coarse path, search unguided."""
    paths = [g.paths[x] for x in ([k] if isinstance(k, int) else k) if g.paths[x] is not None]
    if not paths:
        return None
    tiles = np.zeros(g.capacity.shape[1:], bool)
    for ti, tj in (t for path in paths for t in path):
        tiles[max(0, ti - margin):ti + margin + 1, max(0, tj - margin):tj + margin + 1] = True
    cells = np.repeat(np.repeat(tiles, g.tile, axis=0), g.tile, axis=1)[:shape[1], :shape[2]]
    return np.broadcast_to(np.where(cells, 0.0, cost).astype(np.float32), shape)


def fine_route(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
               pol: Policy, allowed: list[int], guide: np.ndarray | None, budget: int, *,
               penalty: np.ndarray | None = None, vpenalty: np.ndarray | None = None,
               start_dir: dict | None = None, goal_dir: dict | None = None, search: Search | None = None,
               stats: Counter[str] | None = None,
               deadline: float | None = None) -> tuple[list[tuple[int, int, int]] | None, bool]:
    """Cells as router.astar returns them, and whether the unguided fallback (router._search) was needed. The guided
    search runs in the box of the corridor and the starts, under `penalty` plus the corridor's."""
    stats = Counter() if stats is None else stats
    if guide is not None:
        rows, cols = np.nonzero(guide[0] == 0)
        i0, i1 = min(rows.min(), *(s[1] for s in starts)), max(rows.max(), *(s[1] for s in starts))
        j0, j1 = min(cols.min(), *(s[2] for s in starts)), max(cols.max(), *(s[2] for s in starts))
        sl = np.s_[i0:i1 + 1, j0:j1 + 1]
        if _reachable(free[:, *sl], [(L, i - i0, j - j0) for L, i, j in starts], goal[:, *sl], vfree[sl], allowed):
            stats["corridor"] += 1
            cells = astar(m, free, vfree, starts, goal, pol, allowed, guide if penalty is None else penalty + guide,
                          vpenalty, budget, start_dir, goal_dir, window=(i0, i1, j0, j1), stats=stats,
                          deadline=deadline)
            if cells is not None:
                return cells, False
    stats["global-fallback"] += 1
    return _search(m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty, budget, start_dir or {},
                   goal_dir or {}, search or Search(), stats, deadline=deadline), True
