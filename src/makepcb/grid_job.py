"""GridJobV1 and CandidateV1: one connection as a frozen grid problem, and what a backend returns for it.

A backend gets a GridJobV1 and returns a CandidateV1. It gets no board object and no file path, so it cannot write
anything; whether its path is taken is decided by `check`, which walks the path under the job's own rules and
recomputes its cost, whatever the backend says.

Costs are router.astar's, in its units (cells: a straight step costs 1 times its layer's factors, a term the Policy
gives in mm is divided by the cell size), from the router's Policy: a planar move costs the job's
`move[layer, direction]` (router.DIRS order; inf: the move is not allowed) plus `turn` per 45 degrees of bend (no
bend sharper than 90 degrees) plus the cell's `penalty`; a via costs `via` plus the cell's `vpenalty`, needs a via
site, a free cell on the layer it lands on, `via_gap` planar moves since the last via, and a span in `spans` that
holds both layers (through: the whole stack; blind: part of it). `start_dir` / `goal_dir` are astar's pad entry
rules: the first move out of a start cell, the last into a goal cell, turn at most 90 degrees from the pad's stub,
and a right angle costs `entry_turn`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from typing import Any

import numpy as np

from .route_reference import VIA_GAP
from .router import DIRS, Map, Policy

SCHEMA = "makepcb.gridjob.v1"
CANDIDATE_SCHEMA = "makepcb.candidate.v1"
STATUSES = ("ok", "unreachable", "cap", "error", "unsupported")
ARRAYS = ("obstacle", "owner", "via_site", "sources", "targets", "move", "penalty", "vpenalty")
Cell = tuple[int, int, int]      # layer index, i (row, y), j (column, x)


@dataclasses.dataclass(frozen=True)
class Budget:
    max_iterations: int = 10_000     # sweeps of a sweep backend
    max_expansions: int = 4_000_000  # states of a heap search (astar's default budget)
    time_s: float = 60.0


def _sha(a: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()


def _frozen(a: np.ndarray | None, dtype: Any) -> np.ndarray | None:
    if a is None:
        return None
    a = np.array(a, dtype=dtype, copy=True)
    a.setflags(write=False)
    return a


@dataclasses.dataclass(frozen=True, eq=False)
class GridJobV1:
    source_sha: str                       # the board file the geometry came from
    rule_sha: str                         # the rule deck
    policy_version: str                   # sha256 of the router Policy the costs came from
    net: str
    group: str                            # the piece of the net being joined
    origin_mm: tuple[float, float]        # x, y of cell (0, 0)
    cell_mm: float
    layers: tuple[int, ...]               # the board's copper layer ids, in stack order: the layer axis of arrays
    obstacle: np.ndarray                  # bool (layers, ny, nx): no trace of this net's width may centre here
    owner: np.ndarray                     # int32 (layers, ny, nx): the router's net id of the copper there, -1 none
    via_site: np.ndarray                  # bool (ny, nx): a via of this net fits here
    sources: np.ndarray                   # int32 (k, 3) cells the path may start at
    targets: np.ndarray                   # int32 (k, 3) cells it may end at
    move: np.ndarray                      # float64 (layers, 8)
    spans: tuple[tuple[int, int], ...]    # (top, bottom) layer index spans a via may have, inclusive
    turn: float
    via: float
    via_gap: int
    entry_turn: float = 0.0
    start_dir: tuple[tuple[int, int, int, int], ...] = ()   # (layer, i, j, direction into the pad)
    goal_dir: tuple[tuple[int, int, int, int], ...] = ()
    penalty: np.ndarray | None = None     # float64 (layers, ny, nx) added on entering a cell
    vpenalty: np.ndarray | None = None    # float64 (ny, nx) added to a via there
    budget: Budget = Budget()

    def __post_init__(self) -> None:
        for name, dtype in (("obstacle", bool), ("owner", np.int32), ("via_site", bool), ("sources", np.int32),
                            ("targets", np.int32), ("move", np.float64), ("penalty", np.float64),
                            ("vpenalty", np.float64)):
            object.__setattr__(self, name, _frozen(getattr(self, name), dtype))
        n, ny, nx = self.obstacle.shape
        if (len(self.layers) != n or self.owner.shape != self.obstacle.shape or self.via_site.shape != (ny, nx)
                or self.move.shape != (n, 8)):
            raise ValueError("array shapes disagree with the layer stack and grid")
        if not len(self.sources) or not len(self.targets):
            raise ValueError("empty source or target set")
        if set(map(tuple, self.sources.tolist())) & set(map(tuple, self.targets.tolist())):
            raise ValueError("source and target sets overlap")   # a path is at least one move
        if any(not 0 <= a < b < n for a, b in self.spans):
            raise ValueError("via spans must be (top, bottom) with top < bottom inside the stack")

    def arrays(self) -> dict[str, np.ndarray]:
        return {k: getattr(self, k) for k in ARRAYS if getattr(self, k) is not None}

    def to_json(self) -> str:
        doc = {f.name: getattr(self, f.name) for f in dataclasses.fields(self) if f.name not in ARRAYS}
        doc["budget"] = dataclasses.asdict(self.budget)
        doc["arrays"] = {k: {"dtype": str(a.dtype), "shape": list(a.shape), "sha256": _sha(a)}
                         for k, a in self.arrays().items()}
        return json.dumps({"schema": SCHEMA, **doc}, sort_keys=True)

    def sha256(self) -> str:
        return hashlib.sha256(self.to_json().encode()).hexdigest()

    @classmethod
    def from_json(cls, text: str, arrays: dict[str, np.ndarray]) -> GridJobV1:
        """The job back from its JSON and its arrays (e.g. an .npz); an array whose dtype, shape or sha256 is not
        the one the JSON names, a missing or an extra array, is refused."""
        doc = json.loads(text)
        if doc.pop("schema") != SCHEMA:
            raise ValueError("not a GridJobV1")
        meta = doc.pop("arrays")
        if set(meta) != set(arrays):
            raise ValueError(f"arrays {sorted(arrays)} do not match the job's {sorted(meta)}")
        for k, a in arrays.items():
            a = np.asarray(a)
            if str(a.dtype) != meta[k]["dtype"] or list(a.shape) != meta[k]["shape"] or _sha(a) != meta[k]["sha256"]:
                raise ValueError(f"array {k} does not match its sha256, dtype or shape")
        doc["budget"] = Budget(**doc["budget"])
        for k in ("origin_mm", "layers"):
            doc[k] = tuple(doc[k])
        for k in ("spans", "start_dir", "goal_dir"):
            doc[k] = tuple(tuple(x) for x in doc[k])
        return cls(**doc, **arrays)


@dataclasses.dataclass(frozen=True)
class CandidateV1:
    job_sha: str
    net: str
    group: str
    status: str                           # one of STATUSES
    backend: str                          # e.g. numpy-cpu, torch-rocm, torch-cuda
    device: str
    policy_version: str
    path: tuple[Cell, ...] | None = None  # source cell first
    cost: float | None = None
    diagnostics: tuple[str, ...] = ()
    wall_s: float | None = None
    peak_bytes: int | None = None         # None: not measured
    budget_used: dict[str, float] = dataclasses.field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps({"schema": CANDIDATE_SCHEMA, **dataclasses.asdict(self)}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> CandidateV1:
        doc = json.loads(text)
        if doc.pop("schema") != CANDIDATE_SCHEMA:
            raise ValueError("not a CandidateV1")
        doc["diagnostics"] = tuple(doc["diagnostics"])
        if doc["path"] is not None:
            doc["path"] = tuple(tuple(c) for c in doc["path"])
        return cls(**doc)


def policy_version(policy: Policy) -> str:
    return hashlib.sha256(json.dumps(dataclasses.asdict(policy), sort_keys=True, default=str).encode()).hexdigest()


def job_from_map(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[Cell], goal: np.ndarray, policy: Policy,
                 allowed: list[int], *, net: str, group: str, source_sha: str, rule_sha: str,
                 penalty: np.ndarray | None = None, vpenalty: np.ndarray | None = None,
                 start_dir: dict[Cell, int] | None = None, goal_dir: dict[Cell, int] | None = None,
                 budget: Budget = Budget()) -> GridJobV1:
    """The job router.astar solves for one connection, from the same arguments route() hands astar."""
    cost_of = [policy.layer_cost.get(L, 1.0) for L in m.layers]
    # astar's move table (built inline there)
    move = np.array([[(1.41421356 if dj and di else 1.0) * cost_of[k] * (
        1.0 + policy.off_dir * (0.0 if policy.layer_dir.get(L) not in ("h", "v") else
                                0.5 if dj and di else
                                float((di != 0) == (policy.layer_dir[L] == "h"))))
        for dj, di in DIRS] for k, L in enumerate(m.layers)])
    shut = np.ones(len(m.layers), bool)
    shut[allowed] = False
    owner = np.where(m.d1 <= 0, m.n1, -1)
    return GridJobV1(
        source_sha=source_sha, rule_sha=rule_sha, policy_version=policy_version(policy), net=net, group=group,
        origin_mm=(float(m.x0), float(m.y0)), cell_mm=float(m.res), layers=tuple(m.layers),
        obstacle=~free | shut[:, None, None],       # route() closes the layers a net may not use the same way
        owner=owner, via_site=vfree, sources=np.array(starts, np.int32).reshape(-1, 3),
        targets=np.argwhere(goal), move=move,
        spans=((0, len(m.layers) - 1),) if len(m.layers) > 1 else (),   # the router drills every via through
        turn=policy.turn_cost / m.res, via=policy.via_cost / m.res, via_gap=VIA_GAP,
        entry_turn=policy.entry_turn / m.res,
        start_dir=tuple((*c, d) for c, d in sorted((start_dir or {}).items())),
        goal_dir=tuple((*c, d) for c, d in sorted((goal_dir or {}).items())),
        penalty=penalty, vpenalty=vpenalty, budget=budget)


def joins(job: GridJobV1, a: int, b: int) -> bool:
    """A via may join layers a and b: one of the job's spans holds both."""
    return any(top <= min(a, b) and max(a, b) <= bottom for top, bottom in job.spans)


