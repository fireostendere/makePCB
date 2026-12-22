"""Negotiated congestion over the H/V/Z sweep backend for a set of connections, after the idea of PathFinder
(McMurchie and Ebeling, FPGA 1995, https://janders.eecg.utoronto.ca/1387_2015/readings/pathfinder.pdf); written
here from the idea, no code of theirs.

The model is the sweep's own: axis moves at a per-layer cost, vias, per-cell penalties. Each connection is one
sweep_backend.solve whose penalty carries the negotiation: a cell that n connections of other nets use, within
`space` cells on its layer, costs (1 + history) * (1 + present * n) - 1 more to enter (a via pays the sum over the
layers of its cell). The first round routes every connection; each later round rips up and re-solves only the group
that still conflicts, with the present factor grown and history added on every overused cell. A round that leaves
fewer validated connections than the best state so far is rolled back to that state. Stop reasons: "converged" (no
overuse, nothing left to re-solve), "round_cap", "plateau" (no better state for `plateau` rounds), "time".

Coarse then fine: a connection is first solved on a grid COARSE times coarser, where a coarse cell is open when any
of its cells is (so a fine way always has a coarse one, and coarse "unreachable" is final); the box of its coarse
path grown by MARGIN coarse cells is the window of the fine job. The board's masks are sliced, never copied whole;
per job only window-sized arrays are made (the penalty, and the copies GridJobV1 freezes). A window with no way in
it falls back once to the whole board.

The answer is accepted only when `validate`, written from the paths alone and not from the negotiation's occupancy
counts, finds no two connections of different nets closer than `space` cells on a layer (via barrels and every
terminal cell included) and every path passes grid_job.check against the whole-board job without negotiation
costs. Otherwise the incumbent, the largest set of connections that does validate, is returned with accepted False.
"""

from __future__ import annotations

import dataclasses
import time
from collections import Counter, defaultdict

import numpy as np

from . import sweep_backend
from .grid_job import Budget, CandidateV1, Cell, GridJobV1, check
from .sweep_backend import H, V

PRES0, PRES_GROW, HIST = 0.5, 1.6, 1.0     # present factor, its growth per round, history per unit of overuse
COARSE, MARGIN = 4, 2                      # fine cells per coarse cell side; coarse cells kept round the corridor
POLICY = "sweep-negotiate-1"


@dataclasses.dataclass(frozen=True)
class Connection:
    id: str
    net: str
    sources: tuple[Cell, ...]
    targets: tuple[Cell, ...]


@dataclasses.dataclass(frozen=True, eq=False)
class Problem:
    obstacle: np.ndarray                  # bool (layers, ny, nx)
    via_site: np.ndarray                  # bool (ny, nx)
    step: tuple[tuple[float, float], ...]  # per layer: cost of a horizontal and of a vertical move
    via: float
    spans: tuple[tuple[int, int], ...]
    connections: tuple[Connection, ...]
    space: int = 0                        # two nets' cells on a layer must be more than this apart (Chebyshev)
    origin_mm: tuple[float, float] = (0.0, 0.0)
    cell_mm: float = 0.05
    source_sha: str = ""
    rule_sha: str = ""


@dataclasses.dataclass
class Result:
    status: str                           # converged | round_cap | plateau | time
    accepted: bool                        # every connection routed and `validate` found nothing
    paths: dict[str, tuple[Cell, ...]]    # validated paths only: all of them when accepted, else the incumbent
    rounds: int
    problems: list[str]                   # what stood in the way in the last round (empty when accepted)
    solved: list[list[str]]               # connection ids solved, per round
    rolled_back: list[int]                # rounds undone
    wall_s: float
    window_cells: int                     # the largest fine window solved (layers x rows x columns)
    backends: set[str]                    # what the solves actually ran on (CandidateV1.backend)


