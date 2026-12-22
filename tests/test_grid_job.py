"""GridJobV1 / CandidateV1: JSON with array hashes both ways, the job builder reproduces router.astar's costs (an
astar path checks out at route_reference's cost), and the independent check rejects every kind of bad path."""

import dataclasses
from types import SimpleNamespace

import numpy as np
import pytest

from makepcb import route_reference as ref
from makepcb.grid_job import Budget, CandidateV1, GridJobV1, check, job_from_map
from makepcb.router import Policy, astar


def grid(layers, ny, nx):
    """All a job builder reads of a router Map."""
    return SimpleNamespace(res=0.05, ny=ny, nx=nx, layers=list(range(layers)), x0=1.0, y0=2.0,
                           d1=np.full((layers, ny, nx), np.inf), n1=np.full((layers, ny, nx), -1, np.int32))


def make_job(free, vfree, starts, goal, pol=Policy(), **kw):
    m = grid(*free.shape)
    return job_from_map(m, free, vfree, starts, goal, pol, list(range(free.shape[0])), net="N", group="g1",
                        source_sha="b" * 64, rule_sha="r" * 64, **kw)


def cand(job, path, cost, status="ok"):
    return CandidateV1(job_sha=job.sha256(), net=job.net, group=job.group, status=status, backend="test",
                       device="none", policy_version=job.policy_version, path=path, cost=cost)


def test_job_json_roundtrip_with_array_hashes(tmp_path):
    rng = np.random.default_rng(1)
    free = rng.random((2, 6, 7)) > 0.2
    goal = np.zeros_like(free)
    goal[1, 5, 6] = True
    job = make_job(free, rng.random((6, 7)) > 0.5, [(0, 0, 0)], goal, Policy(layer_dir={0: "h"}),
                   penalty=rng.random(free.shape), vpenalty=rng.random((6, 7)), start_dir={(0, 0, 0): 2},
                   goal_dir={(1, 5, 6): 0}, budget=Budget(max_iterations=7))
    text = job.to_json()
    np.savez(tmp_path / "job.npz", **job.arrays())
    with np.load(tmp_path / "job.npz") as z:
        arrays = dict(z)
    back = GridJobV1.from_json(text, arrays)
    assert back.to_json() == text and back.sha256() == job.sha256()
    assert back.budget.max_iterations == 7 and back.start_dir == ((0, 0, 0, 2),)
    assert not job.obstacle.flags.writeable            # frozen geometry
    tampered = dict(arrays, obstacle=~arrays["obstacle"])
    with pytest.raises(ValueError, match="obstacle"):
        GridJobV1.from_json(text, tampered)
    with pytest.raises(ValueError, match="arrays"):
        GridJobV1.from_json(text, {k: v for k, v in arrays.items() if k != "penalty"})
    c = cand(job, ((0, 0, 0), (0, 0, 1)), 1.5)
    assert CandidateV1.from_json(c.to_json()) == c


def test_job_refuses_overlapping_terminals():
    free = np.ones((1, 3, 3), bool)
    goal = np.zeros_like(free)
    goal[0, 0, 0] = True
    with pytest.raises(ValueError, match="overlap"):
        make_job(free, np.zeros((3, 3), bool), [(0, 0, 0)], goal)


def axis_job(free, vfree, starts, goal, spans=None):
    job = make_job(free, vfree, starts, goal, Policy(turn_cost=0.0))
    move = job.move.copy()
    move[:, [1, 3, 5, 7]] = np.inf                     # no diagonals
    return dataclasses.replace(job, move=move, via_gap=0, spans=spans or job.spans)


