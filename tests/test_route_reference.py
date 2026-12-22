"""route_reference (full heading-state A*) against router.astar (one state per cell): every obstacle mask of a
4x3 one-layer grid, seeded one- and two-layer cases with vias, penalties and pad entries, and a brute force that
checks the oracle itself from first principles. Run with -s to see the counts and timings."""

import math
import time
from types import SimpleNamespace

import numpy as np

from makepcb import route_reference as ref
from makepcb.router import Policy, astar

TOL = 1e-6


def grid(layers, ny, nx):
    return SimpleNamespace(res=0.05, ny=ny, nx=nx, layers=list(range(layers)))   # all astar reads of a Map


def brute(free, start, end, per45):
    """Least cost of any walk on one layer, by Bellman-Ford over (previous cell, cell): moves of length 1 or sqrt 2
    to the 8 neighbours, a bend of k * 45 degrees costs k * per45, sharper than 90 degrees is not allowed."""
    ny, nx = free.shape

    def nbrs(c):
        near = [(c[0] + di, c[1] + dj) for di in (-1, 0, 1) for dj in (-1, 0, 1) if di or dj]
        return [n for n in near if 0 <= n[0] < ny and 0 <= n[1] < nx and (free[n] or n == end)]

    best = {(start, n): math.dist(start, n) for n in nbrs(start)}
    changed = True
    while changed:
        changed = False
        for (p, c), v in list(best.items()):
            if c == end:
                continue
            a = math.atan2(c[0] - p[0], c[1] - p[1])
            for n in nbrs(c):
                bend = round(abs(math.remainder(math.atan2(n[0] - c[0], n[1] - c[1]) - a, 2 * math.pi)) / (math.pi / 4))
                w = v + math.dist(c, n) + per45 * bend
                if bend <= 2 and w < best.get((c, n), math.inf) - 1e-12:
                    best[c, n], changed = w, True
    return min((v for (_p, c), v in best.items() if c == end), default=None)


def compare(m, free, vfree, starts, goal, pol, allowed, tally, **kw):
    """Both searches on one case: the oracle reaches whatever astar reaches, astar's path is legal under the same
    rules and never cheaper than the oracle's; cases astar misses or pays more for are counted."""
    t = time.perf_counter()
    stats = {"expanded": 0}
    e = astar(m, free, vfree, starts, goal, pol, allowed, kw.get("penalty"), kw.get("vpenalty"),
              start_dir=kw.get("start_dir"), goal_dir=kw.get("goal_dir"), stats=stats)
    t1 = time.perf_counter()
    r = ref.search(m, free, vfree, starts, goal, pol, allowed, **kw)
    t2 = time.perf_counter()
    assert r.reason != "cap" and (e is None or r.reason == "ok"), "the oracle missed a way astar found"
    tally["time_astar"] += t1 - t
    tally["time_ref"] += t2 - t1
    if e is None:
        tally["unreachable" if r.reason == "unreachable" else "astar-missed"] += 1
        if r.reason == "ok":   # a real way: astar's one heading per cell turned it away
            assert ref.path_cost(r.cells, m, free, vfree, starts, goal, pol, allowed, **kw) is not None
        return r
    ce = ref.path_cost(e, m, free, vfree, starts, goal, pol, allowed, **kw)
    assert ce is not None, "astar returned a path its own rules do not allow"
    assert abs(ref.path_cost(r.cells, m, free, vfree, starts, goal, pol, allowed, **kw) - r.cost) < TOL
    assert r.cost <= ce + TOL
    tally["expanded_astar"] += stats["expanded"]
    tally["expanded_ref"] += r.expanded
    if ce > r.cost + TOL:
        tally["worse"] += 1
        tally["gaps"].append((ce - r.cost) / r.cost)
    else:
        tally["same"] += 1
    return r


def new_tally():
    return {"unreachable": 0, "astar-missed": 0, "same": 0, "worse": 0, "gaps": [], "time_astar": 0.0, "time_ref": 0.0,
            "expanded_astar": 0, "expanded_ref": 0}


def report(name, t):
    gaps = t["gaps"]
    print(f"\n{name}: unreachable={t['unreachable']} astar-missed={t['astar-missed']} same={t['same']}"
          f" astar-worse={t['worse']} gap mean={np.mean(gaps) if gaps else 0:.4f} max={max(gaps, default=0):.4f}"
          f" time astar={t['time_astar']:.3f}s ref={t['time_ref']:.3f}s"
          f" expanded astar={t['expanded_astar']} ref={t['expanded_ref']}")


def test_every_mask_of_a_tiny_grid():
    m, pol = grid(1, 3, 4), Policy()
    start, end = (0, 0, 0), (0, 2, 3)
    goal = np.zeros((1, 3, 4), bool)
    goal[end] = True
    vfree = np.zeros((3, 4), bool)
    tally = new_tally()
    for mask in range(4096):
        free = ((mask >> np.arange(12)) & 1).astype(bool).reshape(1, 3, 4)
        r = compare(m, free, vfree, [start], goal, pol, [0], tally)
        b = brute(free[0], start[1:], end[1:], pol.turn_cost / m.res)
        assert (b is None) == (r.cost is None) and (b is None or abs(b - r.cost) < TOL), mask
    report("4x3 exhaustive", tally)
    assert (tally["unreachable"], tally["astar-missed"], tally["same"], tally["worse"]) == PINNED_TINY


