"""Local stdio server for MCP hosts and cooperating CAD tools."""

from pathlib import Path

from .interchange import check, from_json
from .run import report, run_gates


def main() -> None:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise SystemExit("Install makepcb[mcp] to start the MCP server") from exc
    server = FastMCP("makePCB")

    @server.tool()
    def check_design(path: str, adapter: str = "auto", offline: bool = False,
                     native: str | None = None, rules: str | None = None,
                     schematic: str | None = None) -> dict:
        """Check a local CAD design/export. Optional sidecars follow makepcb CLI semantics."""
        options = {key: Path(value) if value is not None else None
                   for key, value in (("native", native), ("rules", rules), ("schematic", schematic))}
        return report(run_gates(Path(path), adapter=adapter, **options), path, offline)

    @server.tool()
    def check_netlist(design: dict, reference: dict | None = None, offline: bool = False) -> dict:
        """Check inline makepcb.netlist.v1 data from any CAD tool. Example:
        {"schema":"makepcb.netlist.v1","components":["J1"],"nets":[{"name":"VCC","pins":[{"ref":"J1","pin":"1"}]}]}.
        Optionally compare a reference in the same format.
        """
        expected = from_json(reference) if reference is not None else None
        return report(check(from_json(design), expected), "inline", offline)

    server.run(transport="stdio")
