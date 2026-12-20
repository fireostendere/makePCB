"""Exact reference for router.astar: A* over the whole state (layer, i, j, heading, cells since the last via).

router.astar keeps one state per layer and cell, with the heading of the best way found to it, so a dearer way in
whose heading makes the next moves cheaper is lost. This search keeps every heading, and the count of cells since
the last via that astar's _via_behind rule looks back over, with the same moves, turn limits, costs, masks, entry
rules and window: its cost is the optimum astar approximates. An oracle for tests, and a bounded local search:
`bounded` stops at a hard cap on expanded states and says so ("cap" proves nothing, unlike "unreachable").
"""

from __future__ import annotations

import dataclasses
import heapq
import math
from collections.abc import Callable, Iterator

import numpy as np

from .router import DIRS, Map, Policy

VIA_GAP = 8          # astar: _via_behind(came, s, 8), no layer change within the last 8 cells
State = tuple[int, int, int, int, int]   # layer index, i, j, heading (8: none yet / after a via), cells since a via


@dataclasses.dataclass
class Result:
    reason: str                                  # "ok", "unreachable" (in the window) or "cap" (gave up)
    cost: float | None = None                    # in astar's units: mm / m.res
    cells: list[tuple[int, int, int]] | None = None
    expanded: int = 0


def _stepper(m: Map, free: np.ndarray, vfree: np.ndarray, goal: np.ndarray, policy: Policy, allowed: list[int],
             penalty: np.ndarray | None, vpenalty: np.ndarray | None, start_dir: dict, goal_dir: dict,
             window: tuple[int, int, int, int]) -> tuple[Callable[[State], Iterator[tuple[State, float]]], float]:
    """The moves out of a state with their costs, as astar makes them; and the least cost per cell length."""
    i0, i1, j0, j1 = window
    cost_of = np.array([policy.layer_cost.get(L, 1.0) for L in m.layers])
    # astar's move table (it is built inline there)
    move = np.array([[(1.41421356 if dj and di else 1.0) * cost_of[k] * (
        1.0 + policy.off_dir * (0.0 if policy.layer_dir.get(L) not in ("h", "v") else
                                0.5 if dj and di else
                                float((di != 0) == (policy.layer_dir[L] == "h"))))
        for dj, di in DIRS] for k, L in enumerate(m.layers)])
    turn_step, entry_step, via_step = policy.turn_cost / m.res, policy.entry_turn / m.res, policy.via_cost / m.res
    per_length = float((move / np.array([math.hypot(dj, di) for dj, di in DIRS])).min())

    def steps(s: State) -> Iterator[tuple[State, float]]:
        L, i, j, d0, gap = s
        for d, (dj, di) in enumerate(DIRS):
            t = 0 if d0 == 8 else min((d - d0) % 8, (d0 - d) % 8)
            if t > 2:
                continue
            ii, jj = i + di, j + dj
            if not (i0 <= ii <= i1 and j0 <= jj <= j1) or not (free[L, ii, jj] or goal[L, ii, jj]):
                continue
            step = move[L, d] + turn_step * t + (penalty[L, ii, jj] if penalty is not None else 0.0)
            if d0 == 8 and (L, i, j) in start_dir:
                te = min((d - start_dir[L, i, j] - 4) % 8, (start_dir[L, i, j] + 4 - d) % 8)
                if te > 2:
                    continue
                step += entry_step * (te == 2)
            if (L, ii, jj) in goal_dir and goal[L, ii, jj]:
                te = min((d - goal_dir[L, ii, jj]) % 8, (goal_dir[L, ii, jj] - d) % 8)
                if te > 2:
                    continue
                step += entry_step * (te == 2)
            yield (L, ii, jj, d, min(gap + 1, VIA_GAP)), float(step)
        if vfree[i, j] and gap >= VIA_GAP:
            for L2 in allowed:
                if L2 != L and free[L2, i, j]:
                    yield (L2, i, j, 8, 0), via_step + (float(vpenalty[i, j]) if vpenalty is not None else 0.0)

    return steps, per_length


