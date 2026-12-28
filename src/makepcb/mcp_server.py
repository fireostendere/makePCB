"""Local stdio server for MCP hosts and cooperating CAD tools."""

import argparse
import json
from pathlib import Path

from . import routing
from easyeda_conv.board_reader import read_board
from .iteration import parse_box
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
    def plan_schematic(path: str, nets: list[str] | None = None) -> dict:
        """Find missing drawings on declared, two-pin DipTrace nets. Returns plan_add_wire
        requests (not routes) and issues requiring a decision. Never writes or signs off."""
        from .wire import plan_schematic as propose
        return propose(Path(path), nets)

    @server.tool()
    def plan_cleanup(path: str, box: str | None = None, frozen: str | None = None,
                     rules: str | None = None, prune_nets: list[str] | None = None) -> dict:
        """Propose trace edits for a DipTrace board XML, optionally inside x0,y0,x1,y1 mm.
        Use prune_nets for a removal-only pass on explicitly selected ordinary signals.
        Frozen board copper stays fixed. Returns edits and counts, never writes or signs off."""
        from .cleanup import plan_cleanup as propose
        return propose(read_board(Path(path)), box=parse_box(box) if box else None,
                       frozen=read_board(Path(frozen)) if frozen else None,
                       rules=Path(rules) if rules else None, prune_nets=prune_nets).preview()

    @server.tool()
    def plan_route(path: str, box: str, nets: list[str] | None = None, width: float | None = None,
                   rules: str | None = None, priority_nets: list[str] | None = None, power_first: bool = False,
                   unchanged_attempts: int = 1, max_tries: int = 8, local_margin: float = 2.0,
                   local_budget: int = 30_000, local_only: bool = False, budget: int = 400_000,
                   via_reach: float = 1.5, seconds: float | None = None) -> dict:
        """Propose new tracks for a DipTrace board XML in x0,y0,x1,y1 mm. Omit nets to find
        open nets. Set local_only for a bounded first pass. Margins and via_reach in mm;
        seconds: a wall-clock limit for the search (none by default).
        Returns the edit plan, unfinished nets and search log, never writes or signs off."""
        try:
            from .router import Search, plan_route as propose
        except ModuleNotFoundError as exc:
            if exc.name != "numpy":
                raise
            raise ValueError("Install makepcb[route] for routing") from exc
        search = Search(margin_mm=local_margin, local_budget=local_budget, escalate=not local_only,
                        unchanged_attempts=unchanged_attempts, via_reach_mm=via_reach,
                        priority_nets=tuple(priority_nets or ()), power_first=power_first, seconds=seconds)
        diagnostics: list[str] = []
        plan, requested, left = propose(read_board(Path(path)), parse_box(box), nets=nets, width=width,
                                        rules=Path(rules) if rules else None, search=search,
                                        budget=budget, max_tries=max_tries, log=diagnostics.append)
        return {**plan.preview(), "nets": requested, "left": left, "diagnostics": diagnostics}

    sessions: list = []   # one route action session per server, made on first use

    def route_session():
        if not sessions:
            import tempfile
            try:
                from .route_actions import RouteSession
            except ModuleNotFoundError as exc:
                if exc.name != "numpy":
                    raise
                raise ValueError("Install makepcb[route] for routing") from exc
            sessions.append(RouteSession(Path(tempfile.mkdtemp(prefix="makepcb-route-"))))
        return sessions[0]

    @server.tool()
    def observe_route(path: str, box: str, nets: list[str] | None = None, locked: list[str] | None = None,
                      actions: int = 8, seconds: float | None = None, rules: str | None = None) -> dict:
        """Observe a DipTrace board XML for routing in x0,y0,x1,y1 mm: a stable state_id, the open
        pad groups with their blockers, the remaining budget (actions and seconds for the whole run)
        and what may not change. The board becomes the session's current revision. Never writes."""
        scope = {"box": list(parse_box(box)), **({"nets": nets} if nets else {}),
                 **({"locked": locked} if locked else {})}
        return route_session().observe_route(Path(path), scope, {"actions": actions, "seconds": seconds},
                                             Path(rules) if rules else None)

    @server.tool()
    def enumerate_actions(state_id: str) -> dict:
        """The closed catalog of legal actions for an observed state; stop is always one."""
        return {"state_id": state_id, "actions": route_session().enumerate_actions(state_id)}

    @server.tool()
    def simulate_action(choice: str, budget: float | None = None) -> dict:
        """choice: the policy's answer as strict JSON {"state_id": "...", "action_id": "..."}; any
        other key, a stale state or an id outside the catalog is refused. Runs the action on a copy
        through the router and its guard (budget: wall seconds for it) and returns the candidate and
        its real outcome. Spends one action; never changes the board."""
        session = route_session()
        picked = session.select(choice)
        return session.simulate_action(picked["state_id"], picked["action_id"], budget)

    @server.tool()
    async def verify_candidate(candidate_id: str) -> dict:
        """Write a candidate through the DipTrace MCP adapter to a new file, read it back into the
        evidence envelope and return the refusals; verified only when there are none."""
        import asyncio
        # the adapter runs its own event loop (asyncio.run), which cannot start inside this one
        refusals = await asyncio.to_thread(route_session().verify_candidate, candidate_id)
        return {"candidate_id": candidate_id, "verified": not refusals, "refusals": refusals}

    @server.tool()
    def apply_verified(candidate_id: str, expected_revision: str) -> dict:
        """Make a verified candidate's written file the session's revision, only if its base is both
        expected_revision and the current revision. The source board is never touched."""
        return route_session().apply_verified(candidate_id, expected_revision)

    @server.tool()
    def inspect_impact(before: str, after: str, before_rules: str | None = None,
                       after_rules: str | None = None, connectivity: bool = False,
                       parity: bool = False) -> dict:
        """Compare saved DipTrace boards for local review. Returns affected nets, layers,
        pours and reasons to run full checks. Never writes, routes, runs DRC or signs off."""
        from .impact import check_connectivity, impact
        if bool(before_rules) != bool(after_rules):
            raise ValueError("supply both before and after rules, or neither")
        r0, r1 = Path(before_rules) if before_rules else None, Path(after_rules) if after_rules else None
        result = impact(Path(before), Path(after), before_rules=r0, after_rules=r1)
        if connectivity or parity:
            result.report["connectivity"] = check_connectivity(result, r0, r1, parity=parity)
        return result.report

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
                     schematic: str | None = None, refill: bool = False,
                     preserve_drawing: str | None = None, pin_contract: str | None = None) -> dict:
        """Check a local CAD design/export. Optional sidecars follow makepcb CLI semantics;
        refill: judge freshly poured copper, not the fill saved in the file."""
        options = {key: Path(value) if value is not None else None
                   for key, value in (("native", native), ("rules", rules), ("schematic", schematic),
                                      ("preserve_drawing", preserve_drawing), ("pin_contract", pin_contract))}
        return report(run_gates(Path(path), adapter=adapter, refill=refill, **options), path, offline)

    @server.tool()
    def check_netlist(design: dict, reference: dict | None = None, offline: bool = False) -> dict:
        """Check inline makepcb.netlist.v1 data from any CAD tool. Example:
        {"schema":"makepcb.netlist.v1","components":["J1"],"nets":[{"name":"VCC","pins":[{"ref":"J1","pin":"1"}]}]}.
        Optionally compare a reference in the same format.
        """
        expected = from_json(reference) if reference is not None else None
        return report(check(from_json(design), expected), "inline", offline)

    @server.tool()
    def spice_scenarios(scenarios: str) -> list[dict]:
        """List the scenarios of a makepcb.spice-scenario.v1 file: id, analysis, required probes with their bands.
        Reads one file, runs nothing."""
        from .spice import evaluate
        return [{"id": s["id"], "analysis": s["analysis"], "required": s["required"], "comparators": s["comparators"]}
                for s in evaluate.load_scenarios(Path(scenarios))]

    @server.tool()
    def spice_run(design: str, scenarios: str, models: str, out: str, baseline: str | None = None) -> dict:
        """Measure a frozen schematic's scenarios with the local BetterSPICE, exactly as `makepcb-spice run`: the
        schematic is only read, evidence goes to the empty folder `out`. Returns the evidence (PASS / FAIL /
        NOT_RUN / ERROR per required check). Never edits a circuit, routes, runs DRC or signs off."""
        from .spice import backend, runner
        if Path(out).exists() and any(Path(out).iterdir()):
            raise ValueError(f"{out} is not empty")
        return runner.run(Path(design), Path(scenarios), Path(models), Path(out),
                          baseline=Path(baseline) if baseline else None, exe=backend.find())

    @server.tool()
    def spice_evidence(out: str) -> dict:
        """Return the evidence.json a spice run left in `out`. Reads one file."""
        return json.loads((Path(out) / "evidence.json").read_text(encoding="utf-8"))

    server.run(transport="stdio")
