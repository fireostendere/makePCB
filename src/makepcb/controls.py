"""Named positive/negative control boards for the checkers (roadmap M0).

Every negative control has a positive twin that differs only in the defect. A case is a
synthetic DipTrace export (the model the gates read) and, where KiCad's DRC has a rule for the
defect, the same copper as a .kicad_pcb with the author's rules in a .kicad_dru. Synthetic
controls are not production benchmarks.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from easyeda_conv.board_reader import Board, read_board
from easyeda_conv.geom import Point
from .synthetic import Pcb, complete_schematic


@dataclass
class Case:
    control: str
    positive: bool
    check: str            # the check that must reject the negative and pass the positive
    xml: bytes            # the DipTrace export: board, or schematic for a schematic case
    name: str = "board.dipxml"
    files: dict[str, bytes] = field(default_factory=dict)   # written next to the export
    reference: bytes | None = None   # the original board a candidate is compared with
    native: bool = True   # KiCad's DRC has a rule for the defect

    @property
    def id(self) -> str:
        return f"{self.control}-{'positive' if self.positive else 'negative'}"

    def write(self, folder: Path) -> Path:
        for name, data in self.files.items():
            (folder / name).write_bytes(data)
        if self.reference is not None:
            (folder / "reference.dipxml").write_bytes(self.reference)
        path = folder / self.name
        path.write_bytes(self.xml)
        return path

    def write_kicad(self, folder: Path) -> Path | None:
        """board.kicad_pcb and board.kicad_dru beside it; None where native DRC cannot judge."""
        if not self.native:
            return None
        board = read_board(self.write(folder))
        (folder / "board.kicad_dru").write_text(kicad_rules(board))
        path = folder / "board.kicad_pcb"
        path.write_text(kicad_pcb(board))
        return path


def _pair(control: str, check: str, good: Pcb | bytes, bad: Pcb | bytes, **more) -> list[Case]:
    return [Case(control, positive, check, p.xml() if isinstance(p, Pcb) else p, **more)
            for positive, p in ((True, good), (False, bad))]


def _pins(pcb: Pcb, net: str, *places: tuple[float, float]) -> None:
    """A round through-hole pad of the net at each place: something for the copper to join."""
    for at in places:
        pcb.comp(f"P{len(pcb.components) + 1}", "Dot", at, {1: net})


def _short(cross: bool) -> Pcb:
    """Net B crosses net A: on the other layer, or on the same layer (a short)."""
    pcb = Pcb()
    _pins(pcb, "A", (3, 10), (17, 10))
    _pins(pcb, "B", (10, 3), (10, 17))
    pcb.trace("A", [(3, 10), (17, 10, 0, 0.25)])
    pcb.trace("B", [(10, 3), (10, 17, 0 if cross else 1, 0.25)])
    return pcb


def _terminal(gap: float | None) -> Pcb:
    """SIG from R1.2 towards R2.1, whose pad edge is at x 13.5; the copper stops `gap` short of it."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (5, 10), {1: "X1", 2: "SIG"})
    pcb.comp("R2", "Chip", (15, 10), {1: "SIG", 2: "X2"})
    end = 14.0 if gap is None else round(13.5 - gap - 0.125, 4)
    pcb.trace("SIG", [(6, 10), (end, 10, 0, 0.25)])
    return pcb


def _arc(true_arc: bool) -> Pcb:
    """An arc that clears a pad of another net by 0.3 mm at its top, or its chord through that pad."""
    pcb = Pcb()
    _pins(pcb, "OBS", (10, 10))
    _pins(pcb, "SIG", (4, 10), (16, 10))
    middle = [(10, 11.225, 0, 0.25, "arc")] if true_arc else []
    pcb.trace("SIG", [(4, 10), *middle, (16, 10, 0, 0.25)])
    return pcb


