"""H/V/Z sweep backend against an independent Dijkstra on the same axis-aligned cost model: every obstacle mask of
tiny grids, seeded one- to three-layer cases with blind and through spans and penalties, and the named cases (cheap
long way over a dear direct one, unreachable, blind vs through, the iteration cap, a job it must refuse). Every
path it returns is walked by grid_job.check. The torch test runs only where torch imports."""

import dataclasses
import heapq
import math
from types import SimpleNamespace

import numpy as np
import pytest

from makepcb.grid_job import Budget, check, job_from_map
from makepcb.router import Policy
from makepcb.sweep_backend import solve

TOL = 1e-9


def grid(layers, ny, nx):
    return SimpleNamespace(res=0.05, ny=ny, nx=nx, layers=list(range(layers)), x0=0.0, y0=0.0,
                           d1=np.full((layers, ny, nx), np.inf), n1=np.full((layers, ny, nx), -1, np.int32))


def axis_job(free, vfree, starts, goal, pol=None, spans=None, **kw):
    """The router's job for these masks with diagonals shut, no turn cost and no via gap: the sweep's model."""
    n = free.shape[0]
    job = job_from_map(grid(*free.shape), free, vfree, starts, goal, pol or Policy(turn_cost=0.0), list(range(n)),
                       net="N", group="g", source_sha="s", rule_sha="r", **kw)
    move = job.move.copy()
    move[:, [1, 3, 5, 7]] = np.inf
    return dataclasses.replace(job, move=move, via_gap=0, spans=job.spans if spans is None else spans)


def dijkstra(job):
    """Least cost from a source to a target written from the model's statement alone: four straight moves at the
    layer's cost into a free (or target) cell plus its penalty; a via at a via site onto a free cell of a layer a
    span shares, at the via cost plus its penalty."""
    n, ny, nx = job.obstacle.shape
    targets = {tuple(c) for c in job.targets.tolist()}
    best = {tuple(c): 0.0 for c in job.sources.tolist()}
    q = [(0.0, c) for c in best]
    heapq.heapify(q)
    straight = {(0, 1): 0, (1, 0): 2, (0, -1): 4, (-1, 0): 6}     # (di, dj) -> router.DIRS index
    while q:
        g, (L, i, j) = heapq.heappop(q)
        if g > best[L, i, j]:
            continue
        if (L, i, j) in targets:
            return g
        nxt = []
        for (di, dj), d in straight.items():
            c = (L, i + di, j + dj)
            if 0 <= c[1] < ny and 0 <= c[2] < nx and (not job.obstacle[c] or c in targets):
                nxt.append((c, job.move[L, d] + (job.penalty[c] if job.penalty is not None else 0.0)))
        if job.via_site[i, j]:
            for b in range(n):
                shared = any(t <= min(L, b) and max(L, b) <= u for t, u in job.spans)
                if b != L and not job.obstacle[b, i, j] and shared:
                    nxt.append(((b, i, j), job.via + (job.vpenalty[i, j] if job.vpenalty is not None else 0.0)))
        for c, w in nxt:
            if g + w < best.get(c, math.inf):
                best[c] = g + w
                heapq.heappush(q, (g + w, c))
    return None


def agree(job, device=None):
    want = dijkstra(job)
    got = solve(job, device)
    assert got.status == ("unreachable" if want is None else "ok"), (got.status, got.diagnostics, want)
    assert check(job, got) == [], check(job, got)
    if want is not None:
        assert abs(got.cost - want) <= TOL * max(1.0, want)
    return got


def test_every_mask_of_tiny_grids():
    goal = np.zeros((1, 3, 4), bool)
    goal[0, 2, 3] = True
    reached = 0
    for mask in range(4096):
        free = ((mask >> np.arange(12)) & 1).astype(bool).reshape(1, 3, 4)
        reached += agree(axis_job(free, np.zeros((3, 4), bool), [(0, 0, 0)], goal)).status == "ok"
    goal2 = np.zeros((2, 2, 2), bool)
    goal2[1, 1, 1] = True
    for mask in range(256):
        free = ((mask >> np.arange(8)) & 1).astype(bool).reshape(2, 2, 2)
        for vmask in range(16):
            vfree = ((vmask >> np.arange(4)) & 1).astype(bool).reshape(2, 2)
            reached += agree(axis_job(free, vfree, [(0, 0, 0)], goal2)).status == "ok"
    assert 0 < reached < 8192


