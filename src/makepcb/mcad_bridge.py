"""Read-only ECAD/MCAD bridge (roadmap M5): part bodies in one stated 3D datum, pin-to-pad fit, assembly clash,
enclosure fit, connector openings and screw access, under a tolerance model.

Geometry is boxes, nothing here is a CAD kernel. A body is either the box the board file states (DipTrace's
generated IPC-7351 body: its Top Outline rectangle by its AutoHeight), which is the body itself, or the bounding box
a small reader takes from a STEP file, which is only an outer bound of the solid: it can prove a body clear, never a
clash, a fit or a pin tip, and those stay INCOMPLETE. A part standing under another's overhang is not modelled: a box
fills the overhang. Missing body data, or an unknown tolerance where the decision depends on it, is INCOMPLETE, never
PASS. Visual review supplements this geometry, it does not replace it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Literal
import xml.etree.ElementTree as ET

from easyeda_conv.board_reader import Board, _f
from easyeda_conv.geom import Point, box_of, box_union, point_in_polygon, segments_cross, transform
from .model import Finding
from easyeda_conv.xml_load import load_export

Box3 = tuple[float, float, float, float, float, float]  # x0, y0, z0, x1, y1, z1
Matrix = tuple[tuple[float, float, float, float], ...]

DATUM = {
    "origin": "the board file's (0, 0)",
    "axes": "X and Y as in the board file; +Z out of the top surface",
    "z": "z = 0 on the top surface, z = -thickness on the bottom surface",
    "units": "mm; angles counter-clockwise (a part's about +Z, a model's about its own X, then Y, then Z)",
    "bottom side": "a bottom-side part is its top-side self turned 180 degrees about its own Y axis "
                   "(X and Z mirrored), as board_reader mirrors its pads",
}
NOTE = "geometry on boxes only; visual review of the 3D view supplements this check, it does not replace it"
INCH_MM = 25.4   # DipTrace's <Model3D> lengths: AutoHeight 0.055118 of CAPC200X125X140 is its 1.4 mm height
PIN_PAD_TOL_MM = 0.25   # the model's plan box centre may be this far off the pads' box centre (IPC-7351 courtyard)
ELONGATED = 1.2   # a box this much longer than wide has a long axis that must agree with the pads'
BIG = 1e6         # the extent of a dimension whose tolerance is unknown, at maximum material
EPS = 1e-9


@dataclass(frozen=True)
class Dim:
    """A nominal size with its +/- tolerance; tol None: unknown, any size."""

    nominal: float
    tol: float | None

    @property
    def lo(self) -> float:
        return -math.inf if self.tol is None else self.nominal - self.tol

    @property
    def hi(self) -> float:
        return math.inf if self.tol is None else self.nominal + self.tol


@dataclass(frozen=True)
class Model:
    """What the board file states about a part's 3D model; the model is placed scale, then rotate, then offset."""

    box: Box3 | None   # in the model's own frame, mm; None: no geometry (source says why)
    exact: bool        # True: the body is this box; False: an outer bound of the solid (a STEP bounding box)
    rotate: tuple[float, float, float] = (0.0, 0.0, 0.0)   # degrees about the model's X, then Y, then Z
    offset: tuple[float, float, float] = (0.0, 0.0, 0.0)   # mm, in the part's frame
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    pin1: tuple[float, float, float] | None = None         # pin 1 in the model's frame, when known
    source: str = ""
    file: str | None = None   # the path a <Model3D Type="File"> names, as written; None: not a file model
    found: bool = False       # that file is a STEP file beside the board


@dataclass(frozen=True)
class Part:
    ref: str
    at: Point
    angle: float   # radians
    bottom: bool
    model: Model | None
    tol_xy: float | None = None   # +/- on the body's length and width, placement included, mm; None: unknown
    tol_z: float | None = None    # +/- on its height


@dataclass(frozen=True)
class Envelope:
    """The enclosure as the caller gives it, in the datum."""

    top: Dim | None = None       # keep-in height above the top surface; None: not checked
    bottom: Dim | None = None    # keep-in depth under the bottom surface
    inner: tuple[float, float, float, float] | None = None   # inner plan box, board axes; None: not checked
    inner_tol: float | None = None   # +/- on each wall of the inner box


