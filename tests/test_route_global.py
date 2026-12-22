"""Coarse global routing as a soft corridor for router.astar: partial edge tiles, serpentine and detour paths, the
unguided fallback, softness of the guide, and stop reasons that keep a plateau apart from convergence."""

from types import SimpleNamespace

import numpy as np
import pytest

from makepcb.route_global import H, V, capacity, corridor, fine_route, global_route
from makepcb.router import Policy

TILE, PITCH = 40, 5


def grid(ny, nx, layers=1):
    m = SimpleNamespace(res=0.05, ny=ny, nx=nx, layers=list(range(layers)))   # all astar reads of a Map
    return m, np.ones((layers, ny, nx), bool), np.ones((ny, nx), bool)


def guided(m, free, vfree, a, b, guide):
    goal = np.zeros_like(free)
    goal[(0, *b)] = True
    return fine_route(m, free, vfree, [(0, *a)], goal, Policy(), [0], guide, 400_000)


@pytest.mark.parametrize("side", [39, 40, 41, 80, 81])
def test_partial_edge_tiles(side):
    m, free, vfree = grid(side, side)
    cap = capacity(free, TILE, PITCH)
    n = -(-side // TILE)
    last = side - TILE * (n - 1)              # cells in the last tile row and column
    assert cap.shape == (1, 2, n, n)
    tracks = lambda cells: 1 + (cells - 1) // PITCH  # noqa: E731
    assert cap[0, H, -1, 0] == tracks(last) and cap[0, V, -1, 0] == tracks(min(TILE, side))
    assert cap[0, V, 0, -1] == tracks(last) and cap[0, H, -1, -1] == cap[0, V, -1, -1] == tracks(last)
    free[0, :, -1] = False                    # the last column closed: one free cell fewer in every row
    assert capacity(free, TILE, PITCH)[0, V, 0, -1] == (tracks(last - 1) if last > 1 else 0)
    free[0, :, -1] = True
    g = global_route(free, [((0, 0), (side - 1, side - 1))])
    assert g.stop == "converged" and g.paths[0][-1] == (n - 1, n - 1)
    guide = corridor(g, 0, free.shape)
    assert guide[0, side - 1, side - 1] == 0
    cells, fell_back = guided(m, free, vfree, (0, 0), (side - 1, side - 1), guide)
    assert cells[-1] == (0, side - 1, side - 1) and not fell_back


def test_serpentine():
    # channels a whole tile wide: one narrower than a tile is below the coarse resolution (then the fallback routes)
    m, free, vfree = grid(240, 280)
    free[0, :200, 58:62] = False              # gap at the bottom
    free[0, 40:, 138:142] = False             # gap at the top
    free[0, :200, 218:222] = False            # gap at the bottom
    g = global_route(free, [((20, 10), (20, 270))])
    rows = [ti for ti, _ in g.paths[0]]
    down = rows.index(5)
    assert g.stop == "converged" and rows.index(0, down) < rows.index(5, rows.index(0, down))
    cells, fell_back = guided(m, free, vfree, (20, 10), (20, 270), corridor(g, 0, free.shape))
    assert cells is not None and not fell_back
    i_at = lambda lo, hi: {i for _, i, j in cells if lo <= j < hi}  # noqa: E731
    assert min(i_at(58, 62)) >= 200 and max(i_at(138, 142)) < 40 and min(i_at(218, 222)) >= 200


def detour():
    m, free, vfree = grid(160, 160)
    free[0, :120, 78:82] = False              # only the bottom row of tiles gets past
    return m, free, vfree


def test_long_detour_where_the_straight_coarse_path_is_blocked():
    m, free, vfree = detour()
    g = global_route(free, [((20, 10), (20, 150))])
    assert (3, 1) in g.paths[0] or (3, 2) in g.paths[0]
    cells, fell_back = guided(m, free, vfree, (20, 10), (20, 150), corridor(g, 0, free.shape))
    assert cells is not None and not fell_back and max(i for _, i, _ in cells) >= 120


def test_too_narrow_corridor_falls_back_and_still_routes():
    m, free, vfree = detour()
    straight = np.full(free.shape, 1.0, np.float32)
    straight[:, :40, :] = 0.0                 # the top row of tiles only: the wall cuts it
    cells, fell_back = guided(m, free, vfree, (20, 10), (20, 150), straight)
    assert fell_back and cells is not None and cells[-1] == (0, 20, 150)


def test_guide_is_soft():
    m, free, vfree = grid(120, 120)
    free[0, :80, 58:62] = False
    guide = np.full(free.shape, 1.0, np.float32)
    guide[:, :40, :] = 0.0                    # top row of tiles, and the bottom-left tile for a box over all
    guide[:, 80:, :40] = 0.0
    cells, fell_back = guided(m, free, vfree, (10, 10), (10, 110), guide)
    assert not fell_back and cells[-1] == (0, 10, 110) and any(guide[c] > 0 for c in cells)


def bottleneck():
    """Three connections must all pass a gap that holds one track: the overflow can never reach zero."""
    _m, free, _v = grid(120, 160)
    free[0, :, 78:82] = False
    free[0, 50:53, 78:82] = True
    return free, [((20, 10), (20, 150)), ((60, 10), (60, 150)), ((100, 10), (100, 150))]


def test_stop_reasons():
    _m, free, _v = grid(120, 160)
    assert global_route(free, bottleneck()[1]).stop == "converged"
    free, conns = bottleneck()
    g = global_route(free, conns, rounds=10, patience=2)
    assert (g.stop, g.rounds) == ("plateau", 3) and g.overflow > 0 and all(g.paths)
    g = global_route(free, conns, rounds=1, patience=2)
    assert (g.stop, g.rounds) == ("round-cap", 1) and g.overflow > 0


def test_no_coarse_path_searches_unguided():
    m, free, vfree = grid(80, 120)
    free[0, :, 58:62] = False                 # a closed wall, away from the end tiles
    g = global_route(free, [((10, 10), (10, 110))])
    assert g.paths == [None] and corridor(g, 0, free.shape) is None
    assert guided(m, free, vfree, (10, 10), (10, 110), None) == (None, True)


def test_route_with_a_global_guide_leans_each_net_to_its_corridor(tmp_path):
    """Search.global_guide in route(): every net with pads gets a corridor search; a net with a route guide keeps it."""
    import json
    import sys
    from pathlib import Path

    from makepcb.router import Search, route
    sys.path.insert(0, str(Path(__file__).parent))
    import test_router_golden as golden
    board, nets, box, kw = golden.congested(tmp_path, n=4, gaps=2)
    lines: list[str] = []
    routes, left = route(board, nets, box, log=lines.append, search=Search(global_guide=True), **kw)
    assert routes and all("corridor=" in line for line in lines if " ok " in line)
    rules = tmp_path / "guides.json"
    rules.write_text(json.dumps({"route_guides": {"N0": {"corridors": [{"layer": "Top", "box": [0, 0, 20, 20]}]}}}))
    lines = []
    route(board, ["N0"], box, log=lines.append, rules=rules, search=Search(global_guide=True), **kw)
    assert "guided=1" in lines[0] and "corridor=" not in lines[0]
