"""Optional GPU stack: the report without torch, a torch whose "GPU" silently computes on the CPU is not taken for one,
NVIDIA is NOT_RUN with its reason where there is none, the refusal before allocation; on a real device: the report's
evidence, small and large kernels against numpy, bit-identical repeats, the estimate covers the measured peak, and a
real out-of-memory error from the device allocator is caught with the device left usable. Device tests skip where
torch sees no GPU."""

import sys
from types import SimpleNamespace

import numpy as np
import pytest

from makepcb import gpu_stack, sweep_backend
from makepcb.grid_job import GridJobV1, check
from makepcb.sweep_backend import H, V, solve

KEYS = {"torch", "hip", "cuda", "device_name", "arch", "vram_bytes", "computed_on_device", "matches_cpu", "vendor",
        "hip_driver", "cuda_driver", "rocm", "kernel", "dxg", "triton", "nvidia_probe", "reason", "arms"}


def job(n, layers, seed=1):
    rng = np.random.default_rng(seed)
    obstacle = rng.random((layers, n, n)) < 0.2
    obstacle[0, 0, 0] = obstacle[-1, -1, -1] = False
    move = np.full((layers, 8), np.inf)
    move[:, H], move[:, V] = 1.0, 1.3
    return GridJobV1(source_sha="s", rule_sha="r", policy_version="p", net="N", group="g", origin_mm=(0.0, 0.0),
                     cell_mm=0.05, layers=tuple(range(layers)), obstacle=obstacle,
                     owner=np.full(obstacle.shape, -1, np.int32), via_site=rng.random((n, n)) < 0.5,
                     sources=np.array([(0, 0, 0)]), targets=np.array([(layers - 1, n - 1, n - 1)]), move=move,
                     spans=((0, layers - 1),) if layers > 1 else (), turn=0.0, via=5.0, via_gap=0)


def gpu():
    torch = pytest.importorskip("torch", reason="torch is not importable in this interpreter (optional backend)")
    if not torch.cuda.is_available():
        pytest.skip("torch sees no GPU")
    return torch


def test_report_without_torch(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)            # import torch now raises ImportError
    r = gpu_stack.report()
    assert set(r) == KEYS and r["vendor"] == "none" and r["torch"] is None and "torch" in r["reason"]
    assert {a["status"] for a in r["arms"].values()} == {"NOT_RUN"}


def test_a_gpu_that_computes_on_the_cpu_is_not_a_gpu(monkeypatch):
    class CpuTensor:                                           # .to(device) silently stays on the CPU
        def __init__(self, a):
            self.a, self.device = np.asarray(a), SimpleNamespace(type="cpu")

        def to(self, device):
            return self

        def __pow__(self, k):
            return CpuTensor(self.a ** k)

        def cumsum(self, axis):
            return CpuTensor(np.cumsum(self.a, axis))

        def sum(self):
            return CpuTensor(self.a.sum())

        def item(self):
            return float(self.a)

    props = SimpleNamespace(name="NVIDIA GeForce RTX 4090", total_memory=24 * 2**30)
    fake = SimpleNamespace(__version__="0.0-fake", version=SimpleNamespace(hip=None, cuda="12.4"), from_numpy=CpuTensor,
                           cuda=SimpleNamespace(is_available=lambda: True, get_device_properties=lambda d: props))
    monkeypatch.setitem(sys.modules, "torch", fake)
    r = gpu_stack.report()
    assert r["matches_cpu"] and not r["computed_on_device"] and r["vendor"] == "unknown"
    assert r["arms"]["cuda-nvidia"]["status"] == "NOT_RUN" and "computed on device False" in r["reason"]


def test_nvidia_arm_is_not_run_with_its_reason_here():
    r = gpu_stack.report()
    assert set(r) == KEYS
    if r["vendor"] != "nvidia":
        arm = r["arms"]["cuda-nvidia"]
        assert arm["status"] == "NOT_RUN" and "no NVIDIA GPU" in arm["reason"] and r["nvidia_probe"] in arm["reason"]


def test_a_job_over_the_budget_is_refused_before_allocation(monkeypatch):
    def no(*a, **k):
        raise AssertionError("solve must not be reached")

    monkeypatch.setattr(sweep_backend, "solve", no)
    j = job(512, 2)
    got = gpu_stack.solve_guarded(j, "cuda", budget_bytes=2**20)
    assert got.status == "error" and got.path is None and "refused before allocation" in got.diagnostics[0]
    assert check(j, got) == []


def test_device_report_evidence():
    torch = gpu()
    r = gpu_stack.report()
    assert r["computed_on_device"] and r["matches_cpu"] and r["vendor"] in ("amd", "nvidia")
    arm = "rocm" if r["vendor"] == "amd" else "cuda-nvidia"
    assert r["arms"][arm] == {"status": "RUN"}
    assert (r["vendor"] == "amd") == bool(torch.version.hip) and r["device_name"] == torch.cuda.get_device_name(0)


def test_device_small_and_large_kernels_agree_with_numpy_and_repeat_bit_identically():
    gpu()
    for n, layers, seed in ((16, 1, 2), (512, 2, 1)):
        j = job(n, layers, seed)
        on, ref = solve(j, "cuda"), solve(j)
        assert on.status == ref.status == "ok" and check(j, on) == [] and on.backend.startswith("torch-")
        assert abs(on.cost - ref.cost) <= gpu_stack.TOL * ref.cost
        assert on.peak_bytes <= gpu_stack.estimate_bytes(j)
    for n, layers in ((16, 1), (256, 2)):
        d = gpu_stack.determinism(job(n, layers, seed=2))
        assert d["bit_identical"] and d["same_reach"] and d["agrees"], d


def test_device_out_of_memory_is_caught_and_the_device_stays_usable():
    torch = gpu()
    torch.cuda.empty_cache()
    total = torch.cuda.get_device_properties(0).total_memory
    j = job(1024, 2)                                           # 80 bytes a cell measured: about 170 MB at peak
    try:
        torch.cuda.set_per_process_memory_fraction(64 * 2**20 / total)   # the allocator refuses past 64 MB
        got = gpu_stack.solve_guarded(j, "cuda", budget_bytes=2**30)
    finally:
        torch.cuda.set_per_process_memory_fraction(1.0)
    assert got.status == "error" and got.path is None and got.backend.startswith("torch-")
    assert any("out of memory" in d for d in got.diagnostics)
    assert torch.cuda.memory_allocated() == 0 and torch.cuda.memory_reserved() < 64 * 2**20
    small = job(32, 2)
    after = solve(small, "cuda")
    assert after.status == "ok" and check(small, after) == []