def test_check_rejects_bad_paths():
    # 3 layers 3x4, (0, 1, 1) blocked; vias only at column 0 and 3; blind spans only (0-1, 1-2)
    free = np.ones((3, 3, 4), bool)
    free[0, 1, 1] = False
    vfree = np.zeros((3, 4), bool)
    vfree[:, [0, 3]] = True
    goal = np.zeros_like(free)
    goal[2, 2, 3] = True
    job = axis_job(free, vfree, [(0, 0, 0)], goal, spans=((0, 1), (1, 2)))
    s, v = 1.0, 4.0 / 0.05                             # a straight cell, a via, in astar's units
    good = ((0, 0, 0), (0, 0, 1), (0, 0, 2), (0, 0, 3), (1, 0, 3), (2, 0, 3), (2, 1, 3), (2, 2, 3))
    assert check(job, cand(job, good, 5 * s + 2 * v)) == []
    bad = {
        "obstacle": (((0, 0, 0), (0, 1, 0), (0, 1, 1), (0, 1, 2), (0, 1, 3), (1, 1, 3), (2, 1, 3), (2, 2, 3)),
                     5 * s + 2 * v),
        "neighbour": (((0, 0, 0), (0, 0, 2), (0, 0, 3), (1, 0, 3), (2, 0, 3), (2, 1, 3), (2, 2, 3)), 5 * s + 2 * v),
        "claimed cost": (good, 5 * s + 2 * v - 1.0),
        "no via span": (((0, 0, 0), (0, 0, 1), (0, 0, 2), (0, 0, 3), (2, 0, 3), (2, 1, 3), (2, 2, 3)), 5 * s + v),
        "not a via site": (((0, 0, 0), (0, 0, 1), (1, 0, 1), (2, 0, 1), (2, 0, 2), (2, 0, 3), (2, 1, 3), (2, 2, 3)),
                           5 * s + 2 * v),
        "source set": (good[1:], 4 * s + 2 * v),
        "target set": (good[:-1], 4 * s + 2 * v),
        "diagonal not allowed": (((0, 0, 0), (0, 0, 1), (0, 0, 2), (0, 0, 3), (1, 0, 3), (2, 0, 3), (2, 1, 2),
                                  (2, 2, 3)),
                     5 * s + 2 * v),
    }
    for why, (path, cost) in bad.items():
        problems = check(job, cand(job, path, cost))
        assert problems, why
        assert any(why.split()[-1] in p for p in problems), (why, problems)
    assert check(job, cand(job, None, None, "unreachable")) == []
    assert check(job, cand(job, good, 1.0, "unreachable"))     # a path under a non-ok status
    assert check(dataclasses.replace(job, spans=((0, 2),)), cand(job, good, 5 * s + 2 * v))   # another job


def test_check_reproduces_router_costs():
    """astar paths on seeded two-layer cases (turns, diagonals, via gap, pad entries, penalties) check out under
    the built job at exactly route_reference's cost: the job carries the router's cost model, not a new one."""
    rng = np.random.default_rng(20261220)
    n = 0
    for k in range(40):
        layers, ny, nx = 1 + k % 2, int(rng.integers(6, 12)), int(rng.integers(6, 12))
        free = rng.random((layers, ny, nx)) > 0.3
        vfree = rng.random((ny, nx)) > 0.4
        cells = [(int(rng.integers(layers)), int(c // nx), int(c % nx)) for c in rng.choice(ny * nx, 3, replace=False)]
        starts, goal = cells[:2], np.zeros_like(free)
        goal[cells[2]] = True
        pol = [Policy(), Policy(layer_dir={0: "h", 1: "v"}), Policy(layer_cost={1: 1.3}, via_cost=1.0)][k % 3]
        kw = {"penalty": rng.random(free.shape) * 3, "vpenalty": rng.random((ny, nx)) * 5} if k % 2 else {}
        if k % 4 == 3:
            kw |= {"start_dir": {s: int(rng.integers(8)) for s in starts}, "goal_dir": {cells[2]: int(rng.integers(8))}}
        path = astar(grid(layers, ny, nx), free, vfree, starts, goal, pol, list(range(layers)), kw.get("penalty"),
                     kw.get("vpenalty"), start_dir=kw.get("start_dir"), goal_dir=kw.get("goal_dir"))
        if path is None:
            continue
        cost = ref.path_cost(path, grid(layers, ny, nx), free, vfree, starts, goal, pol, list(range(layers)), **kw)
        job = make_job(free, vfree, starts, goal, pol, **kw)
        assert check(job, cand(job, tuple(path), cost)) == []
        assert check(job, cand(job, tuple(path), cost * 1.001))
        n += 1
    assert n >= 20