def check(job: GridJobV1, cand: CandidateV1) -> list[str]:
    """Why the candidate is not a valid answer to the job; empty when it is. Only an "ok" candidate carries a path,
    and it is walked move by move under the job's rules, independently of the backend that made it."""
    bad = []
    if cand.job_sha != job.sha256() or (cand.net, cand.group) != (job.net, job.group):
        bad.append("candidate is for another job")
    if cand.status not in STATUSES:
        return bad + [f"unknown status {cand.status!r}"]
    if cand.status != "ok":
        return bad + (["a path or cost without status ok"] if cand.path is not None or cand.cost is not None else [])
    path = [tuple(map(int, c)) for c in cand.path or ()]
    if len(path) < 2:
        return bad + ["status ok needs a path of at least one move"]
    n, ny, nx = job.obstacle.shape
    sources = set(map(tuple, job.sources.tolist()))
    targets = set(map(tuple, job.targets.tolist()))
    start_dir = {c[:3]: c[3] for c in job.start_dir}
    goal_dir = {c[:3]: c[3] for c in job.goal_dir}
    if path[0] not in sources:
        bad.append(f"path starts at {path[0]}, not in the source set")
    if path[-1] not in targets:
        bad.append(f"path ends at {path[-1]}, not in the target set")
    heading, gap, total = 8, job.via_gap, 0.0
    for k, ((L, i, j), (L2, i2, j2)) in enumerate(zip(path, path[1:]), 1):
        if not (0 <= L2 < n and 0 <= i2 < ny and 0 <= j2 < nx):
            return bad + [f"move {k}: {(L2, i2, j2)} is off the grid"]
        if L2 != L:
            if (i2, j2) != (i, j):
                return bad + [f"move {k}: a layer change that also moves"]
            if not job.via_site[i, j]:
                return bad + [f"move {k}: via at ({i}, {j}) is not a via site"]
            if not joins(job, L, L2):
                return bad + [f"move {k}: no via span joins layers {L} and {L2}"]
            if job.obstacle[L2, i, j]:
                return bad + [f"move {k}: via lands on an obstacle on layer {L2}"]
            if gap < job.via_gap:
                return bad + [f"move {k}: via {gap} cells after the last one, {job.via_gap} needed"]
            total += job.via + (float(job.vpenalty[i, j]) if job.vpenalty is not None else 0.0)
            heading, gap = 8, 0
            continue
        if (j2 - j, i2 - i) not in DIRS:
            return bad + [f"move {k}: {(L, i, j)} -> {(L2, i2, j2)} is not a neighbour step"]
        d = DIRS.index((j2 - j, i2 - i))
        if not math.isfinite(job.move[L, d]):
            return bad + [f"move {k}: direction {d} is not allowed on layer {L}"]
        if job.obstacle[L, i2, j2] and (L, i2, j2) not in targets:
            return bad + [f"move {k}: enters an obstacle at {(L, i2, j2)}"]
        t = 0 if heading == 8 else min((d - heading) % 8, (heading - d) % 8)
        if t > 2:
            return bad + [f"move {k}: bends more than 90 degrees"]
        step = job.move[L, d] + job.turn * t + (float(job.penalty[L, i2, j2]) if job.penalty is not None else 0.0)
        if heading == 8 and (L, i, j) in start_dir:
            te = min((d - start_dir[L, i, j] - 4) % 8, (start_dir[L, i, j] + 4 - d) % 8)
            if te > 2:
                return bad + [f"move {k}: leaves the pad at more than 90 degrees"]
            step += job.entry_turn * (te == 2)
        if (L, i2, j2) in goal_dir and (L, i2, j2) in targets:
            te = min((d - goal_dir[L, i2, j2]) % 8, (goal_dir[L, i2, j2] - d) % 8)
            if te > 2:
                return bad + [f"move {k}: enters the pad at more than 90 degrees"]
            step += job.entry_turn * (te == 2)
        total += float(step)
        heading, gap = d, min(gap + 1, job.via_gap)
    if cand.cost is None or abs(total - cand.cost) > 1e-9 * max(1.0, total):
        bad.append(f"claimed cost {cand.cost} but the path costs {total}")
    return bad
