"""Read a saved KiCad board back and refuse any change outside the items an edit may touch.

Both files are parsed straight from their s-expressions, so the check does not depend on the
writer that produced them. Every item outside the allowed set is compared field by field; an
object kind the comparer does not know is refused, never skipped.
"""

from __future__ import annotations

import re
from typing import Any

from . import interchange
from .model import Finding, GateResult

STAGES = ("reader", "fill", "proposal", "apply", "native")

_TOKEN = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")

_TRACK = {"start", "end", "width", "layer", "net", "uuid", "tstamp", "locked", "status", "solder_mask_margin"}
# Direct fields each copper item may carry; anything else is an unsupported object.
FIELDS: dict[str, set[str]] = {
    "segment": _TRACK,
    "arc": _TRACK | {"mid"},
    "via": {"at", "size", "drill", "layers", "net", "uuid", "tstamp", "locked", "free", "status",
            "remove_unused_layers", "keep_end_layers", "zone_layer_connections", "padstack", "teardrops",
            "tenting", "covering", "plugging", "filling", "capping", "backdrill", "type"},
    "zone": {"net", "net_name", "layer", "layers", "uuid", "tstamp", "name", "hatch", "priority",
             "connect_pads", "min_thickness", "filled_areas_thickness", "keepout", "fill", "polygon",
             "filled_polygon", "fill_segments", "locked", "attr", "placement"},
    "footprint": {"at", "layer", "locked", "placed", "uuid", "tstamp", "property", "path", "sheetname",
                  "sheetfile", "descr", "tags", "attr", "fp_text", "fp_text_box", "fp_line", "fp_rect",
                  "fp_circle", "fp_arc", "fp_poly", "fp_curve", "pad", "model", "zone", "group", "dimension",
                  "net_tie_pad_groups", "solder_mask_margin", "solder_paste_margin", "solder_paste_ratio",
                  "solder_paste_margin_ratio", "clearance", "zone_connect", "thermal_width", "thermal_gap",
                  "private_layers", "embedded_fonts", "embedded_files", "component_classes",
                  "duplicate_pad_numbers_are_jumpers", "jumper_pad_groups", "units", "autoplace_cost90",
                  "autoplace_cost180", "version", "generator", "generator_version"},
}
# Board-level kinds compared whole, field by field. Net classes and the rule deck live in the
# .kicad_pro / .kicad_dru, which native_drc hashes; `net_class` is the legacy in-board form.
BOARD = {"version", "generator", "generator_version", "general", "paper", "title_block", "layers", "setup",
         "property", "net", "net_class", "embedded_fonts", "embedded_files", "gr_line", "gr_rect", "gr_circle",
         "gr_arc", "gr_poly", "gr_curve", "gr_bbox", "gr_text", "gr_text_box", "dimension", "group", "target",
         "image", "table", "generated", "barcode"}
# Writer identity only; changes no physical or electrical meaning.
IGNORED = {"generator", "generator_version"}
# Zone fill output: a refill is expected to change it, the outline/net/priority are compared.
FILL = {"filled_polygon", "fill_segments"}


def parse(text: str) -> list:
    """One s-expression as nested lists; quoted text stays str, bare numbers become float."""
    stack: list[list] = [[]]
    for token in _TOKEN.findall(text):
        if token == "(":
            stack.append([])
        elif token == ")":
            if len(stack) < 2:
                raise ValueError("unbalanced ')' in board file")
            node = stack.pop()
            stack[-1].append(node)
        elif token[0] == '"':
            stack[-1].append(re.sub(r"\\(.)", lambda m: "\n" if m[1] == "n" else m[1], token[1:-1]))
        else:
            stack[-1].append(float(token) if _NUMBER.fullmatch(token) else token)
    if len(stack) != 1 or len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise ValueError("board file is not one balanced s-expression")
    return stack[0][0]


def _frozen(node: Any) -> Any:
    return tuple(_frozen(item) for item in node) if isinstance(node, list) else node


def _text(value: Any) -> str:
    if isinstance(value, tuple):
        return "(" + " ".join(_text(item) for item in value) + ")"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _short(value: Any) -> str:
    shown = "absent" if value is None else _text(value)
    return shown if len(shown) <= 160 else shown[:157] + "..."


def _uuid(node: list) -> str | None:
    for child in node[1:]:
        if isinstance(child, list) and len(child) > 1 and child[0] in ("uuid", "tstamp"):
            return str(child[1])
    return None


