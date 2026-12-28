"""Check static firmware declarations, never execute code supplied by a design."""

from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from easyeda_conv.board_reader import Board
from .drawing import _project
from .model import Finding, GateResult, not_run
from easyeda_conv.schematic_reader import Schematic
from easyeda_conv.xml_load import Export, read_bytes

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
# Preserve quoted strings so embedded comment delimiters cannot hide a directive.
_TOKEN = re.compile(r"""\/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|/\*|["']""", re.S)


def _need(condition, message):
    if not condition:
        raise ValueError(message)


def _object(pairs):
    result = {}
    for key, value in pairs:
        _need(key not in result, f"duplicate JSON field {key}")
        result[key] = value
    return result


def _fields(obj, required, optional=()):
    _need(isinstance(obj, dict) and set(required) <= obj.keys() <= set(required) | set(optional),
          f"expected fields {', '.join(required)}; optional: {', '.join(optional)}")


def _checked_file(root, name, digest, *, header):
    path = Path(name)
    suffixes = (".h", ".hpp") if header else (".c", ".h", ".cpp", ".hpp", ".txt")
    _need(path.suffix in suffixes and not path.anchor and "\\" not in name and ":" not in name
          and path.as_posix() == name and ".." not in path.parts, "expected a project-relative source path")
    file = (root / path).resolve()
    _need(file.is_relative_to(root) and file == root / path and file.is_file(),
          f"missing or indirect project file: {name}")
    data = read_bytes(file, 1024 * 1024)
    _need(data.strip() and b"\0" not in data and sha256(data).hexdigest() == digest,
          f"missing or stale source SHA-256: {name}")
    return data.decode("utf-8-sig")


def _strip(match):
    text = match[0]
    _need(text not in ('"', "'", "/*"), "unterminated quoted token or comment")
    return " " if text.startswith("/") else text


def _declarations(text, path, definitions, includes, uses=None):
    """Top-level object macros only, optionally inside a whole-file guard."""
    _need(not any(x in text for x in ("\\\n", "\\\r", "??", "%:")), "unsupported preprocessing syntax")
    text = _TOKEN.sub(_strip, text)
    lines = [line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.strip()]
    _need(lines, f"empty header: {path}")
    guard = re.fullmatch(r"#\s*ifndef\s+(\w+)", lines[0])
    if guard:
        _need(len(lines) >= 3 and re.fullmatch(r"#\s*define\s+" + guard[1], lines[1])
              and re.fullmatch(r"#\s*endif", lines[-1]), f"invalid header guard: {path}")
        lines = lines[2:-1]
    depth = 0
    observed = defaultdict(set)
    for line in lines:
        match = re.match(r"#\s*(\w+)\b(.*)", line)
        if not match:
            if uses and not depth:
                # A reference in a comment, string, disabled branch, or before
                # the declaring header was included is not evidence of use.
                for token in _IDENTIFIER.findall(_TOKEN.sub(" ", line)):
                    if uses.get(token) == path:
                        observed[token].update(includes[path])
            continue
        op, arg = match[1], match[2].strip()
        if op in ("if", "ifdef", "ifndef"):
            depth += 1
        elif op in ("else", "elif", "endif"):
            _need(depth > 0, f"unbalanced header: {path}")
            depth -= op == "endif"
        elif op in ("define", "undef"):
            name = _IDENTIFIER.match(arg)
            _need(name, f"malformed directive in {path}")
            value = arg[name.end():]
            # Conditional, undefined, function-like or duplicate macros are
            # ambiguous even if one branch supplies the expected literal.
            simple = op == "define" and not depth and value[:1].isspace()
            definitions[name[0]].append((path, value.strip() if simple else None))
        elif op == "include" and not depth and re.fullmatch(r'"[^"]+"', arg):
            includes[path].add((Path(path).parent / arg[1:-1]).as_posix())
    _need(not depth, f"unterminated conditional in {path}")
    return observed


def _macro(name, definitions):
    _need(isinstance(name, str) and _IDENTIFIER.fullmatch(name), "invalid macro name")
    found = definitions.get(name, [])
    _need(len(found) == 1 and found[0][1], f"missing or ambiguous unconditional macro {name}")
    path, token = found[0]
    if token.startswith("(") and token.endswith(")"):
        token = token[1:-1].strip()
    return path, token


