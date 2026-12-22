"""H/V/Z sweep relaxation of a GridJobV1, after the idea of GAMER (Lin et al., IEEE TCAD 2022,
doi:10.1109/TCAD.2022.3184281); written here from the idea, no code of theirs.

The cost to reach every cell from the source set is found by sweeps until nothing changes: a horizontal sweep
relaxes every row of every layer in both directions at once, a vertical sweep every column, a Z sweep every via
stack. A row is relaxed in log2(width) steps of a min-plus prefix scan (Hillis-Steele doubling), so each sweep is a
few whole-array operations, the same on numpy and on torch tensors on a GPU. The path is traced back from the
cheapest target cell to a source by the cheapest predecessor of each cell.

Cost model, exactly: a horizontal or vertical move costs the job's move[layer, direction] (one cost per layer and
axis, the same both ways along it) plus the entered cell's penalty; a via costs `via` plus the cell's vpenalty at a
via site, landing on a free cell, between two layers a span joins. Of router.astar's cost terms that covers the
straight moves with layer cost and preferred direction, the halo/lane/history penalties, via cost and via
penalties. It does NOT model diagonal moves, turn costs, pad entry rules (start_dir/goal_dir) or the gap of 8
cells between vias: a job that asks for any of them is answered "unsupported", never solved as a different problem.
astar's limit of 90 degrees a bend needs no model here: with positive costs a cheapest path never turns back.
Starts may lie on obstacles; target cells may be entered when they are obstacles, but only by a planar move (as
astar). Costs are float64 on every backend.

    solve(job)                  numpy, float64 on the CPU ("numpy-cpu")
    solve(job, device="cuda")   torch float64 on that device ("torch-rocm" / "torch-cuda" from torch.version)
"""

from __future__ import annotations

import platform
import time
import tracemalloc
from typing import Any

import numpy as np

from .grid_job import Cell, CandidateV1, GridJobV1, joins
from .router import DIRS

H = [d for d, (dj, di) in enumerate(DIRS) if di == 0]    # +x, -x
V = [d for d, (dj, di) in enumerate(DIRS) if dj == 0]    # +y, -y


def unsupported(job: GridJobV1) -> list[str]:
    """The job's cost terms the sweep does not model."""
    why = []
    if np.isfinite(np.delete(job.move, H + V, axis=1)).any():
        why.append("diagonal moves")
    if (job.move[:, H[0]] != job.move[:, H[1]]).any() or (job.move[:, V[0]] != job.move[:, V[1]]).any():
        why.append("a move cost that differs between the two ways along an axis")
    if job.turn:
        why.append("turn cost")
    if job.start_dir or job.goal_dir:
        why.append("pad entry rules")
    if job.via_gap:
        why.append(f"a gap of {job.via_gap} cells between vias")
    if (job.move <= 0).any() or job.via <= 0 or (job.penalty is not None and (job.penalty < 0).any()) or (
            job.vpenalty is not None and (job.vpenalty < 0).any()):
        why.append("a cost that is not positive")
    return why


