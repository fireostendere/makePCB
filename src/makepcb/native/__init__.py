"""The router's search core in C (search.c), built on first use with the machine's own compiler and kept in the user's cache.

It finds what the Python in router.py finds, cell for cell (tests/test_native.py), many times faster; without a compiler, or with
MAKEPCB_NATIVE=0, the Python runs and nothing else changes. library() is the loaded library or None.
"""

from __future__ import annotations

import ctypes
import functools
import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
import weakref
from pathlib import Path
from typing import Any

import numpy as np

SOURCES = tuple(Path(__file__).with_name(name) for name in ("search.c", "plan.c", "space.c"))
# the paths equal Python's only without contracted multiply-adds and without reordered sums
FLAGS = ("-O3", "-std=gnu11", "-ffp-contract=off", "-fno-fast-math", "-shared", "-fPIC")


SIZE_MM = 0.0125         # the planner knows copper by its size in steps of this


def _cache() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "makepcb"


@functools.cache
def library() -> ctypes.CDLL | None:
    if os.environ.get("MAKEPCB_NATIVE") == "0" or os.name != "posix":
        return None
    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    key = hashlib.sha256(b"".join(s.read_bytes() for s in SOURCES) + repr((FLAGS, platform.machine(), platform.libc_ver())).encode()).hexdigest()[:16]
    built = _cache() / f"search-{key}.so"
    try:
        if not built.exists():
            if compiler is None:
                return None
            built.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=built.parent) as folder:      # made aside, then moved in whole
                out = Path(folder) / "search.so"
                subprocess.run([compiler, *FLAGS, "-o", str(out), *map(str, SOURCES), "-lm"], check=True, capture_output=True, timeout=120)
                os.replace(out, built)
        lib = ctypes.CDLL(str(built))
    except (OSError, subprocess.SubprocessError):
        return None
    lib.makepcb_plan.restype = lib.makepcb_lay.restype = ctypes.c_int64
    lib.makepcb_free.argtypes = [ctypes.c_void_p]
    real, whole, some, at = ctypes.c_double, ctypes.c_int64, ctypes.c_int32, ctypes.c_void_p
    lib.makepcb_space_new.restype = at
    lib.makepcb_space_new.argtypes = [whole, real, real, real, real, at, at, whole]
    lib.makepcb_space_free.restype, lib.makepcb_space_free.argtypes = None, [at]
    lib.makepcb_space_add.restype, lib.makepcb_space_add.argtypes = whole, [at, whole, at, whole, real, some, some, some]
    lib.makepcb_space_drop.restype, lib.makepcb_space_drop.argtypes = None, [at, whole]
    lib.makepcb_space_segment.argtypes = [at, whole, at, whole, real, some, some]
    lib.makepcb_space_line.argtypes = [at, whole, real, real, real, real, real, some]
    lib.makepcb_space_via.argtypes = [at, real, real, real, real, some]
    lib.makepcb_free.restype = None
    return lib


def _ints(rows: Any) -> np.ndarray:
    return np.ascontiguousarray(np.array(rows, np.int64).reshape(-1))


def _at(a: np.ndarray | None) -> Any:
    return None if a is None else a.ctypes.data_as(ctypes.c_void_p)


def _bits(*arrays: np.ndarray) -> bool:
    return all(a.dtype == np.bool_ and a.flags.c_contiguous for a in arrays)


def astar(free: np.ndarray, vfree: np.ndarray, goal: np.ndarray, penalty: np.ndarray | None, vpenalty: np.ndarray | None,
          window: tuple[int, int, int, int], move: np.ndarray, turn_step: float, entry_step: float, via_step: float, lean: float,
          r2: float, starts: list, sample: np.ndarray, start_dir: dict, goal_dir: dict, allowed: list[int], via_gap: int, budget: int,
          deadline: float | None) -> tuple[str, list[tuple[int, int, int]] | None, int] | None:
    """(what came of it: "found", "no-path", "budget" or "deadline"; the cells; the expansions), or None: not to be had here."""
    lib = library()
    layers, ny, nx = free.shape
    if (lib is None or not _bits(free, vfree, goal) or goal.shape != free.shape or vfree.shape != (ny, nx)
            or (penalty is not None and not (penalty.dtype == np.float32 and penalty.flags.c_contiguous and penalty.shape == free.shape))
            or (vpenalty is not None and vpenalty.shape != (ny, nx))
            or any(not (window[0] <= i <= window[1] and window[2] <= j <= window[3]) for _, i, j in starts)):
        return None
    vpen = None if vpenalty is None else np.ascontiguousarray(vpenalty, np.float64)
    ways = [_ints(sorted(((L * ny + i) * nx + j, d) for (L, i, j), d in way.items())) for way in (start_dir, goal_dir)]
    win, begin, on = _ints(window), _ints(starts), _ints(allowed)
    table, near = np.ascontiguousarray(move, np.float64), np.ascontiguousarray(sample, np.float64)
    path, length, expanded = ctypes.c_void_p(), ctypes.c_int64(), ctypes.c_int64()
    real, whole = ctypes.c_double, ctypes.c_int64
    code = lib.makepcb_astar(
        _at(free), _at(vfree), _at(goal), _at(penalty), _at(vpen), whole(ny), whole(nx), whole(layers), _at(win), _at(table),
        real(turn_step), real(entry_step), real(via_step), real(lean), real(r2), _at(begin), whole(len(starts)), _at(near),
        whole(len(near)), _at(ways[0]), whole(len(start_dir)), _at(ways[1]), whole(len(goal_dir)), _at(on), whole(len(allowed)),
        whole(via_gap), whole(budget), real(-1.0 if deadline is None else deadline), ctypes.byref(path), ctypes.byref(length), ctypes.byref(expanded))
    if code == 4:
        raise MemoryError("native search")
    cells = None
    if code == 0:
        try:
            flat = np.ctypeslib.as_array(ctypes.cast(path, ctypes.POINTER(ctypes.c_int32)), (length.value, 3)).tolist()
        finally:
            lib.makepcb_free(path)
        cells = [(a, b, c) for a, b, c in flat]
    return ("found", "no-path", "budget", "deadline")[code], cells, expanded.value


