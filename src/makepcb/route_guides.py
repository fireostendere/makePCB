"""Optional hard guides for individual connections, separate from routing cost and clearances."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from easyeda_conv.board_reader import Board
from easyeda_conv.geom import Box, Point

Corridor = tuple[int, Box]


def _box(value: Any) -> Box:
    if not (isinstance(value, list) and len(value) == 4
            and all(type(n) in (int, float) and math.isfinite(n) for n in value)
            and value[0] < value[2] and value[1] < value[3]):
        raise ValueError("route_guides: expected non-empty [x0, y0, x1, y1] in mm")
    return tuple(value)


def _interval(a: Point, b: Point, box: Box) -> tuple[float, float] | None:
    """Closed interval of segment parameters inside a rectangle; no grid sampling."""
    lo, hi = 0.0, 1.0
    for k, (start, end) in enumerate(zip(a, b)):
        if start == end:
            if not box[k] <= start <= box[k + 2]:
                return None
        else:
            t0, t1 = sorted(((edge - start) / (end - start) for edge in (box[k], box[k + 2])))
            lo, hi = max(lo, t0), min(hi, t1)
            if lo > hi:
                return None
    return lo, hi


def _ordered(points: list[Point], layers: list[int], corridors: tuple[Corridor, ...]) -> bool:
    """Partition the polyline into consecutive sections, each covered by its corridor."""
    if not layers or len(points) != len(layers) + 1:
        return False
    # On each segment the possible end positions in box k form an interval.
    # Carry all boxes reachable at t=1 across bends and layer changes.
    active = {0}
    for j, (a, b, layer) in enumerate(zip(points, points[1:], layers)):
        at_end = set()
        previous = None
        for k, (on, box) in enumerate(corridors):
            span = _interval(a, b, box) if layer == on else None
            if span is None:
                previous = None
                continue
            lo, hi = span
            if lo == 0 and (k in active or (j and k - 1 in active)):
                first = 0.0  # continuation, or transition at this vertex
            elif previous is not None and max(previous[0], lo) <= min(previous[1], hi):
                first = max(previous[0], lo)
            else:
                previous = None
                continue
            previous = first, hi
            if hi == 1:
                at_end.add(k)
        active = at_end
        if not active:
            return False
    return len(corridors) - 1 in active


@dataclass(frozen=True)
class Guide:
    corridors: tuple[Corridor, ...]
    via_windows: tuple[Box, ...] | None

    def allows(self, points: list[Point], layers: list[int], vias: list[Point]) -> bool:
        if self.via_windows is not None and any(
            not any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in self.via_windows) for x, y in vias
        ):
            return False
        # The routing tree can grow from either terminal, so accept either traversal.
        return (not self.corridors or _ordered(points, layers, self.corridors)
                or _ordered(points, layers, self.corridors[::-1]))

    def mask(self, xs: np.ndarray, ys: np.ndarray, layers: list[int],
             traces: np.ndarray, vias: np.ndarray) -> np.ndarray | None:
        """Intersect hard masks in place. Return a trace mask also for the A* start/goal exceptions."""
        def inside(box: Box) -> np.ndarray:
            x0, y0, x1, y1 = box
            return ((x0 <= xs) & (xs <= x1))[None, :] & ((y0 <= ys) & (ys <= y1))[:, None]

        if self.via_windows is not None:
            permitted = np.zeros_like(vias)
            for box in self.via_windows:
                permitted |= inside(box)
            vias &= permitted
        if not self.corridors:
            return None
        region = np.zeros_like(traces)
        for layer, box in self.corridors:
            region[layers.index(layer)] |= inside(box)
        traces &= region
        return region


def read_guides(board: Board, raw: Any) -> dict[str, Guide]:
    if not isinstance(raw, dict):
        raise ValueError("route_guides must be an object by exact net name")
    names = {p.net for p in board.pads} | {s.net for s in board.segments} | {p.net for p in board.pours}
    guides = {}
    for net, item in raw.items():
        if net not in names:
            raise ValueError(f"route_guides: unknown net {net}")
        if not isinstance(item, dict) or not item or item.keys() - {"corridors", "via_windows"}:
            raise ValueError(f"route_guides: expected corridors and/or via_windows for {net}")
        corridors = []
        if "corridors" in item:
            if not isinstance(item["corridors"], list) or not item["corridors"]:
                raise ValueError(f"route_guides: expected a non-empty list of corridors for {net}")
            for entry in item["corridors"]:
                if not isinstance(entry, dict) or set(entry) != {"layer", "box"}:
                    raise ValueError(f"route_guides: expected layer and box for {net}")
                ids = [k for k in board.layers if board.layer_name(k) == entry["layer"]]
                if len(ids) != 1 or ids[0] in board.plane_layers:
                    raise ValueError(f"route_guides: {net} needs an unambiguous signal layer name")
                corridors.append((ids[0], _box(entry["box"])))
        windows = None
        if "via_windows" in item:
            if not isinstance(item["via_windows"], list):
                raise ValueError(f"route_guides: expected a list of via_windows for {net}")
            windows = tuple(map(_box, item["via_windows"]))
        guides[net] = Guide(tuple(corridors), windows)
    return guides