def seeded_cases(n=150, seed=20261220):
    rng = np.random.default_rng(seed)
    policies = [Policy(), Policy(layer_dir={0: "h", 1: "v"}), Policy(layer_cost={1: 1.3}, via_cost=1.0)]
    for k in range(n):
        layers, ny, nx = 1 + k % 2, int(rng.integers(6, 13)), int(rng.integers(6, 13))
        free = rng.random((layers, ny, nx)) > rng.uniform(0.2, 0.5)
        vfree = (rng.random((ny, nx)) > 0.4) if layers == 2 else np.zeros((ny, nx), bool)
        cells = [(int(rng.integers(layers)), int(c // nx), int(c % nx)) for c in rng.choice(ny * nx, 5, replace=False)]
        starts, ends = cells[:int(rng.integers(1, 3))], cells[2:2 + int(rng.integers(1, 4))]
        goal = np.zeros_like(free)
        for c in ends:
            goal[c] = True
        kw = {}
        if k % 3 == 1:
            kw["penalty"] = rng.random(free.shape) * 8 * (rng.random(free.shape) < 0.15)
            kw["vpenalty"] = rng.random((ny, nx)) * 20
        if k % 5 == 2:
            kw["start_dir"] = {s: int(rng.integers(8)) for s in starts}
            kw["goal_dir"] = {c: int(rng.integers(8)) for c in ends}
        yield grid(layers, ny, nx), free, vfree, starts, goal, policies[k % 3], list(range(layers)), kw


def test_seeded_one_and_two_layer_cases():
    tally = new_tally()
    for m, free, vfree, starts, goal, pol, allowed, kw in seeded_cases():
        compare(m, free, vfree, starts, goal, pol, allowed, tally, **kw)
    report("seeded", tally)
    assert (tally["unreachable"], tally["astar-missed"], tally["same"], tally["worse"]) == PINNED_SEEDED


def test_bounded_window_cap_is_not_unreachable():
    m, pol = grid(1, 20, 20), Policy()
    free = np.ones((1, 20, 20), bool)
    goal = np.zeros_like(free)
    goal[0, 19, 19] = True
    vfree = np.zeros((20, 20), bool)
    args = (m, free, vfree, [(0, 0, 0)], goal, pol, [0])
    whole = ref.search(*args)
    assert whole.reason == "ok" and whole.expanded > 1
    assert ref.bounded(*args, (0, 19, 0, 19), 0.0, cap=whole.expanded).cost == whole.cost
    capped = ref.bounded(*args, (0, 19, 0, 19), 0.0, cap=1)
    assert capped.reason == "cap" and capped.cost is None and capped.expanded == 1
    assert ref.bounded(*args, (0, 5, 0, 5), 0.2, cap=10**6).reason == "unreachable"   # goal outside the window
    free[0, :, 10] = False
    assert ref.bounded(*args, (0, 19, 0, 19), 0.0, cap=10**6).reason == "unreachable"


# (unreachable, astar missed a reachable goal, same cost, astar dearer), measured 2026-12-20; a router change that
# moves these is a change in quality to look at, not a number to update blindly
PINNED_TINY = (1552, 0, 2288, 256)
PINNED_SEEDED = (3, 2, 125, 20)


def test_reference_window_takes_the_exact_path_only_when_it_is_cheaper():
    """Search.reference_window on the seeded cases: wherever astar's path bends or it found none, the result costs
    what the exact search costs; never more than astar's own path; and some cases do improve."""
    from collections import Counter
    from makepcb.router import Search, _bends, _search
    better = found = 0
    for m, free, vfree, starts, goal, pol, allowed, kw in seeded_cases():
        args = (m, free, vfree, starts, goal, pol, allowed, kw.get("penalty"), kw.get("vpenalty"), 10**6,
                kw.get("start_dir") or {}, kw.get("goal_dir") or {})
        plain = _search(*args, Search(escalate=False), Counter())
        stats = Counter()
        hooked = _search(*args, Search(escalate=False, reference_window=True), stats)
        exact = ref.search(m, free, vfree, starts, goal, pol, allowed, **kw)
        if exact.reason != "ok":
            assert hooked is None and plain is None
            continue
        cost = ref.path_cost(hooked, m, free, vfree, starts, goal, pol, allowed, **kw)
        if plain is None:
            found += 1
            assert abs(cost - exact.cost) < TOL
        else:
            own = ref.path_cost(plain, m, free, vfree, starts, goal, pol, allowed, **kw)
            assert cost <= own + TOL and (not _bends(plain) or abs(cost - exact.cost) < TOL)
            better += cost < own - TOL
    assert better + found > 0