def seeded_jobs(n=150, seed=20261220):
    rng = np.random.default_rng(seed)
    spans_of = {1: [()], 2: [((0, 1),)], 3: [((0, 2),), ((0, 1), (1, 2)), ((0, 1),), ((1, 2),)]}
    for k in range(n):
        layers, ny, nx = 1 + k % 3, int(rng.integers(5, 15)), int(rng.integers(5, 15))
        free = rng.random((layers, ny, nx)) > rng.uniform(0.15, 0.45)
        vfree = rng.random((ny, nx)) > 0.3
        cells = [(int(rng.integers(layers)), int(c // nx), int(c % nx)) for c in rng.choice(ny * nx, 6, replace=False)]
        starts, goal = cells[:int(rng.integers(1, 3))], np.zeros_like(free)
        for c in cells[3:3 + int(rng.integers(1, 4))]:
            goal[c] = True
        pol = [Policy(turn_cost=0.0), Policy(turn_cost=0.0, layer_dir={0: "h", 1: "v", 2: "h"}),
               Policy(turn_cost=0.0, layer_cost={1: 1.3}, via_cost=1.0)][k % 3]
        kw = {}
        if k % 2:
            kw = {"penalty": rng.random(free.shape) * 8 * (rng.random(free.shape) < 0.2),
                  "vpenalty": rng.random((ny, nx)) * 20}
        spans = spans_of[layers][k % len(spans_of[layers])]
        yield axis_job(free, vfree, starts, goal, pol, spans, **kw)


def test_seeded_cases_match_dijkstra():
    statuses = [agree(job).status for job in seeded_jobs()]
    assert statuses.count("ok") > 100 and "unreachable" in statuses


def test_cheap_long_way_beats_dear_direct_one():
    free = np.ones((1, 5, 9), bool)
    goal = np.zeros_like(free)
    goal[0, 2, 8] = True
    penalty = np.zeros(free.shape)
    penalty[0, 2, 1:8] = 50.0                         # the straight row costs 50 a cell more
    got = agree(axis_job(free, np.zeros((5, 9), bool), [(0, 2, 0)], goal, penalty=penalty))
    assert got.cost == pytest.approx(10.0)            # up, 8 along, down: 10 cells, versus 8 + 7 * 50
    assert all(i != 2 for _L, i, _j in got.path[1:-1])


def test_unreachable_is_unreachable():
    free = np.ones((2, 4, 6), bool)
    free[:, :, 3] = False                             # a wall on both layers
    goal = np.zeros_like(free)
    goal[1, 0, 5] = True
    got = agree(axis_job(free, np.ones((4, 6), bool), [(0, 0, 0)], goal))
    assert got.status == "unreachable" and got.path is None and got.cost is None


def test_blind_and_through_vias():
    # layers 0 and 2 open, inner layer 1 shut but for one cell at (0, 2); source on 0, target on 2
    free = np.ones((3, 1, 5), bool)
    free[1] = False
    free[1, 0, 2] = True
    goal = np.zeros_like(free)
    goal[2, 0, 4] = True
    args = free, np.ones((1, 5), bool), [(0, 0, 0)], goal
    v = 4.0 / 0.05
    through = agree(axis_job(*args, spans=((0, 2),)))
    assert through.cost == pytest.approx(4 + v)                       # one via straight from 0 to 2
    blind = agree(axis_job(*args, spans=((0, 1), (1, 2))))
    assert blind.cost == pytest.approx(4 + 2 * v)                     # two stacked blind vias at the open cell
    assert [c for c in blind.path if c[0] == 1] == [(1, 0, 2)]
    assert agree(axis_job(*args, spans=((0, 1),))).status == "unreachable"   # no span reaches layer 2


def test_iteration_cap_is_cap_not_unreachable():
    free = np.ones((1, 7, 7), bool)
    free[0, 1, :6] = free[0, 3, 1:] = free[0, 5, :6] = False         # a serpentine
    goal = np.zeros_like(free)
    goal[0, 6, 0] = True
    job = axis_job(free, np.zeros((7, 7), bool), [(0, 0, 0)], goal)
    full = agree(job)
    assert full.budget_used["iterations"] > 2
    tight = dataclasses.replace(job, budget=Budget(max_iterations=2))
    capped = solve(tight)
    assert capped.status == "cap" and capped.path is None and check(tight, capped) == []


def test_router_job_with_unmodelled_terms_is_unsupported():
    free = np.ones((2, 4, 4), bool)
    goal = np.zeros_like(free)
    goal[1, 3, 3] = True
    job = job_from_map(grid(2, 4, 4), free, np.ones((4, 4), bool), [(0, 0, 0)], goal, Policy(), [0, 1], net="N",
                       group="g", source_sha="s", rule_sha="r", start_dir={(0, 0, 0): 0})
    got = solve(job)
    assert got.status == "unsupported" and got.path is None
    said = " ".join(got.diagnostics)
    for term in ("diagonal", "turn cost", "pad entry", "between vias"):
        assert term in said


def test_numpy_labels():
    free = np.ones((1, 2, 3), bool)
    goal = np.zeros_like(free)
    goal[0, 1, 2] = True
    got = solve(axis_job(free, np.zeros((2, 3), bool), [(0, 0, 0)], goal))
    assert got.backend == "numpy-cpu" and got.device.startswith("cpu") and got.peak_bytes > 0 and got.wall_s > 0


def test_torch_matches_numpy():
    torch = pytest.importorskip("torch", reason="torch is not importable in this interpreter (optional backend)")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    for job in seeded_jobs(30):
        got, ref = agree(job, device), solve(job)
        assert got.path == ref.path or abs(got.cost - ref.cost) <= TOL * max(1.0, ref.cost)
        if device == "cuda":
            assert got.backend == ("torch-rocm" if torch.version.hip else "torch-cuda")
            assert got.device == torch.cuda.get_device_name(0)
        else:
            assert got.backend == "torch-cpu"
