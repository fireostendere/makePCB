"""Static evidence: a macro, a reviewed pin and the entire peer set must agree."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from makepcb import handoff, main, run_gates
from makepcb.synthetic import base_board, board_schematic, complete_schematic


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def fixture(tmp_path, board=False):
    if board:
        s = board_schematic()
        s.wire("SIG", [(25.08, 0), (34.92, 0)], ("Pin", 1, 1), ("Pin", 2, 0))
    else:
        s = complete_schematic()
    source = tmp_path / "design.dchxml"
    source.write_bytes(s.xml().replace(b"<Name>2</Name>", b"<Name>GPIO7/ADC1</Name>", 1))
    (tmp_path / "pins.h").write_text(
        "#ifndef PINS_H\n#define PINS_H\n#define LINK_PIN (7) /* package pin 2 */\n#endif\n")
    (tmp_path / "driver.h").write_text(
        '#pragma once\n#include "pins.h"\n#define DRIVER_PIN LINK_PIN\n')
    (tmp_path / "main.c").write_text('#include "driver.h"\nint pin = DRIVER_PIN;\n')
    data = {
        "schema": "makepcb.pin-contract.v1", "schematic_sha256": digest(source),
        "headers": {name: digest(tmp_path / name) for name in ("pins.h", "driver.h")},
        "sources": {"main.c": digest(tmp_path / "main.c")}, "uses": {"DRIVER_PIN": "main.c"},
        "coverage": {"R1": [7]},
        "pins": [{"pin": "R1.2", "gpio": 7, "macro": "LINK_PIN", "aliases": ["DRIVER_PIN"],
                  "net": "SIG" if board else "MID", "peers": {"R2.1": "1"}}],
    }
    if board:
        data["board_sha256"] = digest(base_board().write(tmp_path, "pcb.dipxml"))
    return source, data


def save(source, data):
    out = source.with_name("contract.json")
    out.write_text(json.dumps(data))
    return out


def check(source, data, board=None):
    result = run_gates(board or source, schematic=source if board else None,
                       pin_contract=save(source, data))
    assert result[0].id == "FW-PINS" and result[0].blocks
    assert result[1].id == "FW-HIL" and result[1].status == "NOT_RUN"
    return result[0]


def test_real_entrypoint_positive_negative_and_hil(tmp_path):
    source, data = fixture(tmp_path)
    contract = save(source, data)
    args = [sys.executable, "-m", "makepcb", str(source), "--pin-contract", str(contract),
            "--preserve-drawing", str(source), "--json"]

    def run(rc, *options):
        proc = subprocess.run([*args, *options], text=True, capture_output=True, timeout=20)
        assert proc.returncode == rc, proc.stderr or proc.stdout[:1000]
        payload = json.loads(proc.stdout)
        assert "FW-HIL" in payload["not_run"]
        return {g["id"]: g for g in payload["gates"]}

    gates = run(0, "--offline")
    assert gates["SCH-DRAWING"]["status"] == gates["FW-PINS"]["status"] == "PASS"
    numbers = gates["FW-PINS"]["numbers"]
    assert numbers["verified_rows"] == data["pins"]
    assert numbers["macros"] == numbers["aliases"] == 1 and numbers["board_groups"] == 0
    assert numbers["contract_sha256"] == digest(contract)
    assert run(1)["FW-HIL"]["status"] == "NOT_RUN"
    # Even *re-pinning* a header with the pad number in place of the GPIO must fail.
    header = tmp_path / "pins.h"
    header.write_text("#define LINK_PIN 2\n")
    data["headers"]["pins.h"] = digest(header)
    save(source, data)
    assert run(1, "--offline")["FW-PINS"]["status"] == "FAIL"


@pytest.mark.parametrize("body", [
    "/* #define LINK_PIN 7 */", "// #define LINK_PIN 7",
    '#define LOOKALIKE "#define LINK_PIN 7"',
    "#if 0\n#define LINK_PIN 7\n#endif",
    "#ifndef LINK_PIN\n#define LINK_PIN 7\n#endif",
    "#define LINK_PIN 7\n#undef LINK_PIN",
    "#define LINK_PIN 7\n#define LINK_PIN 8",
    "#define LINK_PIN 7\n#if OTHER\n#define LINK_PIN 9\n#endif",
    "#define LINK_PIN(x) 7", "#define LINK_PIN 07", "#define LINK_PIN 7 + 0",
    "#define LINK_PIN 7 /*", "#define LINK_PIN \\\n7",
])
def test_ambiguous_header_never_supplies_a_pin(tmp_path, body):
    source, data = fixture(tmp_path)
    header = tmp_path / "pins.h"
    header.write_text(body + "\n")
    data["headers"]["pins.h"] = digest(header)
    assert check(source, data).status == "FAIL"


@pytest.mark.parametrize("body", [
    '#include "pins.h"\n#define DRIVER_PIN 7',
    '#include "wrong.h"\n#define DRIVER_PIN LINK_PIN',
    '#if 0\n#include "pins.h"\n#endif\n#define DRIVER_PIN LINK_PIN',
])
def test_alias_must_reference_the_actual_header_and_pin(tmp_path, body):
    source, data = fixture(tmp_path)
    driver = tmp_path / "driver.h"
    driver.write_text(body)
    data["headers"]["driver.h"] = digest(driver)
    assert check(source, data).status == "FAIL"


@pytest.mark.parametrize("mutation", [
    "pins.h", "main.c", "design.dchxml", "missing", "symlink", "outside", "no_headers",
    "duplicate_row", "missing_row", "partial", "wrong_gpio", "bool", "unmapped",
    "empty_peers", "wrong_label", "extra_peer", "wrong_net", "unknown_key", "pad_only",
])
def test_stale_or_partial_contract(tmp_path, mutation):
    source, data = fixture(tmp_path)
    row = data["pins"][0]
    if mutation in ("pins.h", "main.c", "design.dchxml"):
        path = tmp_path / mutation
        path.write_bytes(path.read_bytes() + b"\n")
    elif mutation == "missing":
        (tmp_path / "main.c").unlink()
    elif mutation == "symlink":
        alias = tmp_path / "alias.c"
        try:
            alias.symlink_to(tmp_path / "main.c")
        except OSError:
            pytest.skip("symlinks unavailable")
        data["sources"] = {"alias.c": digest(alias)}
        data["uses"] = {"DRIVER_PIN": "alias.c"}
    elif mutation == "outside":
        data["sources"] = {"../main.c": digest(tmp_path / "main.c")}
        data["uses"] = {"DRIVER_PIN": "../main.c"}
    elif mutation == "no_headers":
        data["headers"] = {}
    elif mutation == "duplicate_row":
        data["pins"].append(row.copy())
    elif mutation == "missing_row":
        data["pins"] = []
    elif mutation == "partial":
        data["coverage"]["R1"].append(8)
    elif mutation == "wrong_gpio":
        row["gpio"] = 2
        data["coverage"] = {"R1": [2]}
    elif mutation == "bool":
        row["gpio"] = True
    elif mutation == "unmapped":
        row["pin"] = "R1.7"
    elif mutation == "empty_peers":
        row["peers"] = {}
    elif mutation == "wrong_label":
        row["peers"] = {"R2.1": "SEL"}
    elif mutation == "extra_peer":
        row["peers"]["R3.2"] = "1"
    elif mutation == "wrong_net":
        row["net"] = "other"
    elif mutation == "unknown_key":
        row["gpioo"] = 7
    elif mutation == "pad_only":
        del row["macro"], row["aliases"]
        row["pad_only"] = True
    assert check(source, data).status == "FAIL"


def test_duplicate_json_key_rejected(tmp_path):
    source, data = fixture(tmp_path)
    path = save(source, data)
    path.write_text(path.read_text().replace('"gpio": 7', '"gpio": 2, "gpio": 7'))
    result = run_gates(source, pin_contract=path)[0]
    assert result.status == "FAIL" and "duplicate" in result.findings[0].message


@pytest.mark.parametrize("damage", ["end", "reverse", "split"])
def test_disconnected_terminal_is_not_a_peer_even_after_rehash(tmp_path, damage):
    source, data = fixture(tmp_path)
    tree = ET.parse(source)
    net = tree.find("Schematic/Nets/Net[@Id='1']")
    if damage == "reverse":
        pins = net.find("Pins")
        pins.remove(pins[0])
    elif damage == "end":
        net.find("Wires/Wire").set("Connected2", "Free")
    else:
        # Both pad references and both net records remain. The line has become two stubs.
        first = net.find("Wires/Wire")
        second = ET.fromstring(ET.tostring(first))
        second.set("Id", "1")
        first.set("Connected2", "Free")
        second.set("Connected1", "Free")
        first.find("Points")[1].set("X", "8")
        second.find("Points")[0].set("X", "12")
        net.find("Wires").append(second)
    tree.write(source, encoding="utf-8")
    data["schematic_sha256"] = digest(source)
    assert check(source, data).status == "FAIL"


def test_child_link_closure_requires_the_exact_terminal(tmp_path):
    source, data = fixture(tmp_path)
    s = complete_schematic()
    block = s.part("B1", "Block", (11.54, 4), ["MID"], value="I/O")
    child = s.part("HC1", "HConn", (2.54, 0), ["LOCAL"], sheet=1, value="X")
    load = s.part("J3", "TwoPin", (15.08, 0), ["LOCAL", None], sheet=1)
    s.wire("MID", [(9, 4), (9, 0)], ("Pin", block, 0), ("Wire", 0, 1))
    s.wire("LOCAL", [(0, 0), (10, 0)], ("Pin", child, 0), ("Pin", load, 0))
    root = ET.fromstring(s.xml().replace(b"<Name>2</Name>", b"<Name>GPIO7</Name>", 1))
    sch = root.find("Schematic")
    sch.find("SheetSettings/Sheets").append(ET.fromstring(
        "<Sheet><Id>1</Id><Name>I/O</Name><Type>Hierarchy Block</Type><BlockId>88</BlockId></Sheet>"))
    sch.find("Components")[block].set("BlockId", "88")
    pin = root.find("Library/Components/Component[@ComponentStyle='Block']/Part/Pins/Pin")
    pin.set("PadId", str(child))
    root.find("Library/Components/Component[@ComponentStyle='HConn']/Part/Pins/Pin/Name").text = "X"
    sch.find("Nets/Net[@Id='3']/Wires/Wire").set("Sheet", "1")
    source.write_bytes(ET.tostring(root))
    data["schematic_sha256"] = digest(source)
    # The root net alone is not the whole connection.
    assert check(source, data).status == "FAIL"
    data["pins"][0]["peers"]["J3.1"] = "1"
    result = check(source, data)
    assert result.status == "PASS" and result.numbers["hierarchy_links"] == 1, result.findings
    pin.set("PadId", str(load))
    source.write_bytes(ET.tostring(root))
    data["schematic_sha256"] = digest(source)
    assert check(source, data).status == "FAIL"


def test_board_stage_checks_real_pad_peers_not_net_names(tmp_path, capsys):
    source, data = fixture(tmp_path, board=True)
    pcb = tmp_path / "pcb.dipxml"
    args = [str(pcb), "--pin-contract", str(save(source, data)), "--offline", "--json"]
    assert main(args) == 2
    assert "--schematic" in capsys.readouterr().err
    args += ["--schematic", str(source)]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)["gates"][0]
    assert result["status"] == "PASS" and result["numbers"]["board_groups"] == 1
    tree = ET.parse(pcb)
    tree.find("Board/Components/Component[@Id='2']/Pads/Pad[@Id='1']").set("NetId", "1")
    tree.write(pcb, encoding="utf-8")
    assert "stale board" in check(source, data, pcb).findings[0].message
    data["board_sha256"] = digest(pcb)
    assert "pad group" in check(source, data, pcb).findings[0].message
    # The contract requiring a board cannot downgrade to a schematic-only check.
    assert check(source, data).status == "FAIL"


def test_handoff_locks_the_contract_itself(tmp_path):
    source, data = fixture(tmp_path)
    path = save(source, data)
    handoff_file = tmp_path / "PCB_BUILD.md"
    text = ("Gate stage: schematic\nInput schematic: design.dchxml\nFirmware pin contract: contract.json\n"
            f"Firmware pin contract SHA-256: `{digest(path)}`\nInput schematic SHA-256: `{digest(source)}`\n"
            "| 1. Review | PENDING |\n")
    handoff_file.write_text(text)
    report = handoff.gate_report(tmp_path, offline=True)
    assert report["status"] == "CONSISTENT"
    assert "FW-HIL" in str(report["pending"])
    handoff_file.write_text(text + "Firmware pin contract: contract.json\n")
    assert handoff.gate_report(tmp_path, offline=True)["status"] == "BLOCKED"
    handoff_file.write_text(text)
    data["pins"][0].pop("aliases")
    save(source, data)
    assert "pin contract SHA stale" in str(handoff.gate_report(tmp_path, offline=True)["blocked"])

@pytest.mark.parametrize("body", [
    '#include "driver.h"\n/* int a = DRIVER_PIN; */',
    '#include "driver.h"\nconst char *demo = "DRIVER_PIN";',
    '#include "driver.h"\n#if 0\nint a = DRIVER_PIN;\n#endif',
    '#include "driver.h"\n#undef DRIVER_PIN\nint a = DRIVER_PIN;',
    '#include "driver.h"\nint a = DRIVER_PIN_MOCK;',
    '#include "mock.h"\nint a = DRIVER_PIN;',
    '#if 0\n#include "driver.h"\n#endif\nint a = DRIVER_PIN;',
    'int a = DRIVER_PIN;\n#include "driver.h"',
])
def test_driver_reference_is_a_real_unconditional_token_in_a_pinned_file(tmp_path, body):
    source, data = fixture(tmp_path)
    driver = tmp_path / "main.c"
    driver.write_text(body + "\n")
    data["sources"][driver.name] = digest(driver)
    assert check(source, data).status == "FAIL"


@pytest.mark.parametrize("key,value", [
    ("uses", {}), ("uses", {"DRIVER_PIN": "not-hashed.c"}), ("headers", []),
    ("sources", {"main.c": ""}), ("pins", [None]), ("pins", [{"pin": ["R1.2"]}]),
    ("coverage", {"R1": [True]}), ("coverage", {"R1": [7, 7]}), ("schema", "other"),
])
def test_malformed_partial_or_untrusted_source_never_passes(tmp_path, key, value):
    source, data = fixture(tmp_path)
    data[key] = value
    assert check(source, data).status == "FAIL"


def test_reject_non_diptrace_input_instead_of_ignoring_contract(tmp_path, capsys):
    source, data = fixture(tmp_path)
    assert main([str(source), "--pin-contract", str(save(source, data)), "--adapter", "netlist"]) == 2
    assert "--pin-contract" in capsys.readouterr().err


def test_pin_number_and_footprint_id_cannot_silently_diverge(tmp_path):
    source, data = fixture(tmp_path)
    source.write_bytes(source.read_bytes().replace(b'PadId="2"', b'PadId="1"', 1))
    data["schematic_sha256"] = digest(source)
    result = check(source, data)
    assert result.status == "FAIL" and "footprint binding" in result.findings[0].message