def _pair_lanes(cross: bool) -> Pcb:
    """A declared pair 0.5 mm apart between two 0.5 mm pitch parts; crossed: the lanes swap sides
    through each other on Top, so they end on the far part's other pads."""
    pcb = Pcb()
    pcb.diff_pairs = [("LANE_P", "LANE_N")]
    p, n = (10.0, 10.5)
    pcb.comp("J1", "Pair", (3, 10.25), {1: "LANE_P", 2: "LANE_N"}, angle=math.pi / 2)
    pcb.comp("J2", "Pair", (17, 10.25), {1: "LANE_N", 2: "LANE_P"} if cross else {1: "LANE_P", 2: "LANE_N"},
             angle=math.pi / 2)
    if cross:
        pcb.trace("LANE_P", [(3, p), (9.75, p, 0, 0.2), (10.25, n, 0, 0.2), (17, n, 0, 0.2)])
        pcb.trace("LANE_N", [(3, n), (9.75, n, 0, 0.2), (10.25, p, 0, 0.2), (17, p, 0, 0.2)])
    else:
        pcb.trace("LANE_P", [(3, p), (17, p, 0, 0.2)])
        pcb.trace("LANE_N", [(3, n), (17, n, 0, 0.2)])
    return pcb


def _width(width: float) -> Pcb:
    """The author's rule deck asks for 0.35 mm traces (the audit's project minimum)."""
    pcb = _terminal(None)
    pcb.sizes = 'MinTrace="0.35" MinDrill="0.2" MinRing="0.1"'
    pcb.nets["SIG"] = []
    pcb.trace("SIG", [(6, 10), (14, 10, 0, width)])
    return pcb


def _via_board() -> Pcb:
    """Four layers; SIG dives from Top to In1 and back. The author's vias are blind Top-In1 and
    tented, which the DipTrace export as read here cannot state (no sample of its blind-via
    attributes exists in this repository), so the candidate that lost both reads the same."""
    pcb = _terminal(None)
    pcb.layer_names = ["Top", "In1", "In2", "Bottom"]
    pcb.nets["SIG"] = []
    pcb.trace("SIG", [(6, 10), (8, 10, 0, 0.25, "via"), (12, 10, 1, 0.25, "via"), (14, 10, 0, 0.25)])
    return pcb


def _qfn(between_pads: bool) -> Pcb:
    """GND leaves the exposed pad of a 0.5 mm pitch QFN: through the corner, or between pads 1 and 2
    (0.25 mm of space for a 0.2 mm trace)."""
    pcb = Pcb()
    pcb.comp("U1", "Qfn", (10, 10), {1: "A", 2: "B", 9: "GND"})
    end = (6.0, 10.0) if between_pads else (7.5, 7.5)
    pcb.trace("GND", [(10, 10), (*end, 0, 0.2)])
    return pcb


def _island(cut: bool) -> Pcb:
    """A Top GND pour joins R1.1 and R2.2 alone; net CUT runs across it on Top (the pour is cut in
    two) or on Bottom."""
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 10), {1: "GND", 2: "L"})
    pcb.comp("R2", "Chip", (16, 10), {1: "R", 2: "GND"})
    pcb.comp("J3", "Header", (11.27, 3), {1: "CUT", 2: "N3"})
    pcb.comp("J4", "Header", (11.27, 17), {1: "CUT", 2: "N4"})
    pcb.trace("CUT", [(10, 3), (10, 17, 0 if cut else 1, 0.25)])
    pcb.pour(0, box=(1.0, 5.0, 19.0, 15.0))
    return pcb


MODEL = (b'<Model3D Mirror="N" NoSearch="N" Units="mm" Type="File" KeepPins="N"><Filename>'
         b'<Path>chip.step</Path><Var>chip.step</Var></Filename></Model3D>')
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _modelled() -> bytes:
    """Two chips whose pattern names chip.step (DipTrace's <Model3D Type="File">, as in the
    fixture export); the file is beside the board or not."""
    xml = _terminal(None).xml()
    anchor = b'</Pads></Pattern>\n  <Pattern PatternStyle="Header">'
    assert xml.count(anchor) == 1
    return xml.replace(anchor, b"</Pads>" + MODEL + anchor[len(b"</Pads>"):])