def lay(d1: np.ndarray, d2: np.ndarray, n1: np.ndarray, window: tuple[int, int, int, int], x0: float, y0: float, res: float, points: tuple,
        radius: float, filled: bool, k: int, reach: float) -> tuple[np.ndarray, ...] | None:
    """Map._add on one layer's arrays, out to `reach`: (the cells changed, and what d1, d2 and n1 held there), or None: not to be had here."""
    lib = library()
    if lib is None or not (d1.flags.c_contiguous and d2.flags.c_contiguous and n1.flags.c_contiguous):
        return None
    edges = np.array([(*a, *b) for a, b in zip(points, points[1:] if len(points) < 3 else points[1:] + points[:1])] or [(*points[0], *points[0])], np.float64)
    poly = np.array(points, np.float64) if filled and len(points) > 2 else np.empty((0, 2))
    size = max(0, window[1] - window[0] + 1) * max(0, window[3] - window[2] + 1)
    note = np.empty(size, np.int32), np.empty(size, np.float32), np.empty(size, np.float32), np.empty(size, np.int32)
    win = _ints(window)
    whole, real = ctypes.c_int64, ctypes.c_double
    n = lib.makepcb_lay(_at(d1), _at(d2), _at(n1), whole(d1.shape[1]), _at(win), real(x0), real(y0), real(res), _at(edges), whole(len(edges)),
                        real(radius), _at(poly), whole(len(poly)), ctypes.c_int32(k), real(reach), *(_at(a) for a in note))
    return tuple(a[:n].copy() for a in note)


def reachable(free: np.ndarray, starts: list, goal: np.ndarray, vfree: np.ndarray | None, allowed: list[int]) -> bool | None:
    """What router._reachable says, or None: not to be had here."""
    lib = library()
    if lib is None:
        return None
    layers, ny, nx = free.shape
    free, goal = np.ascontiguousarray(free, bool), np.ascontiguousarray(goal, bool)
    via = None if vfree is None else np.ascontiguousarray(vfree, bool)
    begin, on = _ints(starts), _ints(allowed)
    whole = ctypes.c_int64
    found = lib.makepcb_reachable(_at(free), _at(goal), _at(via), whole(ny), whole(nx), whole(layers), _at(begin), whole(len(starts)),
                                  _at(on), whole(len(allowed)))
    if found < 0:
        raise MemoryError("native search")
    return bool(found)