def _joined(net):
    """Require one declared drawing tree per local net, not two matching labels.

    A tap is a reference to one bus within *this* net, not electrical proof
    of the bus. SCH-WIRE-FORM separately reports unlisted/unsupported taps.
    """
    links = defaultdict(set)
    for wire in net.wires:
        here = ("wire", wire.index)
        for end in wire.ends:
            if end.kind == "Pin":
                other = ("pin", end.obj, end.sub)
            elif end.kind == "Wire":
                other = ("wire", end.obj)
            elif end.kind == "Bus":
                other = ("bus", end.bus)
            else:
                return False
            links[here].add(other)
            links[other].add(here)
    if not links:
        return False
    todo = [next(iter(links))]
    while todo:
        todo.extend(links.pop(todo.pop(), ()))
    return not links


def _graph(sch: Schematic, export: Export):
    # Validate explicit BlockId and unique child PadId links. Never unite nets
    # by a similar name or because they happen to tap the same bus.
    _project(export)
    _need(not sch.stats["ambiguous_records"] and not sch.stats["parts_without_symbol"],
          "ambiguous schematic records or missing symbols")
    parent = {net.name: net.name for net in sch.nets}

    def root(net):
        while parent[net] != net:
            parent[net] = parent[parent[net]]
            net = parent[net]
        return net

    listed = Counter((pid, index, n.name) for n in sch.nets for pid, index in n.pins)
    assigned = Counter((p.id, i.index, i.net) for p in sch.parts.values() for i in p.pins if i.net)
    _need(listed == assigned, "net membership and placed pins disagree")
    incidence = {(str(e.obj), e.sub, n.name) for n in sch.nets for wire in n.wires
                 for e in wire.ends if e.kind == "Pin"}
    _need(incidence <= set(assigned), "wire targets an unassigned or different net")
    joins = 0
    for part in sch.parts.values():
        if part.hierarchy == "block":
            for pin in part.pins:
                _need(pin.pad in sch.parts, f"unknown hierarchy connector: {pin.label}")
                other = sch.parts[pin.pad].pins[0]
                _need(pin.net and other.net and pin.name and pin.name == other.name,
                      f"unresolved or mismatched hierarchy pin: {pin.label}")
                parent[root(pin.net)] = root(other.net)
                joins += 1

    unattached = {root(net.name) for net in sch.nets if not _joined(net)}
    pins, members, terminals = {}, defaultdict(dict), set()
    for part in sch.parts.values():
        for pin in part.pins:
            key = f"{part.refdes}.{pin.number}"
            if not part.port and not part.hierarchy:
                _need(part.refdes != "?" and pin.number and key not in terminals,
                      f"missing or ambiguous physical terminal {key}")
                terminals.add(key)
                if part.pattern:
                    pattern = sch.patterns.get(part.pattern)
                    _need(pattern and pattern[1].get(pin.pad) == pin.number,
                          f"{key}: ambiguous or inconsistent symbol-to-footprint binding")
            if not pin.net:
                continue
            group = root(pin.net)
            if pin.not_connected or (part.id, pin.index, pin.net) not in incidence:
                unattached.add(group)
            if part.port or part.hierarchy:
                continue
            pins[key] = pin, group
            members[group][key] = pin.name
    return pins, members, unattached, joins


def _board_groups(board: Board | None):
    pads, members = {}, defaultdict(set)
    if board:
        _need(len({ref for ref, _ in board.parts}) == len(board.parts), "duplicate PCB reference")
        for pad in board.pads:
            if pad.via or pad.copper:
                continue
            key = f"{pad.owner}.{pad.number}"
            _need(key not in pads, f"ambiguous board pad {key}")
            pads[key] = pad.net
            if pad.net:
                members[pad.net].add(key)
    return pads, members