def _weights(job: GridJobV1) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Cost of entering each cell by a horizontal move, a vertical move, a via landing there (inf: not allowed)."""
    target = np.zeros(job.obstacle.shape, bool)
    target[tuple(job.targets.T)] = True
    pen = job.penalty if job.penalty is not None else 0.0
    open_ = ~job.obstacle | target
    wh = np.where(open_, job.move[:, H[0], None, None] + pen, np.inf)
    wv = np.where(open_, job.move[:, V[0], None, None] + pen, np.inf)
    vpen = job.vpenalty if job.vpenalty is not None else 0.0
    wz = np.where(~job.obstacle & job.via_site, job.via + vpen, np.inf)
    return wh, wv, wz


def _shift(a: Any, s: int, back: bool, xp: Any) -> Any:
    out = xp.full_like(a, np.inf)
    if back:
        out[..., :-s] = a[..., s:]
    else:
        out[..., s:] = a[..., :-s]
    return out


def _scan(d: Any, w: Any, back: bool, xp: Any) -> Any:
    """d relaxed along the last axis in one direction: d[j] = min over k behind j of d[k] + the cost of entering
    every cell from k (exclusive) to j. After the step of stride s, w[j] is the cost of a run of s cells into j."""
    s = 1
    while s < d.shape[-1]:
        d = xp.minimum(d, _shift(d, s, back, xp) + w)
        w = w + _shift(w, s, back, xp)
        s *= 2
    return d


def _sweeps(d: Any, wh: Any, wv: Any, wz: Any, pairs: list[tuple[int, int]], budget: int, deadline: float,
            xp: Any) -> tuple[Any, int, bool]:
    """Sweep H, V, Z until no cost changes; (costs, sweeps made, converged)."""
    wvt = wv.swapaxes(-1, -2)
    for n in range(1, budget + 1):
        old = d + 0      # a copy: the Z sweep writes in place, and a 1-cell axis scan returns its input
        for back in (False, True):
            d = _scan(d, wh, back, xp)
        dt = d.swapaxes(-1, -2)
        for back in (False, True):
            dt = _scan(dt, wvt, back, xp)
        d = dt.swapaxes(-1, -2)
        for a, b in pairs:
            d[b] = xp.minimum(d[b], d[a] + wz[b])
        if not bool((d < old).any()):
            return d, n, True
        if time.perf_counter() > deadline:
            return d, n, False
    return d, budget, False


def _trace(d: np.ndarray, wh: np.ndarray, wv: np.ndarray, wz: np.ndarray, pairs: list[tuple[int, int]],
           end: Cell) -> list[Cell]:
    """From the end cell back to a source (cost 0): each step to the predecessor that reaches it cheapest."""
    n, ny, nx = d.shape
    path = [end]
    while d[path[-1]] > 0:
        L, i, j = path[-1]
        options = [((L, i + di, j + dj), w[L, i, j])
                   for w, steps in ((wh, ((0, 1), (0, -1))), (wv, ((1, 0), (-1, 0))))
                   for di, dj in steps if 0 <= i + di < ny and 0 <= j + dj < nx]
        options += [((a, i, j), wz[L, i, j]) for a, b in pairs if b == L]
        prev = min(options, key=lambda o: d[o[0]] + o[1])[0]
        if not d[prev] < d[path[-1]] or len(path) > d.size:    # costs are positive: d falls along the way back
            raise RuntimeError("backtrace does not descend: the costs are not a fixpoint")
        path.append(prev)
    return path[::-1]


def _torch_device(device: str) -> tuple[Any, Any, str, str]:
    import torch     # optional: only a run on a device needs it
    dev = torch.device(device)
    if dev.type == "cuda":
        name = torch.cuda.get_device_name(dev)
        backend = "torch-rocm" if torch.version.hip else "torch-cuda" if torch.version.cuda else "torch-unknown"
        return torch, dev, backend, name
    return torch, dev, f"torch-{dev.type}", dev.type


def solve(job: GridJobV1, device: str | None = None) -> CandidateV1:
    """The cheapest path of the job under the sweep's cost model, or why there is none."""
    t0 = time.perf_counter()
    meta = dict(job_sha=job.sha256(), net=job.net, group=job.group, policy_version=job.policy_version)
    backend, name, diag = "numpy-cpu", f"cpu {platform.machine()}", []
    if device is not None:
        try:
            torch, dev, backend, name = _torch_device(device)
        except Exception as e:   # no torch, or no such device: said, not hidden behind a CPU run
            return CandidateV1(**meta, status="unsupported", backend="torch", device=device,
                               diagnostics=(f"torch device {device!r} not available: {type(e).__name__}: {e}",),
                               wall_s=time.perf_counter() - t0)
        diag.append(f"torch {torch.__version__} hip {torch.version.hip} cuda {torch.version.cuda}")
    why = unsupported(job)
    if why:
        return CandidateV1(**meta, status="unsupported", backend=backend, device=name,
                           diagnostics=tuple(diag + [f"sweep does not model: {w}" for w in why]),
                           wall_s=time.perf_counter() - t0)
    tracing = device is None and not tracemalloc.is_tracing()
    if tracing:
        tracemalloc.start()
    try:
        wh, wv, wz = _weights(job)
        pairs = [(a, b) for a in range(len(job.layers)) for b in range(len(job.layers))
                 if a != b and joins(job, a, b)]
        d0 = np.full(job.obstacle.shape, np.inf)
        d0[tuple(job.sources.T)] = 0.0
        deadline = t0 + job.budget.time_s
        if device is None:
            d, n, done = _sweeps(d0, wh, wv, wz, pairs, job.budget.max_iterations, deadline, np)
            peak = tracemalloc.get_traced_memory()[1] if tracing else None
        else:
            if dev.type == "cuda":
                torch.cuda.reset_peak_memory_stats(dev)
            on = lambda a: torch.from_numpy(a).to(dev)  # noqa: E731
            d, n, done = _sweeps(on(d0), on(wh), on(wv), on(wz), pairs, job.budget.max_iterations, deadline, torch)
            d = d.cpu().numpy()
            peak = int(torch.cuda.max_memory_allocated(dev)) if dev.type == "cuda" else None
        used = {"iterations": n}
        if not done:
            return CandidateV1(**meta, status="cap", backend=backend, device=name, wall_s=time.perf_counter() - t0,
                               diagnostics=tuple(diag + [f"not converged after {n} sweeps"]), peak_bytes=peak,
                               budget_used=used)
        at = d[tuple(job.targets.T)]
        if not np.isfinite(at).any():
            return CandidateV1(**meta, status="unreachable", backend=backend, device=name, diagnostics=tuple(diag),
                               wall_s=time.perf_counter() - t0, peak_bytes=peak, budget_used=used)
        end = tuple(int(x) for x in job.targets[int(np.argmin(at))])
        path = _trace(d, wh, wv, wz, pairs, end)
        return CandidateV1(**meta, status="ok", backend=backend, device=name, path=tuple(path), cost=float(d[end]),
                           diagnostics=tuple(diag), wall_s=time.perf_counter() - t0, peak_bytes=peak,
                           budget_used=used)
    except Exception as e:
        return CandidateV1(**meta, status="error", backend=backend, device=name,
                           diagnostics=tuple(diag + [f"{type(e).__name__}: {e}"]), wall_s=time.perf_counter() - t0)
    finally:
        if tracing:
            tracemalloc.stop()