def _hierarchy(child_sheet: bool) -> bytes:
    """Block B1 on the main sheet linked to HC1 on its child sheet, or the child sheet missing."""
    sch = complete_schematic()
    block = sch.part("B1", "Block", (12.54, 4), ["MID"], value="Child")
    child = sch.part("HC1", "HConn", (0, 0), ["LOCAL"], sheet=1, value="X")
    root = ET.fromstring(sch.xml())
    if child_sheet:
        root.find("Schematic/SheetSettings/Sheets").append(ET.fromstring(
            "<Sheet><Id>1</Id><Name>Child</Name><Type>Hierarchy Block</Type><BlockId>59</BlockId>"
            "<SheetWidth>297</SheetWidth><SheetHeight>210</SheetHeight></Sheet>"))
    root.find("Schematic/Components")[block].set("BlockId", "59")
    pin = root.find("Library/Components/Component[@ComponentStyle='Block']/Part/Pins/Pin")
    pin.set("PadId", str(child))
    pin.find("PadNumber").text = "HC1"
    return ET.tostring(root)


def cases() -> list[Case]:
    found = _pair("short", "PCB-CLEARANCE", _short(False), _short(True))
    for um in (20, 50, 100, 200):
        found += _pair(f"terminal-gap-{um}um", "PCB-UNROUTED", _terminal(None), _terminal(um / 1000))
    found += _pair("arc-vs-chord", "PCB-CLEARANCE", _arc(True), _arc(False))
    found += _pair("pair-crossing", "PCB-CLEARANCE", _pair_lanes(False), _pair_lanes(True))
    found += _pair("trace-width", "PCB-FAB", _width(0.35), _width(0.25))
    original = _via_board().xml()
    found += _pair("via-span-tenting", "PCB-VIASPAN", original, original, reference=original,
                   native=False)
    found += _pair("qfn-escape", "PCB-CLEARANCE", _qfn(False), _qfn(True))
    found += _pair("gnd-island", "PCB-UNROUTED", _island(False), _island(True))
    good, bad = _pair("physical-model", "PCB-3DMODEL", _modelled(), _modelled(), native=False)
    good.files["chip.step"] = STEP
    found += [good, bad]
    found += _pair("child-sheet", "SCH-DRAWING", _hierarchy(True), _hierarchy(False),
                   name="design.dchxml", native=False)
    return found


# ------------------------------------------------------------------------------ KiCad text


def _kicad_layer(board: Board, layer: int) -> str:
    index = board.layers.index(layer)
    return "F.Cu" if index == 0 else "B.Cu" if index == len(board.layers) - 1 else f"In{index}.Cu"


def _xy(p: Point) -> str:
    return f"{p[0]:.4f} {0.0 - p[1]:.4f}"   # DipTrace's Y runs up, KiCad's down