def _check(data, root, sch, export, board, gate):
    _fields(data, ("schema", "schematic_sha256", "headers", "sources", "uses", "coverage", "pins"),
            ("board_sha256",))
    _need(data["schema"] == "makepcb.pin-contract.v1", "unsupported pin contract schema")
    _need(data["schematic_sha256"] == sch.source_sha256 == export.sha256, "stale schematic SHA-256")
    _need((board is None and "board_sha256" not in data) or
          (board is not None and data.get("board_sha256") == board.source_sha256),
          "missing board or stale board SHA-256")
    headers, sources, uses = data["headers"], data["sources"], data["uses"]
    _need(isinstance(headers, dict) and headers and isinstance(sources, dict)
          and not headers.keys() & sources.keys() and len(headers) + len(sources) <= 64,
          "expected 1–64 distinct pinned headers and sources")
    _need(isinstance(uses, dict) and uses and all(
        isinstance(path, str) and path in sources and path.endswith((".c", ".cpp"))
        for path in uses.values()), "expected at least one explicitly pinned C source use")
    definitions, includes = defaultdict(list), defaultdict(set)
    for name, digest in headers.items():
        text = _checked_file(root, name, digest, header=True)
        _declarations(text, name, definitions, includes)
    observed = {}
    for name, digest in sources.items():
        text = _checked_file(root, name, digest, header=False)
        if name in uses.values():
            observed.update(_declarations(text, name, definitions, includes, uses))
    gate.numbers.update(headers=headers, sources=sources)
    pins, members, unattached, joins = _graph(sch, export)
    pads, copper = _board_groups(board)
    expected = set()
    _need(isinstance(data["coverage"], dict) and data["coverage"], "missing coverage")
    for ref, gpios in data["coverage"].items():
        _need(ref and isinstance(gpios, list) and gpios and
              all(type(i) is int and i >= 0 for i in gpios) and len(gpios) == len(set(gpios)),
              "coverage must list distinct GPIO integers per controller")
        expected.update((ref, i) for i in gpios)
    rows = data["pins"]
    _need(isinstance(rows, list) and len(rows) == len(expected), "missing or extra pin rows")
    seen, macros, aliases, checked = set(), set(), set(), []
    for row in rows:
        _fields(row, ("pin", "gpio", "net", "peers"), ("macro", "aliases", "pad_only"))
        key, gpio, peers = row["pin"], row["gpio"], row["peers"]
        _need(isinstance(key, str) and key in pins, f"unknown or disconnected pin: {key}")
        pin, group = pins[key]
        ref = pin.part.refdes
        _need(type(gpio) is int and (ref, gpio) in expected and (ref, gpio) not in seen,
              f"{key}: duplicate or unexpected GPIO")
        seen.add((ref, gpio))
        _need(re.fullmatch(r"(?:GPIO|IO|GP)" + str(gpio), pin.name.split("/")[0]),
              f"{key}: GPIO{gpio} does not match symbol pin {pin.name}")
        _need(pin.net == row["net"] and group not in unattached, f"{key}: net mismatch or unwired terminal")
        actual = {k: v for k, v in members[group].items() if k != key}
        _need(peers and peers == actual, f"{key}: physical peers or pin names changed")
        if board is not None:
            _need(pads.get(key) and copper[pads[key]] == members[group].keys(),
                  f"{key}: board pad group differs from the schematic")
        if "pad_only" in row:
            _need(row["pad_only"] is True and "macro" not in row and "aliases" not in row,
                  f"{key}: pad_only cannot claim firmware evidence")
        else:
            macro = row.get("macro")
            owner, token = _macro(macro, definitions)
            _need(owner in headers and macro not in macros and token == str(gpio),
                  f"{key}: duplicated macro or {macro} is not decimal GPIO {gpio}")
            macros.add(macro)
            names = row.get("aliases", [])
            _need(isinstance(names, list), f"{key}: aliases must be a list")
            for alias in names:
                header, value = _macro(alias, definitions)
                _need(header in headers and alias not in aliases and value == macro and
                      (owner == header or owner in includes[header]), f"{key}: unresolved alias {alias}")
                aliases.add(alias)
        checked.append(row)
    _need(seen == expected and macros and not macros & aliases, "partial coverage or no distinct firmware pins")
    for token in uses:
        owner, _ = _macro(token, definitions)
        _need(token in (macros | aliases) and owner in observed.get(token, ()),
              f"{token}: missing direct include or unconditional C source reference")
    bound = sum(bool(pins[row["pin"]][0].part.pattern) for row in checked)
    gate.numbers.update(source_references=uses, controllers=len(data["coverage"]), gpios=len(checked),
                        hierarchy_links=joins, schematic_footprint_bindings=bound,
                        macros=len(macros), aliases=len(aliases), pad_only=len(checked) - len(macros),
                        board_groups=len(checked) if board else 0, verified_rows=checked)


def check_pins(contract: Path, sch: Schematic, export: Export, board: Board | None = None):
    gate = GateResult("FW-PINS", "pinned firmware GPIO declarations match the declared schematic peers")
    gate.note = ("Static declarations only. Does not attest preprocessing, compiled code, bus "
                 "continuity, pin direction or hardware behaviour.")
    gate.numbers.update(schematic_sha256=export.sha256, board_sha256=board.source_sha256 if board else None)
    try:
        raw = read_bytes(contract, 1024 * 1024)
        gate.numbers["contract_sha256"] = sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        _check(data, contract.resolve().parent, sch, export, board, gate)
    except (ValueError, OSError, RuntimeError) as exc:
        gate.add(Finding("firmware", (), f"cannot attest pin contract: {exc}"))
    return [gate.close(), not_run("FW-HIL", "firmware and hardware in operation",
                                  "independent on-target evidence required; not inferred from pin declarations")]
