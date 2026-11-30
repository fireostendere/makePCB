# makePCB

Quality gates for PCB designs, separate from any CAD driver.

A blocking gate looks for what can stop the circuit or the board from working or being
made; its finding is a FAIL. A remarking gate looks at how the drawing reads; its finding
is a REMARK, counted but never a reason to stop.

The harness accepts DipTrace XML, native KiCad projects, imported boards and portable netlists.
Use it from the CLI, the Python API or an MCP host.

```
uv run makepcb <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>]
               [--schematic <file.dchxml>] [--json] [--offline]
uv run pytest
```

Every gate, its limit and the source of that limit: [docs/QUALITY_GATES.md](docs/QUALITY_GATES.md).

## Run checks from any CAD or MCP host

Install Python 3.11+ and clone the integration branch. The core CLI has no runtime dependencies.

```sh
git clone -b astra https://github.com/fireostendere/makePCB.git
cd makePCB
uv sync --extra mcp
uv run --extra mcp makepcb-mcp
```

| Input | Checks | Requirements |
|---|---|---|
| DipTrace schematic or board XML | Existing schematic or board gates, rules and native evidence | Python |
| KiCad `.kicad_sch` or `.kicad_pcb` | KiCad error-level ERC or DRC on the project | `kicad-cli` on PATH, tested with 9.0.2 |
| Altium Designer `.PcbDoc`, EasyEDA Standard board JSON, EasyEDA Pro board archive | Import into a temporary KiCad project and run DRC on converted geometry | KiCad CLI and Python with matching `pcbnew` bindings |
| KiCad XML netlist, Protel/Altium text netlist, PADS ASCII netlist | Duplicate references, unknown components, conflicting pin assignments, optional reference connectivity comparison | Python |
| Other CAD drivers and remote MCP tools | The same connectivity checks on inline JSON, or custom gates via an installed Python adapter | Python |

```sh
makepcb controller.kicad_pcb --json
makepcb controller.PcbDoc --json
makepcb --adapter board-import easyeda-pro-project.zip --json
makepcb board.net --schematic reference.xml --offline --json
```

Run these commands inside the installed environment, or prefix each with `uv run`. Keep KiCad project settings and hierarchical sheets alongside native input files. For board imports set `MAKEPCB_KICAD_PYTHON` to the absolute path to KiCad's Python executable if its bindings are outside the active Python or the system Python on Linux. Additional PCB formats depend on the importers in that KiCad installation. Use `--adapter board-import` to select the importer explicitly.

KiCad XML netlists can be produced with `kicad-cli sch export netlist --format kicadxml -o reference.xml controller.kicad_sch`. In EasyEDA Standard select **File → Export NetList → Protel/Altium for PCB**. Altium schematics can supply a Protel-format netlist. Netlist checks cover exported components and pin connectivity. Pins absent from the export, placement, copper, values and original CAD rules are outside that check. Net names may change between designs if the connected groups of pins stay the same. Imported boards and netlists report `CAD-NATIVE: NOT_RUN`. Strict mode blocks on this, while `--offline` allows a partial verdict. DipTrace-specific options stay available for DipTrace inputs.

### MCP configuration

Add the server alongside your CAD server in a stdio-capable host. Replace the directory with the absolute checkout path.

```json
{
  "mcpServers": {
    "makepcb": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/makePCB", "--extra", "mcp", "makepcb-mcp"]
    }
  }
}
```

The host can call `check_design` with a path visible to the makePCB process. When CAD runs elsewhere, pass the CAD tool's output to `check_netlist` as its `design` argument. The optional `reference` uses the same schema. Both tools return the CLI JSON report, including individual findings and skipped checks.

```json
{
  "schema": "makepcb.netlist.v1",
  "components": ["J1", "R1"],
  "nets": [{"name": "VIN", "pins": [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "2"}]}]
}
```

### Add a CAD adapter

An installed Python distribution can expose a callable in its `pyproject.toml`:

```toml
[project.entry-points."makepcb.adapters"]
mycad = "mycad.adapter:run"
```

Implement `run(path: Path, *, native: Path | None, rules: Path | None, schematic: Path | None) -> list[GateResult]`. Return a nonempty list of closed `makepcb.GateResult` objects and mark unavailable checks `NOT_RUN`. Install the distribution in the harness environment and select it through `makepcb --adapter mycad design.file` or the MCP tool's `adapter` argument. The adapter can reuse its CAD driver's reader and return findings in the same report format.
