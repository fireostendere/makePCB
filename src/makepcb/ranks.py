"""Whose way matters more (the owner, 2026-12-22): a high-speed pair first, then a supply, then a crystal's and a converter's own lines, then an
ordinary signal; a pull-up, an LED, a button and a ground pad's way to its plane go round all of them, through as many vias as that takes."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

from .board_gates import SUPPLY_NET, is_ground
from easyeda_conv.board_reader import Board, Pad

PAIR, SUPPLY, QUIET, SIGNAL, LOOSE = 5, 4, 3, 2, 1      # of two nets that want one place the one with the lower number makes room
CRYSTAL = re.compile(r"^(Y|X|XTAL)\d")
SHOWN = re.compile(r"^(LED|SW|BTN|KEY)\d")               # what a person sees or presses


def ranks(board: Board, nets: Iterable[str], pairs: Iterable[str] = (), supplies: Iterable[str] = ()) -> dict[str, int]:
    """The rank of each net, told from the parts it joins. `pairs`: the nets of declared pairs; `supplies`: those with a width of their own."""
    pairs, supplies = set(pairs), set(supplies)
    pads: dict[str, list[Pad]] = defaultdict(list)
    parts: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.net and p.owner and not p.via:
            pads[p.net].append(p)
            parts[p.owner].append(p)
    rail = lambda n: n in supplies or is_ground(n) or bool(SUPPLY_NET.match(n))  # noqa: E731
    switched = {min({p.net for p in ps}, key=lambda n: (len(pads[n]), n)) for owner, ps in parts.items() if re.match(r"L\d", owner) and len(ps) == 2}
    converters = {p.owner for n in switched for p in pads[n] if len(parts[p.owner]) >= 5}
    out = {}
    for net in nets:
        on = {p.owner for p in pads[net]}
        if net in pairs:
            out[net] = PAIR
        elif net in supplies or net in switched:
            out[net] = SUPPLY
        elif is_ground(net):
            out[net] = LOOSE
        elif any(CRYSTAL.match(o) for o in on) or on & converters:
            out[net] = QUIET
        elif any(SHOWN.match(o) for o in on) or any(
                re.match(r"R\d", o) and len(parts[o]) == 2 and any(q.net != net and rail(q.net) for q in parts[o]) for o in on):
            out[net] = LOOSE
        else:
            out[net] = SIGNAL
    return out