def _arc_middle(points: list[Point]) -> Point:
    """The middle of the arc whose chords the reader made (equal turns) through these points."""
    (ax, ay), (bx, by), (cx, cy) = points[0], points[1], points[-1]
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    sq = [ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy]
    ox = (sq[0] * (by - cy) + sq[1] * (cy - ay) + sq[2] * (ay - by)) / d
    oy = (sq[0] * (cx - bx) + sq[1] * (ax - cx) + sq[2] * (bx - ax)) / d
    n = len(points) - 1
    mx = (points[n // 2][0] + points[(n + 1) // 2][0]) / 2.0
    my = (points[n // 2][1] + points[(n + 1) // 2][1]) / 2.0
    scale = math.dist((ax, ay), (ox, oy)) / math.dist((mx, my), (ox, oy))
    return ox + (mx - ox) * scale, oy + (my - oy) * scale


def kicad_rules(board: Board) -> str:
    """The author's rules the DipTrace file holds, as KiCad custom rules."""
    clearance = max(t.get("TraceToTrace", 0.0) for t in board.clearances.values())
    width = max(s.get("MinTrace", 0.0) for s in board.sizes.values())
    return ("(version 1)\n"
            f'(rule "author clearance" (constraint clearance (min {clearance}mm)))\n'
            f'(rule "author trace width" (constraint track_width (min {width}mm)))\n')


def kicad_pcb(board: Board) -> str:
    """The board's copper as a KiCad 8 board file (KiCad 10 reads it): parts' pads, traces with
    true arcs, drilled vias, pours as unfilled zones (DRC refills them), the outline."""
    layer = {k: _kicad_layer(board, k) for k in board.layers}
    nets = list(dict.fromkeys(n for n in [*(p.net for p in board.pads), *(s.net for s in board.segments),
                                          *(p.net for p in board.pours)] if n))
    code = {n: i + 1 for i, n in enumerate(nets)}
    inner = "".join(f' ({i} "In{i}.Cu" signal)' for i in range(1, len(board.layers) - 1))
    out = ['(kicad_pcb (version 20240108) (generator "makepcb")', " (general (thickness 1.6))",
           ' (paper "A4")',
           f' (layers (0 "F.Cu" signal){inner} (31 "B.Cu" signal) (34 "B.Paste" user)'
           ' (35 "F.Paste" user) (36 "B.SilkS" user) (37 "F.SilkS" user) (38 "B.Mask" user)'
           ' (39 "F.Mask" user) (44 "Edge.Cuts" user) (49 "F.Fab" user))',
           " (setup (pad_to_mask_clearance 0))", ' (net 0 "")',
           *(f' (net {code[n]} "{n}")' for n in nets)]
    for ref in dict.fromkeys(p.owner for p in board.pads if p.part):
        out.append(f' (footprint "makepcb:{ref}" (layer "F.Cu") (at 0 0)'
                   f' (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab")'
                   " (effects (font (size 1 1) (thickness 0.15))))")
        for pad in (p for p in board.pads if p.part and p.owner == ref):
            x0, y0, x1, y1 = pad.shape.box
            side = "B" if pad.layers and board.layers[-1] in pad.layers else "F"
            kind, layers = (("thru_hole", f'(drill {pad.hole}) (layers "*.Cu" "*.Mask")') if pad.hole
                            else ("smd", f'(layers "{side}.Cu" "{side}.Paste" "{side}.Mask")'))
            net = f' (net {code[pad.net]} "{pad.net}")' if pad.net else ""
            out.append(f'  (pad "{pad.number}" {kind} {"rect" if pad.shape.filled else "oval"}'
                       f" (at {_xy(((x0 + x1) / 2, (y0 + y1) / 2))}) (size {x1 - x0:.4f} {y1 - y0:.4f})"
                       f" {layers}{net})")
        out.append(" )")
    segments, i = board.segments, 0
    while i < len(segments):
        s = segments[i]
        run = [s]
        while (s.arc and i + len(run) < len(segments) and segments[i + len(run)].arc
               and segments[i + len(run)].trace == s.trace and segments[i + len(run)].a == run[-1].b):
            run.append(segments[i + len(run)])  # shortcut: two arcs back to back in one trace merge into one
        i += len(run)
        tail = f'(width {s.width}) (layer "{layer[s.layer]}") (net {code[s.net]}))'
        if s.arc:
            points = [run[0].a, *(r.b for r in run)]
            out.append(f" (arc (start {_xy(points[0])}) (mid {_xy(_arc_middle(points))})"
                       f" (end {_xy(points[-1])}) {tail}")
        else:
            out.append(f" (segment (start {_xy(s.a)}) (end {_xy(s.b)}) {tail}")
    for via in (p for p in board.pads if p.via and p.drilled):
        out.append(f" (via (at {_xy(via.at)}) (size {2 * via.shape.radius}) (drill {via.hole})"
                   f' (layers "F.Cu" "B.Cu") (net {code[via.net] if via.net else 0}))')
    for pour in (p for p in board.pours if p.poured and p.net):
        pts = " ".join(f"(xy {_xy(p)})" for p in pour.outline)
        out.append(f' (zone (net {code[pour.net]}) (net_name "{pour.net}") (layer "{layer[pour.layer]}")'
                   f" (hatch edge 0.5) (connect_pads (clearance {pour.clearance}))"
                   f" (min_thickness {pour.line_width}) (fill yes (thermal_gap {pour.clearance})"
                   f" (thermal_bridge_width {pour.spoke_width})) (polygon (pts {pts})))")
    outline = board.outline
    for a, b in zip(outline, outline[1:] + outline[:1], strict=True):
        out.append(f' (gr_line (start {_xy(a)}) (end {_xy(b)}) (stroke (width 0.05) (type default))'
                   ' (layer "Edge.Cuts"))')
    return "\n".join(out) + "\n)\n"
