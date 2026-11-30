"""Reference checks on EasyEDA Standard schematic JSON and multi-sheet exports."""

import json

from .model import Finding, GateResult, not_run


def schematic(payload: dict) -> list[GateResult]:
    gate = GateResult("EASYEDA-SCH", "pin-bearing schematic symbols have unique annotated references")
    sheets = payload.get("schematics", [{"dataStr": payload}])
    if not isinstance(sheets, list) or not sheets:
        raise ValueError("expected at least one EasyEDA schematic sheet")
    seen = {}
    count = 0
    for index, sheet in enumerate(sheets, 1):
        if not isinstance(sheet, dict):
            raise ValueError("expected EasyEDA sheet object")
        data = sheet.get("dataStr")
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict) or not isinstance(data.get("shape"), list):
            raise ValueError("missing EasyEDA schematic shape array")
        where = sheet.get("title") or f"sheet {index}"
        for shape in data["shape"]:
            if not isinstance(shape, str):
                raise ValueError("invalid EasyEDA shape record")
            if not shape.startswith("LIB~"):
                continue
            records = shape.split("#@$")[1:]
            if not any(row.startswith("P~") for row in records):
                continue
            count += 1
            fields = next((row.split("~") for row in records if row.startswith("T~P~")), [])
            ref = fields[12].strip() if len(fields) > 12 else ""
            if not ref or ref.endswith("?"):
                gate.add(Finding(where, (ref or "unnamed symbol",), "unannotated component"))
            elif ref in seen:
                gate.add(Finding(where, (ref,), f"reference already used on {seen[ref]}"))
            else:
                seen[ref] = where
    gate.numbers.update(sheets=len(sheets), symbols=count)
    return [gate.close(), not_run("EASYEDA-ERC", "native electrical rule check",
                                  "exported schematic contains no native ERC result")]