def plan(d1: np.ndarray, d2: np.ndarray, n1: np.ndarray, shut: np.ndarray, meek: np.ndarray, only: np.ndarray, tight: np.ndarray, vshut: np.ndarray, move: np.ndarray, turn: float,
         via: float, space: float, thin: float, res: float, ids: list[int], vias: list[float],
         first: list[int], piece: list[int], cells: np.ndarray, take: list[float], half: list[float], necks: list[float], reach: list[float], mate: list[int], sink: list[bool], sizes: list[int], pitch: float, lanes: list[np.ndarray] | None, lane_mm: float, rounds: int, seconds: float, around: float = 8.0, pres: float = 0.3,
         grow: float = 1.5, most: float = 60.0, remember: float = 1.0, again: int = 10) -> tuple[list[np.ndarray], list[np.ndarray], list[int], list[int], int] | None:
    """plan.c on these grids (see there; half widths of traces and vias are taken up to the next SIZE_MM, necks down, `thin` that of the
    traces the rooms are given for): the ways by piece, the rooms and the states by net, the nets laid in each round, the
    expansions; None without the library."""
    lib = library()
    if lib is None:
        return None
    layers, ny, nx = d1.shape
    whole, real = ctypes.c_int64, ctypes.c_double
    grids = [np.ascontiguousarray(a, t) for a, t in ((d1, np.float32), (d2, np.float32), (n1, np.int32), (shut, np.uint8), (meek, np.uint8), (only, np.int32), (tight, np.int32),
                                                     (vshut, np.uint8), (move, np.float64))]
    up, down = (lambda a, r=r, e=e: np.maximum(1, r(np.asarray(a, np.float64) / SIZE_MM + e)).astype(np.int32) for r, e in ((np.ceil, -1e-6), (np.floor, 1e-6)))
    wide, narrow, drill, plain = up(half), down(necks), up(vias), up([thin])
    kinds = np.unique(np.concatenate([wide, narrow, drill, plain]))
    half_, narrow, drill, plain = (np.searchsorted(kinds, a).astype(np.int32) for a in (wide, narrow, drill, plain))
    real_sizes = kinds * SIZE_MM
    net, other = np.array(ids, np.int32), np.array(mate, np.int32)
    drop, size = np.array(sink, np.int32), np.array(sizes, np.int32)
    lane = None if lanes is None else np.ascontiguousarray(np.concatenate(lanes), np.int32)
    lane_end = None if lanes is None else _ints(np.cumsum([len(a) for a in lanes]))
    near, takes = np.array(reach, np.float64), np.array(take, np.float64)
    starts, ends, cells = _ints(first), _ints(piece), np.ascontiguousarray(cells, np.int32)
    state, trail = np.zeros(len(ids), np.int32), np.zeros(rounds, np.int32)
    way_end, room_end = np.zeros(len(half), np.int64), np.zeros(len(ids), np.int64)
    ways, rooms, expanded = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_int64()
    made = lib.makepcb_plan(whole(ny), whole(nx), whole(layers), *(_at(a) for a in grids), real(turn), real(via), real(space), _at(real_sizes), whole(len(kinds)), real(res),
                            whole(len(ids)), _at(net), _at(drill), _at(starts), _at(ends), _at(cells), _at(takes), _at(half_), _at(narrow), _at(near), _at(other), _at(drop), _at(size), real(pitch), _at(lane_end), _at(lane), real(lane_mm),
                            whole(rounds), real(seconds), real(around), real(pres), real(grow), real(most), real(remember), whole(again), whole(int(plain[0])), ctypes.byref(ways), _at(way_end),
                            ctypes.byref(rooms), _at(room_end), _at(state), _at(trail), ctypes.byref(expanded))
    if made < 0:
        raise MemoryError("native plan")
    out = []
    for found, end in ((ways, way_end), (rooms, room_end)):
        try:
            all_ = np.ctypeslib.as_array(ctypes.cast(found, ctypes.POINTER(ctypes.c_int32)), (int(end[-1]) + 1,))[:-1].copy()
        finally:
            lib.makepcb_free(found)
        out.append(np.split(all_, end[:-1]))
    return out[0], out[1], state.tolist(), trail[:made].tolist(), expanded.value


class Space:
    """cleanup.FabSpace's index in C (space.c). `limits`: space, pad to trace, via, pth and npth hole to trace, edge, hole to hole, via to
    pad, the margin over each and the joint tolerance of a via; `boxes`: what the grid is laid over. Layers by their place in the stack."""

    KINDS = {"trace": 0, "via": 1, "smd": 2, "pth": 3, "npth": 4}

    def __init__(self, lib: ctypes.CDLL, layers: int, box: tuple[float, float, float, float], limits: tuple[float, ...], edges: list) -> None:
        lines = np.array([(*a, *b) for a, b in edges], np.float64).reshape(-1)
        self.lib, self.layers = lib, layers
        self.at = lib.makepcb_space_new(layers, *box, _at(np.array(limits, np.float64)), _at(lines), len(edges))
        if not self.at:
            raise MemoryError("native clearance index")
        self.nets: dict[str | None, int] = {None: -1}
        weakref.finalize(self, lib.makepcb_space_free, self.at)

    def net(self, name: str | None) -> int:
        return self.nets.setdefault(name, len(self.nets) - 1)

    def add(self, layer: int, points: tuple, radius: float, filled: bool, net: str | None, kind: str) -> int:
        k = self.lib.makepcb_space_add(self.at, layer, _at(np.array(points, np.float64).reshape(-1)), len(points), radius, filled, self.net(net), self.KINDS[kind])
        if k < 0:
            raise MemoryError("native clearance index")
        return k

    def drop(self, k: int) -> None:
        self.lib.makepcb_space_drop(self.at, k)

    def segment_ok(self, points: tuple, radius: float, filled: bool, layer: int, net: str) -> bool:
        if len(points) == 2 and not filled:
            return bool(self.lib.makepcb_space_line(self.at, layer, *points[0], *points[1], radius, self.net(net)))
        return bool(self.lib.makepcb_space_segment(self.at, layer, _at(np.array(points, np.float64).reshape(-1)), len(points), radius, filled, self.net(net)))

    def via_ok(self, at: tuple[float, float], pad: float, drill: float, net: str) -> bool:
        return bool(self.lib.makepcb_space_via(self.at, *at, pad, drill, self.net(net)))


def space(*args: Any) -> Space | None:
    lib = library()
    return None if lib is None else Space(lib, *args)
