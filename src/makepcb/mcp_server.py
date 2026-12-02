"""Local stdio server for MCP hosts and cooperating CAD tools."""

import argparse
from pathlib import Path

from . import routing
from .live import PROFILES, run_live

from .interchange import check, from_json
from .run import report, run_gates


def main() -> None:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise SystemExit("Install makepcb[mcp] to start the MCP server") from exc
    parser = argparse.ArgumentParser(description="makePCB MCP server")
    parser.add_argument("--profile", choices=["auto", *PROFILES], default="auto")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--cad-url", help="upstream CAD Streamable HTTP URL")
    target.add_argument("--cad-stdio", nargs=argparse.REMAINDER, help="upstream CAD command and arguments")
    args = parser.parse_args()
    if args.cad_stdio == []:
        parser.error("--cad-stdio needs a command")
    server = FastMCP("makePCB")

    if args.cad_url or args.cad_stdio:
        @server.tool()
        async def check_active_board(offline: bool = False, rules: str | None = None) -> dict:
            """Run checks against the active editor on the CAD connection configured at startup."""
            gates = await run_live(args.profile, Path(rules) if rules else None, args.cad_url, args.cad_stdio)
            return report(gates, "active CAD editor", offline)

    @server.tool()
    def check_routing(tracks: list[dict], nets: list[str], rules: str | None = None,
                      offline: bool = False) -> dict:
        """Check tracks in mm. Each has type (track/arc), net_name, layer (F.Cu/B.Cu/inner),
        width_mm, start/end points with x_mm and y_mm, and a mid point for arcs.
        Supply all declared net names so an unrouted differential mate is visible.
        """
        from .model import not_run
        gates = routing.check({"tracks": tracks}, set(nets), Path(rules) if rules else None)
        gates.append(not_run("CAD-NATIVE", "CAD native DRC", "routing snapshot only"))
        return report(gates, "inline routing", offline)

    @server.tool()
    def check_design(path: str, adapter: str = "auto", offline: bool = False,
                     native: str | None = None, rules: str | None = None,
                     schematic: str | None = None, refill: bool = False) -> dict:
        """Check a local CAD design/export. Optional sidecars follow makepcb CLI semantics;
        refill: judge freshly poured copper, not the fill saved in the file."""
        options = {key: Path(value) if value is not None else None
                   for key, value in (("native", native), ("rules", rules), ("schematic", schematic))}
        return report(run_gates(Path(path), adapter=adapter, refill=refill, **options), path, offline)

    @server.tool()
    def check_netlist(design: dict, reference: dict | None = None, offline: bool = False) -> dict:
        """Check inline makepcb.netlist.v1 data from any CAD tool. Example:
        {"schema":"makepcb.netlist.v1","components":["J1"],"nets":[{"name":"VCC","pins":[{"ref":"J1","pin":"1"}]}]}.
        Optionally compare a reference in the same format.
        """
        expected = from_json(reference) if reference is not None else None
        return report(check(from_json(design), expected), "inline", offline)

    server.run(transport="stdio")
