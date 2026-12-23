"""KiCad's differential pairs, net classes and custom rules (.kicad_dru) as rules of an EasyEDA Pro board.

EasyEDA keeps a rule as a named table and says for a net class, a net or a pair which table it goes by. What a custom
rule says beyond that (a part's courtyard, a layer, a library) has no place there: such a rule is left out and named,
unless it allows less than the common one. Then all copper of its kinds gets the lesser value in the common table, or
the DRC would call an error what KiCad allows; the tables of the classes keep theirs.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .diptrace_easyeda import _json, _m
from .kicad_board import _all, _one
from .native_readback import parse

COPPER = tuple(range(7))  # rows of EasyEDA's clearance table: 0 track, 1-4 pads, 5 via, 6 fill, 7 pour
KINDS = {"Track": (0,), "Pad": (1, 2, 3, 4), "Via": (5,), "Zone": (7,)}
EDGES, HOLE = (8, 11), 12  # a cut-out and the board's outline
ALL = ("", "")
FREE = 10000.0  # mil: EasyEDA wants some limit for the skew of a pair, KiCad has none of its own
UNITS = {"": 1.0, "mm": 1.0, "um": 0.001, "mil": 0.0254, "in": 25.4}

Scope = tuple[str, str]  # "" for the whole board, NET_CLASS or NET, and its name
Record = list[Any]


def pairs(nets: Iterable[str]) -> list[tuple[str, str]]:
    """(plus, minus) of the nets KiCad takes for a pair: alike but for one +/- or P/N, only digits and _ after it."""
    known, found = set(nets), []
    for name in sorted(known):
        if m := re.fullmatch(r"(.*)([+P])([\d_]*)", name, re.DOTALL):
            mate = m[1] + {"+": "-", "P": "N"}[m[2]] + m[3]
            if mate in known:
                found.append((name, mate))
    return found


def titles(found: list[tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """A name for each pair: what its nets have in common."""
    named: dict[str, tuple[str, str]] = {}
    for plus, minus in found:
        common = re.sub(r"_?[+P]([\d_]*)$", r"\1", plus).strip("/ ")
        named[common if common and common not in named else plus] = plus, minus
    return named


@dataclass
class Custom:
    """One constraint of a custom rule, in mm."""
    name: str
    what: str
    low: float | None
    best: float | None
    high: float | None
    scope: Scope
    kinds: tuple[tuple[int, ...] | None, tuple[int, ...] | None]
    exact: bool  # the condition says no more than scope and kinds do


def _condition(text: str) -> tuple[Scope, tuple[Any, Any], bool]:
    scope, kinds, exact = ALL, {"A": None, "B": None}, "||" not in text
    for atom in filter(None, (a.strip() for a in text.split("&&"))):
        if (m := re.fullmatch(r"([AB])\.Type == '(\w+)'", atom)) and m[2] in KINDS:
            kinds[m[1]] = KINDS[m[2]]
        elif (m := re.fullmatch(r"[AB]\.(NetClass|NetName) == '([^'*?]+)'", atom)
              or re.fullmatch(r"[AB]\.(has(?:Exact)?Netclass)\('([^'*?]+)'\)", atom)) and scope == ALL:
            scope = "NET" if m[1] == "NetName" else "NET_CLASS", m[2]
        elif atom not in ("A.Net != B.Net", "A.inDiffPair('*')"):
            exact = False
    return scope, (kinds["A"], kinds["B"]), exact


def _mm(node: list[Any], key: str) -> float | None:
    m = re.fullmatch(r"([-+\d.]+)\s*([a-z]*)", " ".join(str(v) for v in _one(node, key)))
    return float(m[1]) * UNITS[m[2]] if m and m[2] in UNITS else None


def custom(text: str) -> list[Custom]:
    """The constraints of a .kicad_dru, the later ones being the stronger."""
    lines = (line for line in text.splitlines() if not line.lstrip().startswith("#"))
    found = []
    for rule in _all(parse("(rules " + "\n".join(lines) + ")"), "rule"):
        scope, kinds, exact = _condition(re.sub(r"\s*(==|!=)\s*", r" \1 ", str((_one(rule, "condition") or [""])[0])))
        exact = exact and not list(_all(rule, "layer")) and _one(rule, "severity") != ["ignore"]
        for one in _all(rule, "constraint"):
            found.append(Custom(str(rule[1]), str(one[1]), _mm(one, "min"), _mm(one, "opt"), _mm(one, "max"), scope, kinds, exact))
    return found


class Tables:
    """The board's rule records: `own` fits EasyEDA's clearance table to one common clearance in mm."""

    def __init__(self, base: dict[str, dict[str, Any]], safe: float, own: Callable[[dict[str, Any], float], None]) -> None:
        self.base, self.safe, self.own = base, safe, own
        self.made: dict[Scope, dict[str, dict[str, Any]]] = {}  # scope -> rule -> its record
        self.lost: Counter[str] = Counter()  # custom rules EasyEDA has no word for
        self.wider: Counter[str] = Counter()

    def at(self, scope: Scope, rule: str) -> dict[str, Any]:
        """The table of `rule` for `scope`, begun as a copy of the common one."""
        if scope == ALL:
            return self.base[rule]["ruleContext"]
        mine = self.made.setdefault(scope, {})
        if rule not in mine:
            mine[rule] = {**copy.deepcopy(self.base[rule]), "ruleState": "NORMAL"}
        return mine[rule]["ruleContext"]

    def every(self, scope: Scope, rule: str) -> list[dict[str, Any]]:
        """That table; for the whole board the tables of the classes too."""
        rest = [t[rule]["ruleContext"] for t in self.made.values() if rule in t] if scope == ALL else []
        return [self.at(scope, rule), *rest]

    def net_class(self, name: str, fields: dict[str, Any], floor: float) -> None:
        """Its clearance and track width; what it leaves out is the Default class's."""
        gap = max(float(fields.get("clearance") or self.safe), floor)
        if abs(gap - self.safe) > 1e-6:
            self.own(self.at(("NET_CLASS", name), "SAFE"), gap)
        self.at(("NET_CLASS", name), "TRACK")["track"]["content"][0]["stroDef"] = _m(float(fields.get("track_width") or 0.25))

    def pair(self, scope: Scope, fields: dict[str, Any], floor: float, narrowest: float | None) -> None:
        """How the pairs of a class are laid. Between the two tracks KiCad's DRC asks for the class's clearance or for the
        pair's gap, whichever is less."""
        table = self.at(scope, "DIFFER_ENTAIL")
        width = float(fields.get("diff_pair_width") or fields.get("track_width") or 0.2)
        gap = max(float(fields.get("clearance") or self.safe), floor)
        gap = max(min(gap, float(fields.get("diff_pair_gap") or gap)), floor)
        table["stroWidth"]["content"][0].update(stroMin=_m(min(width, narrowest or width)), stroDef=_m(width))
        table["spacing"]["content"][0].update(spacMin=_m(gap), spacDef=_m(max(gap, float(fields.get("diff_pair_gap") or gap))))
        table["differPairLenTolerMax"] = FREE

    def take(self, rule: Custom, pair_scopes: set[Scope], members: set[Scope]) -> None:
        """One custom rule, or its name among the lost."""
        if not self._take(rule, pair_scopes, members):
            self.lost[f"{rule.name} ({rule.what})"] += 1

    def _take(self, rule: Custom, pair_scopes: set[Scope], members: set[Scope]) -> bool:
        if rule.scope != ALL and rule.scope not in members:
            return rule.exact  # it speaks of nothing on this board
        low = rule.low
        if rule.what in ("clearance", "edge_clearance", "hole_clearance") and low is not None:
            if rule.what == "hole_clearance" and rule.kinds != (None, None) or not rule.exact and low >= self.safe:
                return False  # EasyEDA has the clearance of holes without copper alone
            ones, others = (k or (*COPPER, 7) for k in rule.kinds)
            others = {"edge_clearance": EDGES, "hole_clearance": (HOLE,)}.get(rule.what, others)
            # a condition that cannot be kept must not eat the greater clearance of a class
            for table in self.every(rule.scope, "SAFE") if rule.exact else [self.at(ALL, "SAFE")]:
                rows = table["safeSpacing"][0]["content"]
                for i, j in {(max(i, j), min(i, j)) for i in ones for j in others if max(i, j) < len(rows)}:
                    if 7 in (i, j):  # the gap of the pours is no less than what they are poured with
                        rows[i][j] = max(_m(low), rows[i][j])
                    elif rule.exact or _m(low) < rows[i][j]:
                        rows[i][j] = _m(low)
            if not rule.exact:
                self.wider[f"{rule.name}: its {low:g} mm goes for all copper of these kinds"] += 1
            return True
        if not rule.exact or rule.kinds[1] or rule.kinds[0] not in (None, KINDS["Track"]):
            return False
        if rule.what == "track_width":
            for table in self.every(rule.scope, "TRACK"):
                table["track"]["content"][0].update({key: _m(v) for key, v in (
                    ("stroMin", low), ("stroDef", rule.best), ("stroMax", rule.high)) if v is not None})
        elif rule.what == "hole_to_hole" and rule.scope == ALL and low is not None:
            self.at(ALL, "OTHER")["holeClearance"] = _m(low)
        elif rule.what in ("skew", "diff_pair_gap"):
            for scope in pair_scopes if rule.scope == ALL else pair_scopes & {rule.scope}:
                table = self.at(scope, "DIFFER_ENTAIL")
                if rule.what == "skew" and rule.high is not None:
                    table["differPairLenTolerMax"] = _m(rule.high)
                table["spacing"]["content"][0].update({key: _m(v) for key, v in (
                    ("spacMin", low), ("spacDef", rule.best)) if v is not None and rule.what != "skew"})
        elif rule.what == "length" and rule.scope != ALL:
            self.at(rule.scope, "NET_LENGTH").update(netLenMin=_m(low or 0.0), netLenMax=_m(rule.high or 0.0))
        else:
            return False
        return True

    def records(self, classes: dict[str, list[str]], named: dict[str, tuple[str, str]], scope_of: dict[str, Scope]) -> list[Record]:
        """The named tables, the nets with their class and pair, and who goes by which table."""
        found: list[Record] = []

        def put(key: list[Any], fields: dict[str, Any]) -> None:
            found.append([{"type": key[0], "ticket": 1, "id": _json(key)}, fields])

        def select(key: list[str], tables: dict[str, str]) -> None:
            put(["RULE_SELECTOR", key], {"ruleOrder": 4, "ruleKeyValue": tables, "copperValue": {}, "innerPlaneValue": {}, "parent": None})

        for scope, tables in self.made.items():
            title = scope[1] if scope[0] == "NET_CLASS" else f"net {scope[1]}"
            for rule, fields in tables.items():
                put(["RULE", rule, title], fields)
            if own := {rule: title for rule in tables if rule != "DIFFER_ENTAIL"}:
                select([*scope], own)
        kind = {net: name for name, nets in classes.items() for net in nets}
        half = {net: (title, i == 0) for title, two in named.items() for i, net in enumerate(two)}
        for net in dict.fromkeys([*kind, *half]):
            title, plus = half.get(net, (None, False))
            put(["NET", net], {"netType": kind.get(net), "specialColor": None, "retLine": True, "differentialName": title,
                               "isPositiveNet": plus, "equalLengthGroupName": None})
        for title in named:
            if scope_of[title] != ALL:
                select(["DIFF_PAIR", title], {"DIFFER_ENTAIL": scope_of[title][1]})
        return found
