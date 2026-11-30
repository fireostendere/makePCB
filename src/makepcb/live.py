"""Client for the read and DRC tools of supported CAD MCP servers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path

from . import routing
from .model import Finding, GateResult, not_run
from .run import blocking, report

PROFILES = {"altium": {"pcb_run_drc"}, "easyeda": {"pcb_read", "pcb_drc"},
            "kicad": {"list_tracks", "list_nets"}}
EASY_TRACK = re.compile(r"(.+) L(\d+) ([-.\d]+),([-.\d]+)→([-.\d]+),([-.\d]+) w([.\d]+)")


def _drc(name: str, total: int, items: list, count_key: str) -> GateResult:
    if type(total) is not int or total < 0 or not isinstance(items, list) or len(items) > total:
        raise ValueError(f"inconsistent {name} DRC report")
    gate = GateResult(name + "-DRC", "CAD design rule check")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"invalid {name} DRC item")
        message = item.get(count_key) or item.get("type") or item.get("name") or "DRC violation"
        at = None
        if item.get("x_mils") is not None and item.get("y_mils") is not None:
            at = (routing.number(item["x_mils"]) * 0.0254, routing.number(item["y_mils"]) * 0.0254)
        elif item.get("atMm") is not None:
            x, y = item["atMm"]
            at = routing.number(x), routing.number(y)
        gate.add(Finding(str(item.get("layer") or "board"), (), str(message), at=at))
    if len(items) < total:
        gate.add(Finding("board", (), f"{total-len(items)} additional violations omitted by server"))
    gate.numbers["reported_violations"] = total
    return gate.close()


def _easy_routes(data: dict) -> dict:
    tracks = data["tracks"]
    if (data["units"] != "mm" or not isinstance(tracks, list)
            or data["routing"]["tracks"] != len(tracks)):
        raise ValueError("incomplete EasyEDA pcb_read tracks")
    result = []
    for raw in tracks:
        match = EASY_TRACK.fullmatch(raw)
        if not match:
            raise ValueError("unrecognized EasyEDA track record")
        net, layer, x1, y1, x2, y2, width = match.groups()
        result.append({"type": "track", "layer": {"1": "F.Cu", "2": "B.Cu"}.get(layer, "L"+layer),
                       "net_name": "" if net == "·" else net, "width_mm": float(width),
                       "start": {"x_mm": float(x1), "y_mm": float(y1)},
                       "end": {"x_mm": float(x2), "y_mm": float(y2)}})
    return {"tracks": result}


async def check_session(session, profile: str = "auto", rules: Path | None = None):
    names = set()
    cursor = None
    while True:
        page = await session.list_tools(cursor=cursor)
        names.update(tool.name for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            break
    if profile == "auto":
        matches = [name for name, tools in PROFILES.items() if tools <= names]
        if len(matches) != 1:
            raise ValueError(f"select --profile explicitly; matching profiles: {matches}")
        profile = matches[0]
    if PROFILES[profile] - names:
        raise ValueError(f"{profile} server is missing tools: {sorted(PROFILES[profile] - names)}")

    async def call(tool, **arguments):
        response = await session.call_tool(tool, arguments, read_timeout_seconds=timedelta(minutes=5))
        if response.isError:
            raise ValueError(f"{tool}: " + " ".join(getattr(c, "text", "") for c in response.content))
        data = response.structuredContent
        if data is None and len(response.content) == 1 and response.content[0].type == "text":
            data = json.loads(response.content[0].text)
        if not isinstance(data, dict) or data.get("error") or data.get("ok") is False:
            raise ValueError(f"{tool} returned an invalid result")
        return data

    try:
        if profile == "altium":
            if rules:
                raise ValueError("Altium live DRC uses the project's Altium rules; use a board file for routing overrides")
            data = await call("pcb_run_drc")
            verdict = data.get("verdict")
            reason = str(data.get("verdict_reason") or data.get("reason") or verdict or "")
            if verdict == "not_run" or ("drc_confirmed" in data and data["drc_confirmed"] is not True):
                return [not_run("ALTIUM-DRC", "Altium DRC", reason or "DRC did not confirm completion")]
            gate = _drc("ALTIUM", data["violation_count"], data["violations"], "description")
            if verdict:
                gate.numbers["provider_verdict"] = verdict
                gate.note = reason
            if verdict == "fail" and not gate.findings:
                gate.add(Finding("board", (), reason or "provider reported failure"))
            if verdict == "incomplete" or data.get("report_stopped_at_limit"):
                return [gate.close(), not_run("ALTIUM-DRC-COMPLETE", "complete DRC", reason)]
            return [gate.close()]
        if profile == "easyeda":
            snapshot = await call("pcb_read", tracks=True, pads=True)
            tracks = _easy_routes(snapshot)
            nets = set()
            for component in snapshot["components"]:
                for pad in component["pads"]:
                    _, sep, net = pad.rpartition("→")
                    if not sep:
                        raise ValueError("unrecognized EasyEDA pad record")
                    if net and net != "·":
                        nets.add(net)
            results = routing.check(tracks, nets, rules)
            response = await call("pcb_drc")
            data = response["drc"]
            if isinstance(data, dict) and "violations" in data and not data.get("error"):
                results.append(_drc("EASYEDA", data["violations"], data["items"], "message"))
            else:
                results.append(not_run("EASYEDA-DRC", "EasyEDA native DRC", str(data)[:500]))
            conn = response["connectivity"]
            gate = GateResult("EASYEDA-CONNECTIVITY", "shorts and unrouted connections")
            count, shorts = conn["unroutedConnections"], conn["shorts"]
            if type(count) is not int or count < 0 or not isinstance(shorts, list):
                raise ValueError("invalid EasyEDA connectivity summary")
            if count:
                gate.add(Finding("board", (), f"{count} unrouted connections"))
            for short in shorts:
                gate.add(Finding("board", (), f"short: {short}"))
            return [*results, gate.close()]
        nets = {item["name"] for item in (await call("list_nets"))["nets"]}
        results = routing.check(await call("list_tracks"), nets, rules)
        if "run_drc" in names:
            data = await call("run_drc", severity="error")
            gate = _drc("KICAD", data["summary"]["total"], data["violations"], "description")
            gate.note = "KiCad DRC checks the last saved board. Track checks use the open editor."
        else:
            gate = not_run("KICAD-DRC", "KiCad DRC", "run_drc is unavailable on this server")
        return [*results, gate]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"unexpected {profile} MCP response: {exc}") from exc


async def run_live(profile: str, rules: Path | None, url: str | None, stdio: list[str] | None):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    async with AsyncExitStack() as stack:
        if url:
            import httpx
            token = os.environ.get("MAKEPCB_CAD_TOKEN")
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            http = await stack.enter_async_context(httpx.AsyncClient(headers=headers, timeout=300))
            read, write, _ = await stack.enter_async_context(streamable_http_client(url, http_client=http))
        else:
            if not stdio:
                raise ValueError("CAD stdio command is missing")
            cad_env = {k: v for k, v in os.environ.items()
                       if k.startswith(("KICAD_", "EDA_AGENT_", "ALTIUM_", "EASYEDA_"))}
            params = StdioServerParameters(command=stdio[0], args=stdio[1:], env=cad_env)
            read, write = await stack.enter_async_context(stdio_client(params))
        client = await stack.enter_async_context(ClientSession(read, write))
        await client.initialize()
        return await check_session(client, profile, rules)


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the active board through its CAD MCP server")
    parser.add_argument("--profile", choices=["auto", *PROFILES], default="auto")
    parser.add_argument("--offline", action="store_true", help="allow NOT_RUN in the verdict")
    parser.add_argument("--rules", type=Path, help="optional scalar net currents for routing checks")
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--url", help="Streamable HTTP endpoint")
    transport.add_argument("--stdio", nargs=argparse.REMAINDER, help="CAD server executable and arguments")
    args = parser.parse_args()
    if args.stdio == []:
        parser.error("--stdio needs a command")
    try:
        gates = asyncio.run(run_live(args.profile, args.rules, args.url, args.stdio))
    except ImportError:
        parser.exit(2, "Install makepcb[mcp] for live checks\n")
    except Exception as exc:
        # anyio task groups can wrap a single provider/connection error on session exit.
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        print(f"CAD MCP: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report(gates, "active CAD editor", args.offline), ensure_ascii=False, indent=1))
    return int(bool(blocking(gates, offline=args.offline)))