@dataclass(frozen=True)
class Opening:
    """A connector's opening in a wall of the envelope's inner box."""

    ref: str
    wall: Literal["-x", "+x", "-y", "+y"]
    span: tuple[float, float]   # along the wall, board axes, mm
    z: tuple[float, float]      # bottom and top of the opening in the datum's Z
    reach: float                # how far past the wall's inner face the body must stand (wall thickness: flush)
    tol: float | None           # +/- on the opening's walls and the wall's place; None: unknown


@dataclass(frozen=True)
class Screw:
    """A screw driven into a mounting hole: its head and the driver above it must find no body."""

    at: Point
    bottom: bool       # driven from the bottom side
    head_d: float
    head_h: float
    driver_d: float
    reach: float       # height above the surface the driver needs clear, mm


@dataclass
class BridgeResult:
    status: Literal["PASS", "FAIL", "INCOMPLETE"]
    checks: dict[str, dict[str, int | str]]   # check -> status, evaluated, required
    findings: list[Finding]                   # certain failures
    within_tolerance: list[Finding]           # neither certainly failing nor certainly clear
    incomplete: list[str]                     # what could not be decided, and why
    missing: list[str]                        # parts with no body data, and why
    bodiless: list[str]                       # parts the caller declared to have no body
    datum: dict[str, str] = field(default_factory=lambda: dict(DATUM))
    note: str = NOTE


# ------------------------------------------------------------------------------ transforms


def _mul(a: Matrix, b: Matrix) -> Matrix:
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)) for i in range(4))


def _matrix(rows: list[list[float]]) -> Matrix:
    return tuple(tuple(r) for r in rows)


def _move(x: float, y: float, z: float) -> Matrix:
    return _matrix([[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z], [0, 0, 0, 1]])


def _diag(x: float, y: float, z: float) -> Matrix:
    return _matrix([[x, 0, 0, 0], [0, y, 0, 0], [0, 0, z, 0], [0, 0, 0, 1]])


def _turn(axis: int, radians: float) -> Matrix:
    c, s = math.cos(radians), math.sin(radians)
    i, j = [(1, 2), (2, 0), (0, 1)][axis]
    rows = [[1.0 if r == k else 0.0 for k in range(4)] for r in range(4)]
    rows[i][i], rows[i][j], rows[j][i], rows[j][j] = c, -s, s, c
    return _matrix(rows)


def apply(m: Matrix, p: tuple[float, float, float]) -> tuple[float, float, float]:
    return tuple(m[i][0] * p[0] + m[i][1] * p[1] + m[i][2] * p[2] + m[i][3] for i in range(3))  # type: ignore


def model_matrix(model: Model) -> Matrix:
    """Model frame -> part frame."""
    rx, ry, rz = (math.radians(a) for a in model.rotate)
    m = _mul(_turn(2, rz), _mul(_turn(1, ry), _turn(0, rx)))
    return _mul(_move(*model.offset), _mul(m, _diag(*model.scale)))


def part_matrix(part: Part, thickness: float) -> Matrix:
    """Part frame (z up from its seating plane) -> the datum."""
    m = _mul(_move(part.at[0], part.at[1], -thickness if part.bottom else 0.0), _turn(2, part.angle))
    return _mul(m, _diag(-1, 1, -1)) if part.bottom else m


def board_matrix(part: Part, thickness: float) -> Matrix:
    """Model frame -> the datum."""
    assert part.model is not None
    return _mul(part_matrix(part, thickness), model_matrix(part.model))


def _local(part: Part, p: Point) -> Point:
    """A board point in the part's plan frame (the inverse of part_matrix in plan)."""
    x, y = transform((p[0] - part.at[0], p[1] - part.at[1]), angle=-part.angle)
    return (-x, y) if part.bottom else (x, y)


# ------------------------------------------------------------------------------ bodies


