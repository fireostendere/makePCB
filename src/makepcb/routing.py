"""Routing measurements shared by file importers and live CAD adapters."""

from __future__ import annotations

import fnmatch
import math
from pathlib import Path

from .board_gates import DEFAULT_SUPPLY_WIDTH_MM, _rules, ipc2221_width_mm, track_angles, track_pairs
from easyeda_conv.board_reader import Segment
from easyeda_conv.geom import Point
from .model import Finding, GateResult
from easyeda_conv.text import SUPPLY_NAME


def number(value: object) -> float:
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("expected a finite numeric routing measurement")
    return float(value)


def point(value: dict) -> Point:
    return number(value["x_mm"]), number(value["y_mm"])


def arc_length(a: Point, m: Point, b: Point) -> float:
    # Inscribed angle AMB subtends the arc AB that excludes M.
    u, v = (a[0]-m[0], a[1]-m[1]), (b[0]-m[0], b[1]-m[1])
    cross = abs(u[0]*v[1] - u[1]*v[0])
    if not cross:
        raise ValueError("coincident or collinear arc coordinates")
    angle = math.atan2(cross, u[0]*v[0] + u[1]*v[1])
    radius = math.dist(a, b) / (2 * math.sin(angle))
    return 2 * (math.pi - angle) * radius


def check(payload: dict, nets: set[str], rules: Path | None = None) -> list[GateResult]:
    """Accept HackInvent list_tracks records in mm, also emitted by our pcbnew reader."""
    segments = []
    layers: dict[str, int] = {}
    try:
        if not isinstance(payload["tracks"], list):
            raise ValueError("expected tracks array")
        for i, item in enumerate(payload["tracks"]):
            a, b = point(item["start"]), point(item["end"])
            name, net, kind = item["layer"], item["net_name"], item["type"]
            if not isinstance(net, str) or not isinstance(name, str) or not name:
                raise ValueError("expected a copper layer and net name")
            width = number(item["width_mm"])
            if kind not in ("arc", "track") or width <= 0:
                raise ValueError("invalid track kind or width")
            layer = layers.setdefault(name, len(layers))
            length = arc_length(a, point(item["mid"]), b) if kind == "arc" else None
            segments.append(Segment(net, layer, width, a, b, i, kind == "arc", length))
    except (KeyError, TypeError) as exc:
        raise ValueError(f"invalid track record: {exc}") from exc
    names = list(layers)
    width_gate = GateResult("ROUTE-MIN-WIDTH", "minimum trace width along each supply or ruled net",
                            limits={"default_supply_width_mm": DEFAULT_SUPPLY_WIDTH_MM})
    currents = {}
    copper, rise = 1.0, 10.0
    if rules:
        currents, copper, rise, feeds = _rules(rules)
        if feeds:
            raise ValueError("routing snapshots support scalar net currents; load-path rules need full copper topology")
        for pattern in currents:
            if not any(fnmatch.fnmatchcase(net, pattern) for net in nets | {seg.net for seg in segments}):
                width_gate.add(Finding("rules", (pattern,), "rule matches no net"))
    measured = 0
    for seg in segments:
        match = next((p for p in (seg.net, *currents) if p in currents and fnmatch.fnmatchcase(seg.net, p)), None)
        if match is None and not SUPPLY_NAME.match(seg.net.rsplit("/", 1)[-1]):
            continue
        layer = names[seg.layer]
        limit = (DEFAULT_SUPPLY_WIDTH_MM if match is None else ipc2221_width_mm(
            currents[match], copper, rise, outer=layer in ("F.Cu", "B.Cu")))
        measured += 1
        if seg.width < limit - 1e-9:
            width_gate.add(Finding(layer, (seg.net, seg.label), "trace below minimum width",
                                   at=seg.a, measured=seg.width, limit=limit))
    width_gate.numbers.update(checked_segments=measured)
    return [track_angles(segments, names.__getitem__), width_gate.close(),
            track_pairs(segments, nets, names.__getitem__)]
