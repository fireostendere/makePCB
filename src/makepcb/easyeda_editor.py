"""EasyEDA Pro 4 driven from its command line in a hidden window. The user's own windows are not touched."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import easyeda_pro

PIECE = 900_000  # letters of base64 in one call


def _windows(path: Path) -> str:
    if os.name == "nt":
        return str(path.resolve())
    return subprocess.run(["wslpath", "-w", str(path.resolve())], capture_output=True, text=True, check=True).stdout.strip()


def _workplace() -> Path:
    """A new directory in the Windows user's temporary files. The editor's process keeps projects it has closed open
    until it quits itself, so what cannot be deleted at the end must not lie beside the user's files."""
    if os.name == "nt":
        return Path(tempfile.mkdtemp(prefix="makepcb-"))
    said = subprocess.run(["cmd.exe", "/c", "echo %TEMP%"], capture_output=True, text=True, cwd="/mnt/c", check=True).stdout
    where = subprocess.run(["wslpath", "-u", said.strip()], capture_output=True, text=True, check=True).stdout.strip()
    return Path(tempfile.mkdtemp(prefix="makepcb-", dir=where))


class Session:
    """One hidden window, closed on the way out."""

    def __init__(self, editor: str, work: Path, project: Path | None = None) -> None:
        self.editor, self.work, self.project, self.id = editor, work, project, ""

    def cli(self, *args: str, timeout: float = 60) -> dict[str, Any]:
        done = subprocess.run([self.editor, *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                              cwd=self.work)
        text = done.stdout.decode("utf-8", "replace")
        try:
            answer = json.loads(text[text.index('{"ok"'):])
        except ValueError:
            raise ValueError(f"EasyEDA did not answer: {(text + done.stderr.decode('utf-8', 'replace'))[-400:]}") from None
        if not answer.get("ok"):
            raise ValueError(f"EasyEDA refused {args[0]}: {json.dumps(answer, ensure_ascii=False)[:600]}")
        return answer

    def __enter__(self) -> Session:
        where = ["--path", _windows(self.project)] if self.project else []
        self.id = self.cli("open", *where, "--headless", "true")["value"]["sessionId"]
        try:
            for _ in range(20):
                time.sleep(1)
                if not self.project or self.js("return await eda.dmt_Project.getCurrentProjectInfo() ?? null"):
                    return self
            raise ValueError("EasyEDA did not load the project")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_: object) -> None:
        self.cli("session", "close", "--session", self.id, "--destroy", "true")

    def js(self, code: str, seconds: int = 60) -> Any:
        script = self.work / f"{secrets.token_hex(6)}.js"
        script.write_text(code, encoding="utf-8")
        try:
            return self.cli("invoke", "--session", self.id, "--code-file", _windows(script), "--timeout", str(seconds * 1000),
                            timeout=seconds + 20).get("value")
        finally:
            script.unlink(missing_ok=True)

    def first(self, listing: str) -> str:
        """Id of the project's first document of a kind; the list fills some seconds after the project shows."""
        for _ in range(20):
            if found := self.js(f"return (await eda.{listing}())?.[0]?.uuid ?? null"):
                return str(found)
            time.sleep(1)
        raise ValueError(f"EasyEDA lists no documents by {listing}")

    def open(self, document: str) -> None:
        for _ in range(10):
            if self.js(f"return await eda.dmt_EditorControl.openDocument({json.dumps(document)}) ?? null"):
                self.js(f"return await eda.dmt_EditorControl.waitForDocumentReady({json.dumps(document)}) ?? null")
                return
            time.sleep(1)
        raise ValueError("EasyEDA did not open the document")


def _errors(tree: list[dict[str, Any]] | None, path: str = "") -> Counter[str]:
    """The editor's DRC tree as counts by heading."""
    found: Counter[str] = Counter()
    for node in tree or []:
        name = str(node.get("name") or node.get("title") or node.get("errorType") or "")
        found += _errors(node["list"], f"{path}{name}: ") if node.get("list") else Counter([path + name])
    return found


def _open_pads(tree: list[dict[str, Any]] | None) -> list[tuple[str, str, tuple[float, float]]]:
    """The pads the editor's DRC calls unconnected: part, number, place in mm. The editor counts in 10 mil here."""
    found = []
    for node in tree or []:
        found += _open_pads(node.get("list"))
        spot = ((node.get("explanation") or {}).get("errData") or {}).get("position")
        named = re.fullmatch(r"\(.*\): (.+)_([^_]*)", str((node.get("obj1") or {}).get("suffix"))) if spot else None
        if named and node.get("errorType") == "Connection Error":
            found.append((named[1], named[2], (spot["x"] * 0.254, spot["y"] * 0.254)))
    return found


POUR = """for (const p of await eda.pcb_PrimitivePour.getAll()) if (p.getState_Layer() == %d) await p.rebuildCopperRegion();
return 1"""
CLASSES = """const have = new Set((await eda.pcb_Drc.getAllNetClasses()).map(c => c.name)), wanted = %s;
for (const [name, nets] of Object.entries(wanted))
  if (!have.has(name) && !await eda.pcb_Drc.createNetClass(name, nets, null)) return name;
const rules = await eda.pcb_Drc.getNetRules();
for (const c of rules) if (c.type == 'netClass' && c.name in wanted) { c.Track = c.name; for (const n of c.sub) n.Track = c.name }
return await eda.pcb_Drc.overwriteNetRules(rules) ? null : 'their track rules'"""


