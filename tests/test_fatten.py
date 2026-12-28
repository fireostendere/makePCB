"""makepcb.fatten: a supply widened where it has room."""
import json
import math

import pytest

pytest.importorskip("numpy")

from easyeda_conv.board_reader import read_board  # noqa: E402
from makepcb.cleanup import FabSpace  # noqa: E402
from makepcb.fatten import fatten  # noqa: E402
from makepcb.router import Policy, Route  # noqa: E402
from makepcb.synthetic import Pcb  # noqa: E402

BOX = (0, 0, 20, 20)


def test_a_thin_supply_is_as_wide_as_its_current_asks_but_for_the_tight_spot(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (3, 10), {1: "X", 2: "+5V"}, silk=None)
    pcb.comp("R2", "Chip", (17, 10), {1: "+5V", 2: "Y"}, silk=None)
    pcb.comp("R3", "Chip", (13, 11.1), {1: "A", 2: "B"}, silk=None)          # beside the way: no room for all of it
    board = read_board(pcb.write(tmp_path))
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"nets": {"+5V": {"amps": 3.0, "from": ["R1.2"], "to": {"R2.1": 3.0}}}}))
    a, b = (next(p.at for p in board.pads if p.net == "+5V" and p.owner == o) for o in ("R1", "R2"))
    thin = Route("+5V", 0.4, [a, b], [0], [], 0.45, 0.2)
    new = fatten(board, [thin], BOX, {}, Policy(width=0.25), rules)
    space = FabSpace(board, {}, BOX)
    from easyeda_conv.geom import Shape
    wide = max(r.width for r in new)
    assert 1.3 < wide < 1.45
    assert sum(math.dist(r.points[0], r.points[-1]) for r in new if r.width == wide) > 0.3 * math.dist(a, b)
    assert all(space.segment_ok(Shape((p, q), r.width / 2), 0, "+5V") for r in new for p, q in zip(r.points, r.points[1:]))
    assert new[0].points[0] == a and new[-1].points[-1] == b                  # one way still, end to end
    assert all(r.points[-1] == s.points[0] for r, s in zip(new, new[1:]))
    assert fatten(board, [thin], BOX, {}, Policy(width=0.25), None) == [thin]