def search(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
           policy: Policy, allowed: list[int], penalty: np.ndarray | None = None,
           vpenalty: np.ndarray | None = None, start_dir: dict | None = None, goal_dir: dict | None = None, *,
           window: tuple[int, int, int, int] | None = None, cap: int | None = None) -> Result:
    """The cheapest way astar's moves allow from a start to a goal cell (at least one move), arguments as astar's.
    Exact for nonnegative penalties: the heuristic (octile distance to the nearest goal times the least cost per
    cell length) never overestimates."""
    window = window or (0, m.ny - 1, 0, m.nx - 1)
    i0, i1, j0, j1 = window
    gi = np.argwhere(goal[:, i0:i1 + 1, j0:j1 + 1])[:, 1:] + (i0, j0)
    if not len(gi):
        return Result("unreachable")
    steps, per_length = _stepper(m, free, vfree, goal, policy, allowed, penalty, vpenalty, start_dir or {},
                                 goal_dir or {}, window)
    hcache: dict[tuple[int, int], float] = {}

    def h(i: int, j: int) -> float:
        v = hcache.get((i, j))
        if v is None:
            d = np.abs(gi - (i, j))
            v = hcache[i, j] = per_length * float(np.min(d.max(axis=1) + (math.sqrt(2) - 1) * d.min(axis=1)))
        return v

    g: dict[State, float] = {}
    came: dict[State, State | None] = {}
    q: list[tuple[float, float, State]] = []
    for L, i, j in starts:
        s = (L, i, j, 8, VIA_GAP)
        g[s], came[s] = 0.0, None
        heapq.heappush(q, (h(i, j), 0.0, s))
    n = 0
    while q:
        _f, gs, s = heapq.heappop(q)
        if gs > g[s]:
            continue
        if goal[s[:3]] and came[s] is not None:
            cells = []
            while s is not None:
                cells.append(s[:3])
                s = came[s]
            return Result("ok", gs, cells[::-1], n)
        if cap is not None and n >= cap:
            return Result("cap", expanded=n)
        n += 1
        for nxt, step in steps(s):
            ng = gs + step
            if ng < g.get(nxt, math.inf):
                g[nxt], came[nxt] = ng, s
                heapq.heappush(q, (ng + h(nxt[1], nxt[2]), ng, nxt))
    return Result("unreachable", expanded=n)


def bounded(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
            policy: Policy, allowed: list[int], box: tuple[int, int, int, int], margin_mm: float, cap: int,
            **kw) -> Result:
    """`search` in the cells box (i0, i1, j0, j1) grown by margin_mm, giving up ("cap") after `cap` states."""
    pad = math.ceil(margin_mm / m.res)
    i0, i1, j0, j1 = box
    window = max(0, i0 - pad), min(m.ny - 1, i1 + pad), max(0, j0 - pad), min(m.nx - 1, j1 + pad)
    return search(m, free, vfree, starts, goal, policy, allowed, window=window, cap=cap, **kw)


def path_cost(cells: list[tuple[int, int, int]], m: Map, free: np.ndarray, vfree: np.ndarray,
              starts: list[tuple[int, int, int]], goal: np.ndarray, policy: Policy, allowed: list[int],
              penalty: np.ndarray | None = None, vpenalty: np.ndarray | None = None,
              start_dir: dict | None = None, goal_dir: dict | None = None,
              window: tuple[int, int, int, int] | None = None) -> float | None:
    """What a path of cells (astar's or this module's) costs under the same rules; None when a move is illegal."""
    if not cells or cells[0] not in starts or not goal[cells[-1]] or len(cells) < 2:
        return None
    steps, _ = _stepper(m, free, vfree, goal, policy, allowed, penalty, vpenalty, start_dir or {}, goal_dir or {},
                        window or (0, m.ny - 1, 0, m.nx - 1))
    s, total = (*cells[0], 8, VIA_GAP), 0.0
    for cell in cells[1:]:
        found = next(((nxt, c) for nxt, c in steps(s) if nxt[:3] == cell), None)
        if found is None:
            return None
        s, total = found[0], total + found[1]
    return total