def _fields(kind: str, node: list, where: str, unsupported: list[Finding]) -> dict[str, Any]:
    known = FIELDS.get(kind)
    fields: dict[str, Any] = {"locked": False} if known else {}
    if kind == "via":
        fields["type"] = "through"
    head: list = []
    for child in node[1:]:
        if not isinstance(child, list):
            if kind == "via" and child in ("blind", "micro", "through"):
                fields["type"] = child
            elif child == "locked" and known:
                fields["locked"] = True
            else:
                head.append(child)
            continue
        sub = _text(child[0]) if child else "()"  # a `layers` entry starts with its number
        if known is not None and sub not in known:
            unsupported.append(Finding(where, (kind, _short(sub)), "unsupported object"))
            continue
        if sub in IGNORED or (kind == "zone" and sub in FILL):
            continue
        if sub == "locked" and known:
            fields["locked"] = child[1:] == ["yes"]
            continue
        if sub == "type" and kind == "via":
            fields["type"] = child[1] if len(child) > 1 else None
            continue
        name = sub
        if sub in ("pad", "property") and len(child) > 1 and not isinstance(child[1], list):
            name = f"{sub} {_text(child[1])}"
        n = 2
        while name in fields:
            name, n = f"{sub} #{n}", n + 1
        fields[name] = _frozen(child)
    if head:
        fields["head"] = tuple(head)
    return fields


def _items(tree: list, where: str, unsupported: list[Finding]) -> dict[str, tuple[str, dict[str, Any]]]:
    if not tree or tree[0] != "kicad_pcb":
        raise ValueError(f"{where} board is not a kicad_pcb file")
    items: dict[str, tuple[str, dict[str, Any]]] = {}
    for node in tree[1:]:
        kind = node[0] if isinstance(node, list) and node and isinstance(node[0], str) else None
        if kind is None or (kind not in FIELDS and kind not in BOARD):
            unsupported.append(Finding(where, (_short(kind if kind else _frozen(node)),), "unsupported object"))
            continue
        if kind in IGNORED:
            continue
        key = _uuid(node)
        if key is None:
            key = kind if len(node) < 2 or isinstance(node[1], list) else f"{kind} {_text(node[1])}"
        base, n = key, 2
        while key in items:
            key, n = f"{base} #{n}", n + 1
        items[key] = (kind, _fields(kind, node, where, unsupported))
    return items


def _pad_net(pad: Any) -> Any:
    return next((child for child in pad if isinstance(child, tuple) and child[:1] == ("net",)), None)


def _netlist(items: dict[str, tuple[str, dict[str, Any]]]) -> interchange.Netlist:
    """Pad-to-net mapping of the saved board, as the schematic comparison expects it."""
    refs: list[str] = []
    nets: dict[str, list[tuple[str, str]]] = {}
    for kind, fields in items.values():
        if kind != "footprint" or "board_only" in fields.get("attr", ()):
            continue
        ref = fields.get("property Reference", (None, None, ""))[2]
        for value in fields.values():
            if isinstance(value, tuple) and value[:2] == ("fp_text", "reference"):
                ref = value[2]
        refs.append(str(ref))
        for name, value in fields.items():
            net = _pad_net(value) if name.startswith("pad ") else None
            if net and str(net[-1]) and str(value[1]):
                nets.setdefault(str(net[-1]), []).append((str(ref), str(value[1])))
    return interchange.Netlist(refs, sorted(nets.items()))


def readback(before: str, after: str, allowed: set[str], stage: str,
             schematic: interchange.Netlist | None = None) -> GateResult:
    """`allowed`: uuids (or board-level keys) the edit may modify, delete or create.

    Every other item must come back unchanged in every field; `schematic`, if given, must
    still match the saved board's pad-to-net mapping.
    """
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {', '.join(STAGES)}")
    gate = GateResult(f"READBACK-{stage.upper()}", f"{stage} result read back natively: untouched items unchanged")
    gate.numbers["stage"] = stage
    unsupported: list[Finding] = []
    old = _items(parse(before), "before", unsupported)
    new = _items(parse(after), "after", unsupported)
    for finding in unsupported:
        gate.add(finding)
    compared = 0
    for key in sorted(old.keys() | new.keys()):
        if key in allowed:
            continue
        compared += 1
        if key not in new:
            gate.add(Finding(old[key][0], (key,), "removed outside the allowed set"))
            continue
        if key not in old:
            gate.add(Finding(new[key][0], (key,), "added outside the allowed set"))
            continue
        kind, a = old[key]
        b = new[key][1]
        if new[key][0] != kind:
            gate.add(Finding(kind, (key, "kind"), f"kind: {kind} -> {new[key][0]}"))
            continue
        for name in sorted(a.keys() | b.keys()):
            if a.get(name) == b.get(name):
                continue
            if name.startswith("pad ") and _pad_net(a.get(name, ())) != _pad_net(b.get(name, ())):
                was, now = _pad_net(a.get(name, ())), _pad_net(b.get(name, ()))
                gate.add(Finding(kind, (key, f"{name} net"), f"{name} net: {_short(was)} -> {_short(now)}"))
            else:
                gate.add(Finding(kind, (key, name), f"{name}: {_short(a.get(name))} -> {_short(b.get(name))}"))
    if schematic is not None:
        parity = interchange.parity(_netlist(new), schematic)
        for finding in parity.findings:
            gate.add(Finding("schematic", finding.objects, finding.message))
    gate.numbers.update(compared=compared, allowed=len(allowed), unsupported=len(unsupported))
    return gate.close()