def _job(p: Problem, c: Connection, box: tuple[int, int, int, int] | None = None, penalty: np.ndarray | None = None,
         blocked: np.ndarray | None = None, budget: Budget = Budget()) -> GridJobV1:
    """The sweep job of one connection in the box (i0, i1, j0, j1) of the board (None: all of it), `blocked`
    (window-sized) added to the obstacles; the terminals outside the box are left out."""
    n, ny, nx = p.obstacle.shape
    i0, i1, j0, j1 = box or (0, ny, 0, nx)
    obstacle = p.obstacle[:, i0:i1, j0:j1]
    if blocked is not None:
        obstacle = obstacle | blocked
    move = np.full((n, 8), np.inf)
    move[:, H] = np.array(p.step)[:, :1]
    move[:, V] = np.array(p.step)[:, 1:]

    def inside(cells: tuple[Cell, ...]) -> np.ndarray:
        return np.array([(L, i - i0, j - j0) for L, i, j in cells if i0 <= i < i1 and j0 <= j < j1],
                        np.int32).reshape(-1, 3)

    return GridJobV1(source_sha=p.source_sha, rule_sha=p.rule_sha, policy_version=POLICY, net=c.net, group=c.id,
                     origin_mm=(p.origin_mm[0] + j0 * p.cell_mm, p.origin_mm[1] + i0 * p.cell_mm),
                     cell_mm=p.cell_mm, layers=tuple(range(n)), obstacle=obstacle,
                     owner=np.full(obstacle.shape, -1, np.int32), via_site=p.via_site[i0:i1, j0:j1],
                     sources=inside(c.sources), targets=inside(c.targets), move=move, spans=p.spans, turn=0.0,
                     via=p.via, via_gap=0, penalty=penalty,
                     vpenalty=None if penalty is None else penalty.sum(axis=0), budget=budget)


def _cost(p: Problem, path: tuple[Cell, ...]) -> float:
    total = 0.0
    for (L, i, _j), (L2, i2, _j2) in zip(path, path[1:]):
        total += p.via if L2 != L else p.step[L][0 if i2 == i else 1]
    return total


def _conflicts(p: Problem, paths: dict[str, tuple[Cell, ...]]) -> tuple[list[str], set[str], set[tuple[str, str]]]:
    """From the paths alone: (problems, connections that cannot be kept, pairs that cannot both be kept)."""
    net = {c.id: c.net for c in p.connections}
    problems: list[str] = []
    broken: set[str] = set()
    used: dict[Cell, set[str]] = defaultdict(set)    # path and via barrel cells
    pads: dict[Cell, set[str]] = defaultdict(set)    # terminal cells, routed or not
    for c in p.connections:
        for cell in (*c.sources, *c.targets):
            pads[tuple(cell)].add(c.id)
        path = paths.get(c.id)
        if not path:
            continue
        job = _job(p, c)
        why = check(job, CandidateV1(job_sha=job.sha256(), net=c.net, group=c.id, status="ok", backend="validate",
                                     device="", policy_version=POLICY, path=tuple(path), cost=_cost(p, path)))
        if why:
            broken.add(c.id)
            problems += [f"{c.id}: {w}" for w in why]
        cells = set(path)
        for (L, i, j), (L2, _i, _j) in zip(path, path[1:]):
            cells.update((k, i, j) for k in range(min(L, L2), max(L, L2) + 1))
        for cell in cells:
            used[cell].add(c.id)
    s = p.space
    pairs: dict[tuple[str, str], Cell] = {}
    for (L, i, j), ids in used.items():
        for di in range(-s, s + 1):
            for dj in range(-s, s + 1):
                y = (L, i + di, j + dj)
                for a in ids:
                    for b in used.get(y, ()):
                        if net[a] != net[b] and a < b:
                            pairs.setdefault((a, b), (L, i, j))
                    for b in pads.get(y, ()):
                        if net[a] != net[b] and a not in broken:
                            broken.add(a)
                            problems.append(f"{a} runs within {s} cells of terminal {y} of {b} (net {net[b]})")
    problems += [f"{a} and {b} (nets {net[a]}, {net[b]}) within {s} cells at {cell}" for (a, b), cell in pairs.items()]
    return problems, broken, set(pairs)


def validate(p: Problem, paths: dict[str, tuple[Cell, ...]]) -> list[str]:
    """Why this set of paths is not valid on the board; empty when it is."""
    return _conflicts(p, paths)[0]


def _keep(p: Problem, paths: dict[str, tuple[Cell, ...]]) -> tuple[list[str], set[str], set[str]]:
    """(problems, the conflicting connections, the largest-first greedy set that validates)."""
    problems, broken, pairs = _conflicts(p, paths)
    keep = set(paths) - broken
    left = {q for q in pairs if set(q) <= keep}
    while left:
        degree = Counter(x for q in left for x in q)
        worst = max(degree, key=lambda x: (degree[x], x))
        keep.discard(worst)
        left = {q for q in left if worst not in q}
    return problems, broken | {x for q in pairs for x in q}, keep


