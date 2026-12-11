"""Text size and net-name conventions shared by the schematic and the board gates."""

from __future__ import annotations

import math
import re

from .geom import Point, transform

# Measured on DipTrace 5.3 schematic output, vector font: a 9 pt label of 8 characters
# is about 17 mm wide and 2.5 mm high.
ADVANCE_MM_PER_CHAR_PT = 0.235
HEIGHT_MM_PER_PT = 0.28
# Not measured: distance between the baselines of a multi-line note.
LINE_PITCH_MM_PER_PT = 0.52
# A board marking (RefDes, value) character by character: DipTrace's own PDF of a board whose labels were "AAA" and
# "AAAAAAA" for each character (2026-12-08). The sum of the advances is the box, 0.06 mm round the ink at 3 pt;
# "_" and "Q" reach MARK_TAIL_MM_PER_PT below the capitals. Any other character keeps the average above.
MARK_ADVANCE_MM_PER_PT = {
    "A": 0.2729, "B": 0.2494, "C": 0.2612, "D": 0.2494, "E": 0.2353, "F": 0.2377, "G": 0.2612, "H": 0.2494,
    "I": 0.0776, "J": 0.2000, "K": 0.2494, "L": 0.2235, "M": 0.2729, "N": 0.2494, "O": 0.2729, "P": 0.2482,
    "Q": 0.2727, "R": 0.2482, "S": 0.2494, "T": 0.2482, "U": 0.2482, "V": 0.2729, "W": 0.3221, "X": 0.2482,
    "Y": 0.2718, "Z": 0.2482, "0": 0.2482, "1": 0.1388, "2": 0.2482, "3": 0.2482, "4": 0.2597, "5": 0.2479,
    "6": 0.2362, "7": 0.2479, "8": 0.2479, "9": 0.2362, "_": 0.3079, "-": 0.2185, "+": 0.2974}
MARK_TAIL_MM_PER_PT = 0.05
# A marking's Vert="Bottom" anchor lies this far under the middle of its capitals, Vert="Top" this far over it: DipTrace's
# PDFs of a board (Bottom, 3 pt) and of a schematic (Top and Bottom, 6 pt), 2026-12-08.
MARK_DESCENT_MM_PER_PT = 0.243

GROUND_NAME = re.compile(r"^(?:[ADP]?GND|GND[ADP]?|VSS[A-Z]?)(?:[_\-.].*)?$", re.IGNORECASE)
SUPPLY_NAME = re.compile(r"^(?!.*_(?:EN|ENABLE|PG|GOOD|SENSE|OK)$)"
                         r"(?:\+.+|VBUS.*|VCC.*|VDD.*|VIN.*|VBAT.*|\d+V\d*.*)$", re.IGNORECASE)
"""A supply rail by its name; a control or status line named after one (5V_EN, VBUS_SENSE) is not."""


def text_size(text: str, points: float) -> tuple[float, float]:
    """Width and height in mm of one line."""
    return (ADVANCE_MM_PER_CHAR_PT * points * len(text), HEIGHT_MM_PER_PT * points)


def marking_size(text: str, points: float) -> tuple[float, float]:
    """Width and height in mm of a board marking; the box grows both ways (it stays centred on its anchor) when a
    letter reaches below the capitals."""
    low = MARK_TAIL_MM_PER_PT if "_" in text or "Q" in text else 0.0
    width = sum(MARK_ADVANCE_MM_PER_PT.get(ch, ADVANCE_MM_PER_CHAR_PT) for ch in text)
    return (width * points, (HEIGHT_MM_PER_PT + 2 * low) * points)


def marking_anchor(anchor: Point, vert: str, points: float, angle: float) -> Point:
    """The middle of a marking's capitals from its anchor and Vert alignment (the text box is centred there)."""
    lift = {"Bottom": MARK_DESCENT_MM_PER_PT, "Top": -MARK_DESCENT_MM_PER_PT}.get(vert, 0.0) * points
    return (anchor[0] - lift * math.sin(angle), anchor[1] + lift * math.cos(angle))


def block_size(lines: list[str], points: float, spacing: float = 1.0) -> tuple[float, float]:
    width = max((text_size(line, points)[0] for line in lines), default=0.0)
    pitch = LINE_PITCH_MM_PER_PT * points * (spacing or 1.0)
    return (width, HEIGHT_MM_PER_PT * points + pitch * max(len(lines) - 1, 0))


def text_corners(
    anchor: Point, size: tuple[float, float], horz: str, vert: str, angle: float
) -> list[Point]:
    """Corners of a text block placed by its alignment point and rotated about it."""
    w, h = size
    x0 = {"Left": 0.0, "Right": -w}.get(horz, -w / 2.0)
    y0 = {"Top": -h, "Bottom": 0.0}.get(vert, -h / 2.0)
    local = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    return [transform(p, at=anchor, angle=angle) for p in local]
