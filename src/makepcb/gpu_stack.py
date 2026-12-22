"""The optional GPU stack: what a torch device run would really use, decided from evidence, and the guards round it.

torch is imported only inside these functions. `report()` gathers the evidence: the torch build (torch.version.hip /
torch.version.cuda), the driver's device name and architecture, HIP or CUDA driver versions read from the driver
libraries, the ROCm install, the kernel and WSL's /dev/dxg, Triton; and a tiny computation on the device, compared
with numpy, whose result must live on the device. The vendor comes from all of it together: ROCm builds also answer
to torch.cuda, so that name proves nothing, and a device that did not compute (or computed something else) is not
taken for a GPU. Arms "rocm" and "cuda-nvidia" are each RUN or NOT_RUN with the reason.

`determinism(job, device)` runs the sweep's whole cost field twice on the device (must be bit-identical) and once with
numpy (equal within TOL, unreachable cells the same). `solve_guarded(job, device, budget_bytes)` refuses, before
anything is allocated, a job whose estimated device memory is over the budget; an out-of-memory error from the
device comes back as status "error" with "out of memory" and the allocator cache freed: never a crash, never a
rerun on the CPU.
"""

from __future__ import annotations

import ctypes
import dataclasses
import importlib.metadata
import os
import platform
from pathlib import Path
from typing import Any

import numpy as np

from . import sweep_backend
from .grid_job import CandidateV1, GridJobV1, joins

TOL = 1e-9            # relative, device cost field against numpy's
BYTES_PER_CELL = 96   # 80 measured on ROCm (ten float64 grids alive at the sweep's peak), and a margin


def _version(dist: str) -> str:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def _driver(lib: str, call: str) -> int | str:
    """A driver version from its library, or why there is none."""
    try:
        v = ctypes.c_int()
        err = getattr(ctypes.CDLL(lib), call)(ctypes.byref(v))
        return v.value if err == 0 else f"{call} error {err}"
    except (OSError, AttributeError) as e:
        return f"{lib}: {e}"


def _nvidia_probe() -> str:
    """What the CUDA driver library says (WSL ships its libcuda shim on every machine, NVIDIA or not)."""
    try:
        cuda = ctypes.CDLL("libcuda.so.1")
    except OSError as e:
        return f"no libcuda: {e}"
    n = ctypes.c_int()
    init = cuda.cuInit(0)
    count = cuda.cuDeviceGetCount(ctypes.byref(n))
    return f"libcuda cuInit -> {init}, cuDeviceGetCount -> {count} ({n.value} devices)"


def report(device: str = "cuda") -> dict[str, Any]:
    """The evidence of what `device` is, and the arms it allows."""
    rocm = "/opt/rocm/.info/version"
    out: dict[str, Any] = {
        "torch": None, "hip": None, "cuda": None, "device_name": None, "arch": None, "vram_bytes": None,
        "computed_on_device": False, "matches_cpu": None, "vendor": "none", "hip_driver": None, "cuda_driver": None,
        "rocm": Path(rocm).read_text().strip() if os.path.exists(rocm) else "not installed",
        "kernel": platform.release(), "dxg": os.path.exists("/dev/dxg"), "triton": _version("triton"),
        "nvidia_probe": _nvidia_probe(), "reason": None}
    try:
        import torch
    except ImportError as e:
        out["reason"] = f"torch not importable: {e}"
    else:
        out.update(torch=torch.__version__, hip=torch.version.hip, cuda=torch.version.cuda)
        if torch.version.hip:
            out["hip_driver"] = _driver("libamdhip64.so", "hipDriverGetVersion")
        if torch.version.cuda:
            out["cuda_driver"] = _driver("libcuda.so.1", "cuDriverGetVersion")
        if not torch.cuda.is_available():
            out["reason"] = "torch.cuda.is_available() is False"
        else:
            props = torch.cuda.get_device_properties(device)
            out.update(device_name=props.name, arch=getattr(props, "gcnArchName", None), vram_bytes=props.total_memory)
            x = np.arange(1, 4097, dtype=np.float64)      # integer sums below 2**53: exact in any order
            got = (torch.from_numpy(x).to(device) ** 2).cumsum(0).sum()
            out["computed_on_device"] = got.device.type == "cuda"
            out["matches_cpu"] = float(got.item()) == float(np.cumsum(x ** 2).sum())
            name, ok = props.name, out["computed_on_device"] and out["matches_cpu"]
            if ok and torch.version.hip and str(out["arch"]).startswith("gfx") and ("AMD" in name or "Radeon" in name):
                out["vendor"] = "amd"
            elif ok and torch.version.cuda and not torch.version.hip and "NVIDIA" in name:
                out["vendor"] = "nvidia"
            else:
                out["vendor"] = "unknown"
                out["reason"] = f"evidence disagrees: hip {torch.version.hip}, cuda {torch.version.cuda}, " \
                                f"device {name!r}, computed on device {out['computed_on_device']}, " \
                                f"matches cpu {out['matches_cpu']}"
    seen = f"vendor {out['vendor']}, torch {out['torch']}, hip {out['hip']}, cuda {out['cuda']}, " \
           f"device {out['device_name']}, {out['nvidia_probe']}"
    out["arms"] = {arm: {"status": "RUN"} if out["vendor"] == vendor else
                   {"status": "NOT_RUN", "reason": f"no {what} GPU: {seen}"}
                   for arm, vendor, what in (("rocm", "amd", "ROCm"), ("cuda-nvidia", "nvidia", "NVIDIA"))}
    return out