def _cells(path: tuple[Cell, ...], shape: tuple[int, ...], space: int = 0) -> np.ndarray:
    """Flat indices of the cells a path holds (via barrels included), grown by `space` on each layer, each once."""
    cells = list(path) + [(k, i, j) for (L, i, j), (L2, _i, _j) in zip(path, path[1:])
                          for k in range(min(L, L2) + 1, max(L, L2))]
    a = np.array(cells)
    if space:
        r = range(-space, space + 1)
        a = (a[:, None, :] + np.array([(0, di, dj) for di in r for dj in r])[None]).reshape(-1, 3)
        a = a[(a[:, 1] >= 0) & (a[:, 1] < shape[1]) & (a[:, 2] >= 0) & (a[:, 2] < shape[2])]
    return np.unique(np.ravel_multi_index(tuple(a.T), shape))


def _overused(p: Problem, paths: dict[str, tuple[Cell, ...]], fps: dict[str, np.ndarray],
              cover: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """The negotiation's own bookkeeping: per connection whose cells others use, (flat cells, users of other nets)."""
    net = {c.id: c.net for c in p.connections}
    out = {}
    for cid, path in paths.items():
        idx = _cells(path, cover.shape)
        n = cover.reshape(-1)[idx].astype(np.int64) - 1
        for d in fps:
            if d != cid and net[d] == net[cid]:
                n -= np.isin(idx, fps[d])
        if (n > 0).any():
            out[cid] = idx[n > 0], n[n > 0]
    return out


def _coarse_problem(p: Problem) -> Problem:
    i, j = np.arange(0, p.obstacle.shape[1], COARSE), np.arange(0, p.obstacle.shape[2], COARSE)
    return dataclasses.replace(
        p, obstacle=np.logical_and.reduceat(np.logical_and.reduceat(p.obstacle, i, axis=1), j, axis=2),
        via_site=np.logical_or.reduceat(np.logical_or.reduceat(p.via_site, i, axis=0), j, axis=1),
        step=tuple((h * COARSE, v * COARSE) for h, v in p.step), connections=(), cell_mm=p.cell_mm * COARSE)


def _route(p: Problem, cp: Problem, c: Connection, cover: np.ndarray, hist: np.ndarray, pres: float,
           fps: dict[str, np.ndarray], device: str | None,
           deadline: float) -> tuple[tuple[Cell, ...] | None, str, int, str]:
    """One connection under the present costs: (path on the board or None, why not, window cells, backend)."""
    _n, ny, nx = p.obstacle.shape
    budget = lambda: Budget(time_s=max(0.0, deadline - time.perf_counter()))  # noqa: E731
    full = (0, ny, 0, nx)
    terms = np.array((*c.sources, *c.targets))
    box = (max(0, terms[:, 1].min() - MARGIN * COARSE), min(ny, terms[:, 1].max() + 1 + MARGIN * COARSE),
           max(0, terms[:, 2].min() - MARGIN * COARSE), min(nx, terms[:, 2].max() + 1 + MARGIN * COARSE))
    cs = tuple(sorted({(L, i // COARSE, j // COARSE) for L, i, j in c.sources}))
    ct = tuple(sorted({(L, i // COARSE, j // COARSE) for L, i, j in c.targets}))
    backend = ""
    if not set(cs) & set(ct):
        # shortcut: coarse congestion counts every connection, the own net's too; a guide only, the fine job is exact
        ri, rj = np.arange(0, ny, COARSE), np.arange(0, nx, COARSE)
        mean = lambda a: np.add.reduceat(np.add.reduceat(a, ri, axis=1), rj, axis=2) / COARSE ** 2  # noqa: E731
        pen = COARSE * ((1 + mean(hist)) * (1 + pres * mean(cover)) - 1)
        got = sweep_backend.solve(_job(cp, dataclasses.replace(c, sources=cs, targets=ct), penalty=pen,
                                       budget=budget()), device)
        backend = got.backend
        if got.status == "unreachable":
            return None, "unreachable", 0, backend
        if got.status == "ok":
            at = np.array(got.path)[:, 1:]
            box = (max(0, (at[:, 0].min() - MARGIN) * COARSE), min(ny, (at[:, 0].max() + 1 + MARGIN) * COARSE),
                   max(0, (at[:, 1].min() - MARGIN) * COARSE), min(nx, (at[:, 1].max() + 1 + MARGIN) * COARSE))
        else:
            box = full
    net = {d.id: d.net for d in p.connections}
    while True:
        i0, i1, j0, j1 = box
        others = cover[:, i0:i1, j0:j1].astype(np.float64)
        for d, fp in fps.items():
            if d != c.id and net[d] == c.net:
                L, i, j = np.unravel_index(fp, cover.shape)
                inside = (i0 <= i) & (i < i1) & (j0 <= j) & (j < j1)
                others[L[inside], i[inside] - i0, j[inside] - j0] -= 1
        blocked = np.zeros(others.shape, bool)
        for d in p.connections:
            if d.net != c.net:
                for L, i, j in (*d.sources, *d.targets):
                    blocked[L, max(0, i - p.space - i0):max(0, i + p.space + 1 - i0),
                            max(0, j - p.space - j0):max(0, j + p.space + 1 - j0)] = True
        pen = (1 + hist[:, i0:i1, j0:j1]) * (1 + pres * others) - 1
        got = sweep_backend.solve(_job(p, c, box, pen, blocked, budget()), device)
        cells = others.size
        if got.status == "ok":
            return tuple((L, i + i0, j + j0) for L, i, j in got.path), "", cells, got.backend
        if got.status != "unreachable" or box == full:
            return None, f"{got.status}: {'; '.join(got.diagnostics)}", cells, got.backend
        box = full


def negotiate(p: Problem, *, device: str | None = None, max_rounds: int = 30, plateau: int = 6,
              time_s: float = 60.0) -> Result:
    """Route every connection of the problem by negotiated congestion; see the module text."""
    t0 = time.perf_counter()
    deadline = t0 + time_s
    shape = p.obstacle.shape
    cp = _coarse_problem(p)
    cover, hist = np.zeros(shape, np.int32), np.zeros(shape)
    flat = cover.reshape(-1)
    paths: dict[str, tuple[Cell, ...]] = {}
    fps: dict[str, np.ndarray] = {}
    why: dict[str, str] = {}
    group = [c.id for c in p.connections]
    conns = {c.id: c for c in p.connections}
    best: tuple | None = None        # (key, paths, fps, group, keep)
    pres, stale, status, rounds = PRES0, 0, "round_cap", 0
    solved: list[list[str]] = []
    rolled: list[int] = []
    problems: list[str] = []
    window, backends = 0, set()
    for r in range(1, max_rounds + 1):
        solved.append(group)
        for cid in group:
            if time.perf_counter() > deadline:
                status = "time"
                break
            if cid in fps:
                flat[fps.pop(cid)] -= 1
                del paths[cid]
            path, why[cid], cells, backend = _route(p, cp, conns[cid], cover, hist, pres, fps, device, deadline)
            window = max(window, cells)
            backends.add(backend)
            if path is not None:
                paths[cid], fps[cid] = path, _cells(path, shape, p.space)
                flat[fps[cid]] += 1
        if status == "time":
            break
        rounds = r
        over = _overused(p, paths, fps, cover)
        for idx, n in over.values():
            hist.reshape(-1)[idx] += HIST * n
        problems, conflicted, keep = _keep(p, paths)
        problems += [f"{cid}: {why[cid]}" for cid in conns if cid not in paths]
        key = (len(keep), -sum(len(idx) for idx, _ in over.values()))
        retry = {cid for cid in conns if cid not in paths and not why[cid].startswith("unreachable")}
        group = [cid for cid in conns if cid in set(over) | conflicted | retry]
        if best is None or key > best[0]:
            best, stale = (key, dict(paths), dict(fps), group, keep), 0
        else:
            stale += 1
            if len(keep) < best[0][0]:     # rollback: negotiate on from the best state, history kept
                paths, fps, group = dict(best[1]), dict(best[2]), best[3]
                cover[:] = 0
                for fp in fps.values():
                    flat[fp] += 1
                rolled.append(r)
        if not group:
            status = "converged"
            break
        if stale >= plateau:
            status = "plateau"
            break
        pres *= PRES_GROW
    final = {cid: best[1][cid] for cid in sorted(best[4])} if best else {}
    recheck = validate(p, final)
    if recheck:                          # cannot happen if _keep is right; never hand out what does not validate
        problems, final = problems + [f"incumbent failed revalidation: {w}" for w in recheck], {}
    accepted = status == "converged" and len(final) == len(conns)
    return Result(status=status, accepted=accepted, paths=final, rounds=rounds, problems=[] if accepted else problems,
                  solved=solved, rolled_back=rolled, wall_s=time.perf_counter() - t0, window_cells=window,
                  backends=backends - {""})
