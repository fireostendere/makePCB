"""Pairs, net classes and custom rules of KiCad as EasyEDA's rule tables."""

import json

import pytest

from makepcb.kicad_rules import ALL, Tables, custom, pairs, titles

DRU = """(version 1)
# (rule "off" (constraint clearance (min 9mm)))
(rule "pads" (constraint clearance (min 0.2mm)) (condition "A.Type == 'Pad' && B.Type=='Pad' && A.Net != B.Net"))
(rule "mains" (constraint clearance (min 3mm)) (constraint track_width (min 20mil) (opt 1mm)) (condition "A.hasNetclass('HV')"))
(rule "one net" (constraint track_width (min 0.4mm)) (condition "A.NetName == '/LED'"))
(rule "skew" (constraint skew (max 1.25mm) (within_diff_pairs)) (condition "A.NetClass == 'USB'"))
(rule "fine part" (constraint clearance (min 0.1mm)) (condition "A.memberOfFootprint('BGA*') && A.Type == 'Track'"))
(rule "near U1" (constraint clearance (min 0.5mm)) (condition "A.insideCourtyard('U1')"))
(rule "inside" (layer inner) (constraint track_width (min 0.3mm)))
(rule "elsewhere" (constraint clearance (min 5mm)) (condition "A.NetClass == 'None here'"))
"""


def tables():
    base = {"SAFE": {"safeSpacing": [{"content": [[0.0] * (i + 1) for i in range(13)]}]},
            "TRACK": {"track": {"content": [{"stroMin": 0, "stroDef": 0, "stroMax": 100}]}},
            "DIFFER_ENTAIL": {"stroWidth": {"content": [{}]}, "spacing": {"content": [{}]}, "differPairLenTolerMax": 10}}

    def spacing(context, gap):
        for row in context["safeSpacing"][0]["content"]:
            row[:] = [gap / 0.0254] * len(row)

    base = {rule: {"ruleState": "DEFAULT", "ruleContext": context} for rule, context in base.items()}
    spacing(base["SAFE"]["ruleContext"], 0.15)
    return Tables(base, 0.15, spacing)


def test_pairs_are_named_as_kicad_names_them():
    nets = ["/USB_D+", "/USB_D-", "P1_A_P", "P1_A_N", "/U1D+", "/U1D-", "LVDS_P2", "LVDS_N2", "GND", "VP", "SCL_P", "Net-(J1-PIN_P)",
            "Net-(J1-PIN_N)"]
    found = pairs(nets)
    assert found == [("/U1D+", "/U1D-"), ("/USB_D+", "/USB_D-"), ("LVDS_P2", "LVDS_N2"), ("P1_A_P", "P1_A_N")]
    assert list(titles(found)) == ["U1D", "USB_D", "LVDS2", "P1_A"]
    assert list(titles([("+", "-"), ("/A+", "/A-"), ("A_P", "A_N")])) == ["+", "A", "A_P"]  # no name twice


def test_class_and_custom_rules_land_in_their_tables():
    t = tables()
    t.net_class("HV", {"clearance": 1.0, "track_width": 0.8}, 0.0)
    t.net_class("USB", {"clearance": 0.15, "track_width": 0.2}, 0.0)
    t.pair(("NET_CLASS", "USB"), {"diff_pair_width": 0.2, "diff_pair_gap": 0.25}, 0.0, 0.18)
    members = {("NET_CLASS", "HV"), ("NET_CLASS", "USB"), ("NET", "/LED")}
    for rule in custom(DRU):
        t.take(rule, {("NET_CLASS", "USB")}, members)
    mm = lambda scope, i, j: round(t.at(scope, "SAFE")["safeSpacing"][0]["content"][i][j] * 0.0254, 3)  # noqa: E731
    assert (mm(ALL, 1, 1), mm(ALL, 1, 0), mm(ALL, 5, 5)) == (0.2, 0.1, 0.15)  # pads; the lesser one of an unknown condition
    assert mm(("NET_CLASS", "HV"), 0, 0) == mm(("NET_CLASS", "HV"), 7, 1) == 3.0
    assert "SAFE" not in t.made["NET_CLASS", "USB"]  # it asks for what all have
    track = lambda scope: t.at(scope, "TRACK")["track"]["content"][0]  # noqa: E731
    assert track(("NET_CLASS", "HV")) == {"stroMin": pytest.approx(20), "stroDef": pytest.approx(39.37, abs=0.01), "stroMax": 100}
    assert track(("NET", "/LED"))["stroMin"] == pytest.approx(15.748, abs=1e-3) and track(ALL)["stroMin"] == 0
    pair = t.at(("NET_CLASS", "USB"), "DIFFER_ENTAIL")
    assert pair["differPairLenTolerMax"] == pytest.approx(49.2126, abs=1e-3)
    assert [round(pair["stroWidth"]["content"][0][k] * 0.0254, 3) for k in ("stroMin", "stroDef")] == [0.18, 0.2]
    assert [round(pair["spacing"]["content"][0][k] * 0.0254, 3) for k in ("spacMin", "spacDef")] == [0.15, 0.25]
    t.pair(("NET_CLASS", "RF"), {"clearance": 0.2, "diff_pair_width": 0.22, "diff_pair_gap": 0.1}, 0.05, None)
    assert t.at(("NET_CLASS", "RF"), "DIFFER_ENTAIL")["spacing"]["content"][0]["spacMin"] == pytest.approx(0.1 / 0.0254, abs=1e-4)
    assert list(t.lost) == ["near U1 (clearance)", "inside (track_width)"] and len(t.wider) == 1


def test_records_say_who_goes_by_which_table():
    t = tables()
    t.net_class("USB", {"clearance": 0.3}, 0.0)
    t.pair(("NET_CLASS", "USB"), {}, 0.0, None)
    made = {tuple(json.loads(h["id"])[:1]) + (str(json.loads(h["id"])[1:]),): f for h, f in t.records(
        {"USB": ["D+", "D-"]}, {"D": ("D+", "D-"), "X": ("X+", "X-")}, {"D": ("NET_CLASS", "USB"), "X": ALL})}
    assert made["RULE_SELECTOR", "[['NET_CLASS', 'USB']]"]["ruleKeyValue"] == {"SAFE": "USB", "TRACK": "USB"}
    assert made["RULE_SELECTOR", "[['DIFF_PAIR', 'D']]"]["ruleKeyValue"] == {"DIFFER_ENTAIL": "USB"}
    assert ("RULE_SELECTOR", "[['DIFF_PAIR', 'X']]") not in made  # it goes by the common one
    assert {k: made["NET", "['D-']"][k] for k in ("netType", "differentialName", "isPositiveNet")} == \
        {"netType": "USB", "differentialName": "D", "isPositiveNet": False}
    assert made["NET", "['X+']"]["netType"] is None and made["NET", "['X+']"]["isPositiveNet"]