def _field(job: GridJobV1, device: str | None) -> np.ndarray:
    """The sweep's whole cost field of the job (inf: unreachable), as sweep_backend.solve computes it."""
    wh, wv, wz = sweep_backend._weights(job)
    pairs = [(a, b) for a in range(len(job.layers)) for b in range(len(job.layers)) if a != b and joins(job, a, b)]
    d0 = np.full(job.obstacle.shape, np.inf)
    d0[tuple(job.sources.T)] = 0.0
    args = (pairs, job.budget.max_iterations, float("inf"))
    if device is None:
        d, _n, done = sweep_backend._sweeps(d0, wh, wv, wz, *args, np)
    else:
        import torch
        on = lambda a: torch.from_numpy(a).to(device)  # noqa: E731
        d, _n, done = sweep_backend._sweeps(on(d0), on(wh), on(wv), on(wz), *args, torch)
        d = d.cpu().numpy()
    if not done:
        raise RuntimeError("sweep did not converge within the job's iteration budget")
    return d


def determinism(job: GridJobV1, device: str = "cuda") -> dict[str, Any]:
    a, b, ref = _field(job, device), _field(job, device), _field(job, None)
    reach = np.isfinite(ref)
    rel = float((np.abs(a[reach] - ref[reach]) / np.maximum(1.0, np.abs(ref[reach]))).max()) if reach.any() else 0.0
    same_reach = bool((np.isfinite(a) == reach).all())
    return {"bit_identical": a.tobytes() == b.tobytes(), "same_reach": same_reach, "max_rel_diff_vs_numpy": rel,
            "tolerance": TOL, "agrees": same_reach and rel <= TOL}


def estimate_bytes(job: GridJobV1) -> int:
    return BYTES_PER_CELL * job.obstacle.size


def solve_guarded(job: GridJobV1, device: str = "cuda", budget_bytes: int = 6 * 2**30) -> CandidateV1:
    """sweep_backend.solve on the device within a memory budget."""
    need = estimate_bytes(job)
    if need > budget_bytes:
        return CandidateV1(job_sha=job.sha256(), net=job.net, group=job.group, status="error", backend="torch",
                           device=device, policy_version=job.policy_version,
                           diagnostics=(f"refused before allocation: about {need} bytes, budget {budget_bytes}",))
    cand = sweep_backend.solve(job, device)
    if cand.status == "error" and any("out of memory" in d.lower() or "OutOfMemoryError" in d
                                      for d in cand.diagnostics):
        import torch
        torch.cuda.empty_cache()
        cand = dataclasses.replace(cand, diagnostics=cand.diagnostics + (
            "out of memory: device cache freed, not rerun on the CPU",))
    return cand
