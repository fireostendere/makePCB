"""Quality gates for DipTrace schematic and board exports.

``run_gates(path)`` reads the file once and returns one ``GateResult`` per gate;
``makepcb <file>`` prints them. See docs/QUALITY_GATES.md.
"""

from __future__ import annotations

from .model import Finding, GateResult, Status
from .run import blocking, main, run_gates

__all__ = ["Finding", "GateResult", "Status", "blocking", "main", "run_gates"]
