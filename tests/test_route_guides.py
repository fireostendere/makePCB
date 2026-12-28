"""A guide may constrain new copper, never open a blocked cell or relax along a fallback."""
from __future__ import annotations

import json

import pytest

from easyeda_conv.board_reader import read_board
from makepcb.route_guides import Guide, read_guides
from makepcb.router import Policy, Search, main, route
from makepcb.synthetic import Pcb

BOX = (2, 4, 18, 14)


def _board(tmp_path, *, bottom=False):
    pcb = Pcb()
    pcb.comp("J1", "Chip", (4, 8), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("J2", "Chip", (16, 8), {1: "B" if bottom else "SIG", 2: "SIG" if bottom else "B"},
             side="Bottom" if bottom else "Top", silk=None)
    return read_board(pcb.write(tmp_path))


def _rules(tmp_path, guide):
    path = tmp_path / "guides.json"
    path.write_text(json.dumps({"route_guides": {"SIG": guide}}))
    return path


def _corridor(layer, *box):
    return {"layer": layer, "box": list(box)}


def test_guided_detour_survives_cleanup_and_cli(tmp_path, capsys):
    board = _board(tmp_path)
    guide = {"corridors": [_corridor("Top", 4, 7, 8, 12), _corridor("Top", 7, 11, 13, 12),
                           _corridor("Top", 12, 7, 16, 12)], "via_windows": []}
    rules = _rules(tmp_path, guide)
    out = tmp_path / "plan.json"
    assert main([str(board.path), "--nets", "SIG", "--box", "2,4,18,14", "--rules", str(rules),
                 "--out", str(out), "--verbose"]) == 0
    assert "guided=1" in capsys.readouterr().err
    (edit,) = json.loads(out.read_text())["edits"]
    assert not edit["vias"] and set(edit["layers"]) == {"Top"}
    assert max(y for x, y in edit["points"]) >= 11
    controls = read_guides(board, {"SIG": guide})["SIG"]
    assert controls.allows(edit["points"], [0] * len(edit["layers"]), [])
    # Local escalation cannot exit this first-pass search box.
    routes, left = route(board, ["SIG"], BOX, rules=rules, search=Search(escalate=False))
    assert not routes and left == ["SIG"]


def test_via_windows_and_cross_layer_guide(tmp_path):
    board = _board(tmp_path, bottom=True)
    corridors = [_corridor("Top", 4, 7, 11, 9), _corridor("Bottom", 9, 7, 16, 9)]
    guide = {"corridors": corridors, "via_windows": [[9.5, 7.8, 10.5, 8.2]]}
    routes, left = route(board, ["SIG"], BOX, rules=_rules(tmp_path, guide), policy=Policy(width=.20))
    assert not left and len(routes) == 1
    (r,) = routes
    ((x, y),) = r.vias
    assert 9.5 <= x <= 10.5 and 7.8 <= y <= 8.2
    assert set(r.layers) == {0, 1}
    assert read_guides(board, {"SIG": guide})["SIG"].allows(r.points, r.layers, r.vias)
    for blocked in ({"via_windows": []}, {**guide, "via_windows": [[6, 7, 7, 9]]}):
        assert route(board, ["SIG"], BOX, rules=_rules(tmp_path, blocked)) == ([], ["SIG"])


def test_cannot_skip_a_corridor_or_cut_its_corner_between_samples():
    c = ((0, (0, 0, 2, 2)), (0, (1, 1, 3, 3)), (0, (2, 0, 4, 2)))
    guide = Guide(c, ())
    assert guide.allows([(0, 1), (4, 1)], [0], [])
    assert guide.allows([(4, 1), (0, 1)], [0], [])
    assert not guide.allows([(0, .99), (4, .99)], [0], [])
    assert not guide.allows([(0, .99), (2, .99), (4, .99)], [0, 0], [])
    gap = Guide(((0, (0, 0, 1.009, 1)), (0, (1.01, 0, 2, 1))), None)
    assert not gap.allows([(0, .5), (2, .5)], [0], [])


@pytest.mark.parametrize("bad", [None, [], {"unknown": {"via_windows": []}}, {"SIG": {}},
                                 {"SIG": {"corridors": []}}, {"SIG": {"via_window": []}},
                                 {"SIG": {"corridors": [_corridor("Bogus", 1, 1, 2, 2)]}},
                                 {"SIG": {"corridors": [_corridor("Top", 2, 1, 1, 2)]}},
                                 {"SIG": {"via_windows": [[1, 1, float("nan"), 2]]}},
                                 {"SIG": {"via_windows": [[1, True, 2, 2]]}}])
def test_invalid_guides_cannot_enable_unrestricted_search(tmp_path, bad):
    with pytest.raises(ValueError, match="route_guides"):
        read_guides(_board(tmp_path), bad)


def test_standalone_guides_over_mcp(tmp_path):
    import asyncio
    import sys
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    board = _board(tmp_path, bottom=True)
    source = board.path.read_bytes()

    async def check():
        params = mcp.StdioServerParameters(command=sys.executable, args=[
            "-c", "from makepcb.mcp_server import main; main()"])
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as client:
            await client.initialize()
            for windows in ([[9.5, 7.8, 10.5, 8.2]], []):
                rules = _rules(tmp_path, {"via_windows": windows})
                args = {"path": str(board.path), "box": "2,4,18,14", "rules": str(rules), "nets": ["SIG"]}
                result = await client.call_tool("plan_route", args)
                assert not result.isError
                preview = json.loads(result.content[0].text)
                assert preview["acceptance"] is False
                edits = preview["plan"]["edits"]
                if windows:
                    assert preview["left"] == [] and len(edits) == 1
                    ((x, y),) = edits[0]["vias"]
                    assert 9.5 <= x <= 10.5 and 7.8 <= y <= 8.2
                else:
                    assert preview["left"] == ["SIG"] and not edits
    asyncio.run(check())
    assert board.path.read_bytes() == source