def _bare_pours(project: Path) -> tuple[list[str], int]:
    """The pours the saved project holds no copper for, by net and layer, and how many pours it has."""
    bare, n = [], 0
    for _, records in easyeda_pro.load(project).records.values():
        filled = {json.loads(ident)[1] for (kind, ident), (_, fields) in records.items() if kind == "POURED" and fields["pourFill"]}
        for (kind, ident), (_, fields) in records.items():
            if kind == "POUR":
                n += 1
                bare += [] if ident in filled else [f"{fields['netName']} on layer {fields['layerId']}"]
    return sorted(bare), n


def finish(editor: str, archive: Path, title: str, classes: dict[str, list[str]],
           pins: dict[str, str]) -> tuple[Path, dict[str, Any]]:
    """Import `archive`, set the net classes, pour, run DRC, save. Returns the project's file, beside `archive`, and
    what the editor says of it. Raises ValueError when its own netlist is not `pins`."""
    work = _workplace()
    try:
        with Session(editor, work) as s:
            time.sleep(2)
            data = base64.b64encode(archive.read_bytes()).decode()
            s.js("globalThis.makepcb = ''; return 1")
            for i in range(0, len(data), PIECE):
                s.js(f"globalThis.makepcb += '{data[i:i + PIECE]}'; return 1")
            place = {"operation": "Offline Client Local Path", "folderPath": _windows(work), "fileFormat": "eprj2"}
            s.js("const raw = atob(globalThis.makepcb), u = new Uint8Array(raw.length);"
                 "for (let i = 0; i < raw.length; i++) u[i] = raw.charCodeAt(i);"
                 f"return await eda.sys_FileManager.importProjectByProjectFile(new File([u], {json.dumps(title + '.epro2')}),"
                 f" 'EasyEDA Pro', undefined, {json.dumps(place)}) ?? null", 100)
        made = sorted(work.rglob("*.eprj2"))
        if len(made) != 1:
            raise ValueError(f"EasyEDA made {len(made)} projects out of the import")
        before = None
        for _ in range(3):  # a busy machine: the board may not be there yet when the pour is asked for, and nothing says so
            with Session(editor, work, made[0]) as s:
                board = s.first("dmt_Pcb.getAllPcbsInfo")
                s.open(board)
                if classes and (wrong := s.js(f"{CLASSES % json.dumps(classes, ensure_ascii=False)}")):
                    raise ValueError(f"EasyEDA did not take the net class {wrong}")
                # layer by layer: poured in one go, the DRC of the same session calls joined copper broken
                # and twice: a pour that lies inside one not yet poured gets no spokes to its through-hole pads
                layers = s.js("return [...new Set((await eda.pcb_PrimitivePour.getAll()).map(p => p.getState_Layer()))]")
                for layer in layers * 2:
                    s.js(POUR % layer, 300)
                    s.js("return (await eda.pcb_Drc.check(true, false, true)).length", 300)
                if not s.js(f"return await eda.pcb_Document.save({json.dumps(board)})", 120):
                    raise ValueError("EasyEDA did not save the board")
                time.sleep(2)
            bare, pours = _bare_pours(made[0])
            if not bare or bare == before and len(bare) < pours:  # some have no room for copper
                break
            before = bare
        with Session(editor, work, made[0]) as s:  # as a user opens it
            s.open(board)
            tree = s.js("return await eda.pcb_Drc.check(true, false, true)", 300)
            errors = _errors(tree)
            page = s.first("dmt_Schematic.getAllSchematicPagesInfo")
            s.open(page)
            time.sleep(3)
            raw = s.js("return await eda.sch_Netlist.getNetlist('EasyEDA')", 120)
        found = _netlist(json.loads(raw) if isinstance(raw, str) else raw)
        odd = [(k, pins.get(k), found.get(k)) for k in sorted(pins.keys() | found.keys()) if pins.get(k) != found.get(k)]
        # the editor names a net after a pin that is alone on it
        odd = [o for o in odd if not (o[1] is None and list(found.values()).count(o[2] or "") == 1)]
        if odd:
            raise ValueError(f"EasyEDA's own netlist differs on {len(odd)} pins (pin: source, EasyEDA): "
                             + "; ".join(f"{k}: {a!r}, {b!r}" for k, a, b in odd[:8]))
        final = archive.with_name(f".{secrets.token_hex(6)}.eprj2")
        shutil.copyfile(made[0], final)
        return final, {"open_pads": _open_pads(tree), "netlist_pins": len(found), "drc_errors": sum(errors.values()),
                       "drc": dict(errors.most_common(12)),
                       "pours_without_copper": bare,
                       "open_nets": sorted({k.split(": ")[1] for k in errors if k.startswith("Connection Error: ")})}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _netlist(raw: dict[str, Any]) -> dict[str, str]:
    found = {}
    for part in raw.get("components", raw).values():
        for number, pin in (part.get("pinInfoMap") or part.get("pins") or {}).items():
            net = pin.get("net") if isinstance(pin, dict) else pin
            if net:
                found[f"{part.get('props', {}).get('Designator')}.{pin.get('number', number) if isinstance(pin, dict) else number}"] = net
    return found
