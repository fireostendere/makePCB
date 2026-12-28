"""Quality gates for DipTrace schematic and board exports.

``run_gates(path)`` reads the file once and returns one ``GateResult`` per gate;
``makepcb <file>`` prints them. See docs/QUALITY_GATES.md.
"""

from __future__ import annotations

import importlib
import sys

from .model import Finding, GateResult, Status
from .run import blocking, main, run_gates

__all__ = ["Finding", "GateResult", "Status", "blocking", "main", "run_gates"]

# shortcut: these modules live in easyeda_conv now and are loaded here at once, so that scripts which import them from
# makepcb go on working; drop this when none does
for _name in ("geom", "text", "xml_load", "board_reader", "schematic_reader", "easyeda_history", "easyeda_pro"):
    globals()[_name] = sys.modules[f"{__name__}.{_name}"] = importlib.import_module(f"easyeda_conv.{_name}")