@dataclass(frozen=True)
class _Body:
    part: Part
    box: Box3   # nominal, in the part's frame (the model box placed by its matrix, boxed again)
    exact: bool

    @property
    def known(self) -> bool:
        return self.part.tol_xy is not None and self.part.tol_z is not None

    def local(self, most: bool) -> tuple[float, float, float, float, float, float]:
        """(centre x, centre y, half length, half width, seat z, top z) in the part's frame, at maximum material
        (most) or minimum material; an unknown tolerance gives BIG or nothing."""
        x0, y0, z0, x1, y1, z1 = self.box
        txy, tz = self.part.tol_xy, self.part.tol_z
        grow_xy = (BIG if txy is None else txy / 2) if most else (-BIG if txy is None else -txy / 2)
        grow_z = (BIG if tz is None else tz) if most else (-BIG if tz is None else -tz)
        hx, hy = (max((x1 - x0) / 2 + grow_xy, EPS), max((y1 - y0) / 2 + grow_xy, EPS))
        return (x0 + x1) / 2, (y0 + y1) / 2, hx, hy, z0, max(z1 + grow_z, z0 + EPS)

    def solid(self, most: bool, thickness: float) -> tuple[list[Point], float, float]:
        """Plan corners in board axes and the Z range in the datum."""
        cx, cy, hx, hy, z0, z1 = self.local(most)
        corners = [transform((cx + sx * hx, cy + sy * hy), at=self.part.at, angle=self.part.angle,
                             flip_x=self.part.bottom) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        zs = (-thickness - z1, -thickness - z0) if self.part.bottom else (z0, z1)
        return corners, zs[0], zs[1]


def _body(part: Part | None) -> _Body | None:
    if part is None or part.model is None or part.model.box is None:
        return None
    x0, y0, z0, x1, y1, z1 = part.model.box
    m = model_matrix(part.model)
    pts = [apply(m, (x, y, z)) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    return _Body(part, (lo[0], lo[1], lo[2], hi[0], hi[1], hi[2]), part.model.exact)


def _overlap(a: list[Point], b: list[Point]) -> bool:
    """Two convex polygons share area (separating axis test)."""
    for poly in (a, b):
        for p, q in zip(poly, poly[1:] + poly[:1]):
            length = math.dist(p, q)
            if length < EPS:
                continue
            n = ((q[1] - p[1]) / length, (p[0] - q[0]) / length)
            pa = [n[0] * x + n[1] * y for x, y in a]
            pb = [n[0] * x + n[1] * y for x, y in b]
            if max(pa) <= min(pb) + EPS or max(pb) <= min(pa) + EPS:
                return False
    return True


def _judge(hit_min: bool, hit_max: bool, exact: bool, known: bool) -> str:
    """clear: no hit at maximum material; fail: a hit at minimum material of a real body; within: in between,
    tolerances known; unknown: a tolerance unknown, or only an outer bound of the solid hits."""
    if not hit_max:
        return "clear"
    if hit_min and exact:
        return "fail"
    return "within" if exact and known else "unknown"


def _inside(corners: list[Point], polygon: tuple[Point, ...]) -> bool:
    edges = list(zip(polygon, polygon[1:] + polygon[:1]))
    return (all(point_in_polygon(c, polygon) for c in corners)
            and not any(segments_cross(a, b, p, q) for a, b in zip(corners, corners[1:] + corners[:1])
                        for p, q in edges))


def _in_box(corners: list[Point], box: tuple[float, float, float, float], grow: float) -> bool:
    return all(box[0] - grow <= x <= box[2] + grow and box[1] - grow <= y <= box[3] + grow for x, y in corners)


# ------------------------------------------------------------------------------ analysis


def analyze(board: Board, parts: dict[str, Part], thickness: float, *, envelope: Envelope | None = None,
            openings: tuple[Opening, ...] = (), screws: tuple[Screw, ...] = (),
            bodiless: frozenset[str] = frozenset()) -> BridgeResult:
    """Every part of the board is judged; `parts` gives their places and models (read_parts reads them from a
    DipTrace export); `bodiless`: parts the caller states have no body (a mounting hole, a fiducial)."""
    if thickness <= 0:
        raise ValueError("board thickness must be positive")
    refs = sorted({ref for ref, _ in board.parts} - bodiless)
    findings: list[Finding] = []
    within: list[Finding] = []
    incomplete: list[str] = []
    checks: dict[str, dict[str, int | str]] = {}
    failed: set[str] = set()
    bodies = {ref: b for ref in refs if (b := _body(parts.get(ref))) is not None}

    def why(part: Part | None) -> str:
        if part is None:
            return "not among the parts given"
        return "no 3D model in the board file" if part.model is None else part.model.source or "no model geometry"

    missing = [f"{ref}: {why(parts.get(ref))}" for ref in refs if ref not in bodies]
    checks["bodies"] = {"evaluated": len(bodies), "required": len(refs)}

    def record(check: str, verdict: str, where: str, objects: tuple[str, ...], message: str,
               at: Point | None = None) -> bool:
        """Note the verdict; True when it decides the check (clear or fail)."""
        if verdict == "fail":
            findings.append(Finding(where, objects, message, at))
            failed.add(check)
        elif verdict == "within":
            within.append(Finding(where, objects, message + ": within tolerance, neither certain", at))
        elif verdict == "unknown":
            incomplete.append(f"{check}: {', '.join(objects)}: {message}: an unknown tolerance or a STEP outer "
                              "bound leaves it undecided")
        return verdict in ("clear", "fail")

    # pin-to-pad identity and orientation
    pads_of = {ref: [p for p in board.pads if p.owner == ref and p.part] for ref in refs}
    needed = [ref for ref in refs if pads_of[ref]]
    decided = 0
    for ref in needed:
        body = bodies.get(ref)
        if body is None:
            continue
        part, pads = body.part, pads_of[ref]
        px0, py0, px1, py1 = box_union(box_of([_local(part, q) for q in p.shape.points], p.shape.radius)
                                       for p in pads)
        x0, y0, _, x1, y1, _ = body.box
        off = math.dist(((x0 + x1) / 2, (y0 + y1) / 2), ((px0 + px1) / 2, (py0 + py1) / 2))
        pw, ph, mw, mh = px1 - px0, py1 - py0, x1 - x0, y1 - y0
        turned = (max(pw, ph) >= ELONGATED * min(pw, ph) and max(mw, mh) >= ELONGATED * min(mw, mh)
                  and (pw > ph) != (mw > mh))
        side = "Bottom" if part.bottom else "Top"
        if off > PIN_PAD_TOL_MM or turned:
            why = "its long axis crosses the pads'" if turned else f"its centre is {off:.3f} mm off the pads' centre"
            findings.append(Finding(side, (ref,), f"the model's plan box does not sit over the pads: {why}",
                                    part.at, off, PIN_PAD_TOL_MM))
            failed.add("pin_to_pad")
            decided += 1
            continue
        one = [p for p in pads if p.number in ("1", "A1")]
        if part.model.pin1 is None or not one:  # type: ignore[union-attr]
            incomplete.append(f"pin_to_pad: {ref}: pin 1 of the model or of the pads is not known: "
                              "orientation unchecked")
            continue
        x, y, _ = apply(board_matrix(part, thickness), part.model.pin1)  # type: ignore[union-attr]
        nearest = min(pads, key=lambda p: math.dist(p.at, (x, y)))
        if nearest.number not in ("1", "A1"):
            findings.append(Finding(side, (ref,), f"the model's pin 1 lands on pad {nearest.number}, not pad 1",
                                    (x, y)))
            failed.add("pin_to_pad")
        decided += 1
    checks["pin_to_pad"] = {"evaluated": decided, "required": len(needed)}

    # assembly clash, body against body
    solids = {ref: (b.solid(False, thickness), b.solid(True, thickness)) for ref, b in bodies.items()}

    def hits(a: tuple[list[Point], float, float], b: tuple[list[Point], float, float]) -> bool:
        return min(a[2], b[2]) - max(a[1], b[1]) > EPS and _overlap(a[0], b[0])

    decided = 0
    for ra, rb in combinations(sorted(bodies), 2):
        a, b = bodies[ra], bodies[rb]
        verdict = _judge(hits(solids[ra][0], solids[rb][0]), hits(solids[ra][1], solids[rb][1]),
                         a.exact and b.exact, a.known and b.known)
        decided += record("clash", verdict, "3D", (ra, rb), "the bodies intersect",
                          a.part.at)
    checks["clash"] = {"evaluated": decided, "required": len(refs) * (len(refs) - 1) // 2}

    # board edge, enclosure inner box, keep-in heights
    through = {o.ref for o in openings}
    decided = 0
    for ref, body in sorted(bodies.items()):
        (cmin, zlo_min, zhi_min), (cmax, zlo_max, zhi_max) = solids[ref]
        part, ok = body.part, True
        known_xy = part.tol_xy is not None
        if ref not in through and len(board.outline) >= 3:
            ok &= record("envelope", _judge(not _inside(cmin, board.outline), not _inside(cmax, board.outline),
                                            body.exact, known_xy), "board", (ref,), "the body leaves the board outline",
                         part.at)
        if envelope is not None and envelope.inner is not None and ref not in through:
            tol = envelope.inner_tol
            fail = not _in_box(cmin, envelope.inner, BIG if tol is None else tol)
            clear = _in_box(cmax, envelope.inner, -BIG if tol is None else -tol)
            ok &= record("envelope", _judge(fail, not clear, body.exact, known_xy and tol is not None),
                         "enclosure", (ref,), "the body leaves the enclosure's inner box", part.at)
        for keep, rise_min, rise_max, where in (
                (envelope and envelope.top, zhi_min, zhi_max, "top"),
                (envelope and envelope.bottom, -thickness - zlo_min, -thickness - zlo_max, "bottom")):
            if keep is None or rise_max <= 0:
                continue
            ok &= record("envelope", _judge(rise_min > keep.hi, rise_max > keep.lo, body.exact,
                                            part.tol_z is not None and keep.tol is not None),
                         "enclosure", (ref,), f"the body rises past the {where} keep-in height {keep.nominal:g} mm",
                         part.at)
        decided += ok
    checks["envelope"] = {"evaluated": decided, "required": len(refs)}

    # connectors through their openings
    decided = 0
    for o in openings:
        body = bodies.get(o.ref)
        if body is None or envelope is None or envelope.inner is None:
            incomplete.append(f"connector: {o.ref}: " + ("no body" if body is None else "no enclosure inner box"))
            continue
        axis = 0 if o.wall[1] == "x" else 1
        sign = 1.0 if o.wall[0] == "+" else -1.0
        wall = sign * envelope.inner[axis + (2 if sign > 0 else 0)]
        tol = BIG if o.tol is None else o.tol
        known = body.part.tol_xy is not None and body.part.tol_z is not None and o.tol is not None
        (cmin, zlo_min, zhi_min), (cmax, zlo_max, zhi_max) = solids[o.ref]
        stand_min = max(sign * c[axis] for c in cmin) - wall - tol
        stand_max = max(sign * c[axis] for c in cmax) - wall + tol
        if stand_max < o.reach:   # even an outer bound of the solid falls short
            reach = "fail"
        elif stand_min >= o.reach:
            reach = "clear" if body.exact else "unknown"
        else:
            reach = "within" if body.exact and known else "unknown"
        along = [c[1 - axis] for c in cmax]
        fits = (o.span[0] + tol <= min(along) and max(along) <= o.span[1] - tol
                and o.z[0] + tol <= zlo_max and zhi_max <= o.z[1] - tol)
        along = [c[1 - axis] for c in cmin]
        out = (min(along) < o.span[0] - tol or max(along) > o.span[1] + tol
               or zlo_min < o.z[0] - tol or zhi_min > o.z[1] + tol)
        fit = _judge(out, not fits, body.exact, known)
        verdicts = (reach, fit)
        worst = next(v for v in ("fail", "unknown", "within", "clear") if v in verdicts)
        message = ("the connector does not reach through its opening" if reach == "fail"
                   else "the connector does not fit its opening" if fit == "fail"
                   else "the connector's reach and fit through its opening")
        decided += record("connector", worst, "enclosure", (o.ref,), message, body.part.at)
    checks["connector"] = {"evaluated": decided, "required": len(openings)}

    # screw head and driver access above each mounting hole
    decided = 0
    for s in screws:
        t = -thickness if s.bottom else 0.0
        cyl = [(s.head_d / 2, 0.0, s.head_h), (s.driver_d / 2, s.head_h, s.reach)]
        cyl = [(r, t - h1, t - h0) if s.bottom else (r, h0, h1) for r, h0, h1 in cyl]
        verdicts = []
        for ref, body in sorted(bodies.items()):
            x, y = _local(body.part, s.at)

            def hit(most: bool, body: _Body = body, x: float = x, y: float = y) -> bool:
                cx, cy, hx, hy, *_ = body.local(most)
                _, zlo, zhi = body.solid(most, thickness)
                gap = math.hypot(max(abs(x - cx) - hx, 0.0), max(abs(y - cy) - hy, 0.0))
                return any(gap < r - EPS and min(zhi, h1) - max(zlo, h0) > EPS for r, h0, h1 in cyl)

            verdict = _judge(hit(False), hit(True), body.exact, body.known)
            record("screw", verdict, "3D", (ref,), f"the body stands in the screw access at ({s.at[0]:g}, "
                   f"{s.at[1]:g})", s.at)
            verdicts.append(verdict)
        if "fail" in verdicts or (len(bodies) == len(refs) and set(verdicts) <= {"clear"}):
            decided += 1
        elif len(bodies) < len(refs):
            incomplete.append(f"screw: access at ({s.at[0]:g}, {s.at[1]:g}): parts with no body may stand in it")
    checks["screw"] = {"evaluated": decided, "required": len(screws)}

    for name, counts in checks.items():
        counts["status"] = ("NOT_RUN" if not counts["required"] else "FAIL" if name in failed
                            else "PASS" if counts["evaluated"] == counts["required"] else "INCOMPLETE")
    if findings:
        status = "FAIL"
    elif missing or incomplete or within or not bodies or any(
            c["evaluated"] != c["required"] for c in checks.values()):
        status = "INCOMPLETE"   # zero parts evaluated is never PASS
    else:
        status = "PASS"
    return BridgeResult(status, checks, findings, within, incomplete, missing, sorted(bodiless))


# ------------------------------------------------------------------------------ readers


def step_box(text: str) -> tuple[Box3 | None, str]:
    """The bounding box of a single-part STEP file in mm and its product name, or (None, why not).

    A bounding-box reading, not B-rep: every 3D CARTESIAN_POINT (vertices, B-spline control points, whose hull holds
    the curve, and placements), with circles, ellipses, spheres and tori grown by their radius about their centre,
    so the box holds the solid. Assemblies and transformed or offset geometry are refused: their points are not in
    one frame."""
    refused = re.search(r"\b(NEXT_ASSEMBLY_USAGE_OCCURRENCE|MAPPED_ITEM|ITEM_DEFINED_TRANSFORMATION|OFFSET_SURFACE|"
                        r"OFFSET_CURVE_3D|SURFACE_OF_REVOLUTION)\b", text)
    if refused:
        return None, f"STEP holds {refused.group(1)}: needs a CAD kernel"
    products = re.findall(r"#\d+\s*=\s*PRODUCT\s*\(\s*'([^']*)'\s*,\s*'([^']*)'", text)
    if len(products) != 1:
        return None, f"STEP holds {len(products)} products: not one part"
    if re.search(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", text):
        unit = INCH_MM
    elif (si := re.search(r"SI_UNIT\s*\(\s*(\.\w+\.|\$)\s*,\s*\.METRE\.\s*\)", text)) is not None:
        unit = {".MILLI.": 1.0, ".CENTI.": 10.0, "$": 1000.0, ".MICRO.": 0.001}.get(si.group(1), 0.0)
    else:
        unit = 0.0
    if not unit:
        return None, "STEP length unit not recognised"
    entities = {int(i): (name, args) for i, name, args in
                re.findall(r"#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*?)\)\s*;", text, re.S)}
    number = r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"
    points = {}
    for i, (name, args) in entities.items():
        if name == "CARTESIAN_POINT" and (m := re.fullmatch(
                rf"\s*'[^']*'\s*,\s*\(\s*{number}\s*,\s*{number}\s*,\s*{number}\s*\)\s*", args)):
            points[i] = tuple(float(v) for v in m.groups())
    if not points:
        return None, "STEP has no 3D points"
    lo = [min(p[k] for p in points.values()) for k in range(3)]
    hi = [max(p[k] for p in points.values()) for k in range(3)]
    grow = {"CIRCLE": 1, "ELLIPSE": 2, "SPHERICAL_SURFACE": 1, "TOROIDAL_SURFACE": 2,
            "DEGENERATE_TOROIDAL_SURFACE": 2}
    for name, args in entities.values():
        if name not in grow:
            continue
        m = re.match(rf"\s*'[^']*'\s*,\s*#(\d+)\s*,\s*{number}(?:\s*,\s*{number})?", args)
        place = entities.get(int(m.group(1))) if m else None
        centre = re.match(r"\s*'[^']*'\s*,\s*#(\d+)", place[1]) if place else None
        if m is None or centre is None or int(centre.group(1)) not in points:
            return None, f"STEP {name} without a readable centre"
        a, b = float(m.group(2)), float(m.group(3) or 0.0)
        r = max(a, b) if name == "ELLIPSE" else a + b
        c = points[int(centre.group(1))]
        lo = [min(lo[k], c[k] - r) for k in range(3)]
        hi = [max(hi[k], c[k] + r) for k in range(3)]
    box = tuple(v * unit for v in (*lo, *hi))
    return box, products[0][1] or products[0][0]  # type: ignore[return-value]


def _model(pattern: ET.Element | None, folder: Path) -> Model | None:
    """DipTrace's <Model3D>: Rotate in degrees (sense and X-Y-Z order are this module's convention, not checked
    against DipTrace for a turn about more than one axis), Zoom the scale, Offset taken in inches like AutoHeight
    (verified for AutoHeight only: a wrong unit or order misplaces the box, which the pin-to-pad check then fails).
    IPC_XOff/IPC_YOff of a file model are not applied: their meaning is not established."""
    el = pattern.find("Model3D") if pattern is not None else None
    if el is None:
        return None
    triple = [(_f(t, "X", d), _f(t, "Y", d), _f(t, "Z", d)) if (t := el.find(tag)) is not None else (d, d, d)
              for tag, d in (("Rotate", 0.0), ("Offset", 0.0), ("Zoom", 1.0))]
    rotate, offset, scale = triple[0], tuple(v * INCH_MM for v in triple[1]), triple[2]
    kind = el.get("Type")
    if el.get("Mirror") == "Y":
        return Model(None, False, source="a mirrored <Model3D>: not supported")
    if kind == "IPC-7351":
        outline = [(_f(p, "X"), _f(p, "Y")) for s in pattern.findall("Shapes/Shape")  # type: ignore[union-attr]
                   if s.get("Layer") == "Top Outline" for p in s.findall("Points/Point")]
        height = _f(el, "AutoHeight") * INCH_MM
        if not outline or height <= 0 or _f(el, "IPC_XOff") or _f(el, "IPC_YOff"):
            return Model(None, True, source="generated body without a Top Outline and AutoHeight, or with an IPC "
                                            "offset of unknown meaning")
        x0, y0, x1, y1 = box_of(outline)
        return Model((x0, y0, 0.0, x1, y1, height), True, rotate, offset, scale,  # type: ignore[arg-type]
                     source="generated IPC-7351 body: Top Outline by AutoHeight")
    if kind == "File":
        name = (el.findtext("Filename/Path") or "").replace("\\", "/")
        file = folder / Path(name).name
        if not name or not file.is_file() or file.suffix.lower() not in (".step", ".stp"):
            return Model(None, False, source=f"STEP model {name!r} not found beside the board", file=name)
        box, why = step_box(file.read_text(errors="replace"))
        return Model(box, False, rotate, offset, scale,  # type: ignore[arg-type]
                     source=f"STEP bounding box of {file.name} ({why})" if box else f"{file.name}: {why}",
                     file=name, found=True)
    return Model(None, False, source=f"<Model3D Type={kind!r}>: not supported")


def read_parts(path: Path) -> dict[str, Part]:
    """RefDes -> place, side and stated 3D model of every component of a DipTrace board export; tolerances unknown."""
    root = load_export(path).root
    libraries = root.findall("Library") + root.findall("Library/Library")
    patterns = {p.get("PatternStyle") or "": p for lib in libraries for p in lib.findall("Patterns/Pattern")}
    parts = {}
    for comp in root.findall("Board/Components/Component"):
        if comp.get("Type") == "Via":
            continue
        ref = comp.findtext("RefDes") or f"component {comp.get('Id')}"
        parts[ref] = Part(ref, (_f(comp, "X"), _f(comp, "Y")), _f(comp, "Angle"), comp.get("Side") == "Bottom",
                          _model(patterns.get(comp.get("PatternStyle") or ""), path.parent))
    return parts
