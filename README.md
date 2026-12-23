# makePCB

Draw missing schematic wires, route boards and clean up traces. Review the saved design separately.

## Make an edit first

From the checkout, run one of these on a DipTrace board XML in **mm**:

```sh
uv run makepcb-cleanup tests/fixtures/attiny85-arduino-clone-pcb.dipxml --out cleanup.json
uv run --extra route makepcb-route board.dipxml --box 0,0,20,20 --nets SIG --out route.json
```

Each command produces a `makepcb.edits.v1` proposal without changing the source. An empty
`edits` array means no change: do not send it to CAD. The route command lists nets still
open in the window; omit `--nets` to discover disconnected nets using the board rules.
Without `--width` the router uses the largest of the board's one signal width (the rules
file's `signal_width_mm`, else 0.25 mm; PCB-WIDTH), the signal layers’ MinTrace and the
fab trace minimum. Specify a wider trace explicitly for high-current nets.
Cleanup compares nine copper checks on freshly poured revisions. It retries only when
it has removed a suspect edit, at most six times. A rejected remainder is not emitted.
Cleanup also requires a strict decrease in the total number of findings in the nine
before/after rows. Individual rows may worsen; inspect the trade-off. Neither planner
repeats automatically. These counts are diagnostics, **not approval**. No handoff
document, native evidence or full audit is needed to iterate.

Use `--verbose` for local/full search counts and `--power-first` to reserve supply routes.
[Bounded routing and staged board edits](docs/ROUTER.md) covers retry limits,
fine-pitch escape warnings and rerunning only the open nets.

[Inspect the scope of a board edit](docs/IMPACT.md) with `makepcb-impact` before
rerouting. The report can compare pad connectivity and create a cropped copper overlay.
For a constrained change, see [single-lane pair repair](docs/PAIR_REPAIRS.md),
[layer corridors and via windows](docs/ROUTE_GUIDES.md), and
[opt-in redundant copper removal](docs/PRUNE.md).

### Produce an editable DipTrace candidate

Install [DipTrace MCP](https://github.com/fireostendere/mcp_diptrace) with its
`geometry` extra and a version that provides `apply_trace_edits` (tested at
`25daf06`). Put `diptrace-mcp` on PATH, or append `--diptrace-stdio /absolute/path/to/diptrace-mcp`
as the last option. For example:

```sh
uv run --extra mcp makepcb-cleanup tests/fixtures/attiny85-arduino-clone-pcb.dipxml --out cleanup.json --candidate cleaned.dipxml
uv run --extra mcp --extra route makepcb-route board.dipxml --box 0,0,20,20 --out route.json --candidate routed.dipxml
```

`--candidate` applies the whole plan once to a private copy with the source SHA-256.
It checks the commit receipt and re-reads tracks, vias and pad positions before publishing
a **new** file. A refusal leaves the source alone and no candidate; the JSON proposal
can still be inspected. A no-op copies the original byte for byte without calling CAD.
Board and schematic candidates use a temporary MCP workspace and state directory.
They respect `DIPTRACE_MCP_POLICY`; with `read_only`, CAD refuses edits. The destination
filesystem must support hard links. Re-export inch/mil designs in mm. Missing patterns or unsupported
pad shapes stop planning rather than silently routing through a part.

#### Save a large proposal, then apply or resume it

Run the planner **without** `--candidate` so its routing grid is gone before the
writer starts. Use one private checkpoint directory per plan and one writer at a time:

```sh
uv run --extra route makepcb-route board.dipxml --box 0,0,20,20 --out route.json
uv run --extra mcp makepcb-apply board.dipxml --plan route.json --candidate routed.dipxml --checkpoint route-state
```

After an interruption, repeat **only the second command**. Each batch starts a new
DipTrace MCP process with the same policy. The default is 32 ordered edits per
transaction (`--batch-size`) and 300 seconds per process (`--timeout`). For dependent
edits use e.g. `--batch-ends 12,40,51` to commit edits 1–12, 13–40 and 41–51 together
in their respective transactions. The last count must cover the whole plan.
Splitting a plan containing removals or moves requires explicit boundaries. Keep
rip-up and repair together: every batch must independently pass MCP. A missing run,
a via still in use or another refusal stops the writer; it never drops or reorders
edits. Errors use zero-based, end-exclusive ranges and MCP's batch-local index.

Input is a `makepcb.edits.v1` object, not a bare array. For plans made with
`--rules project.json`, pass the same file to `makepcb-apply`, including retries.
New plans pin the source, routing policy, external rules, edits and review by SHA-256.
For older objects without `source_sha256` supply the **original planning digest** via
`--source-sha256`; regenerate if it is unknown. The positional board path wins
over any path in the proposal. Resume binds the original bytes, exact proposal,
batch boundaries, command and MCP policy/limits. Pin the same MCP install (prefer
`--diptrace-stdio /absolute/path/to/diptrace-mcp` last); use a fresh directory after
upgrading, as a command name cannot identify the code behind it.

Only confirmed, re-read batches become checkpoints. Resume checks the latest
checkpoint digest and compares its copper to a replay from the original. Budget
disk space for one private XML snapshot per batch; do not share or commit these
`.partial` files. Only a verified **complete** candidate is published, without
overwriting another file. This bounds retry work and separates peak memory, not
total runtime: MCP still validates each edit. Review the result separately.

To run the real stdio round-trip test, set `MAKEPCB_TEST_DIPTRACE_MCP` to that absolute
executable and run `uv run --extra mcp --extra route pytest -q`. This verifies file
editing, not native refill, DRC or production acceptance.

For an MCP host, start `uv run --extra mcp --extra route makepcb-mcp`. Call
`plan_cleanup(path, box?, frozen?, rules?, prune_nets?)` or `plan_route(path, box, nets?, width?, rules?)`.
Use a string like `"0,0,20,20"` for the box. Both return the proposal under `plan`,
the source SHA-256 and the counts. Neither tool writes files. Check `plan.review.rejected`
on routing proposals. Save the complete, nonempty `plan` object as JSON and use
`makepcb-apply` as above. Calling DipTrace MCP's `apply_trace_edits` directly is a
lower-level adapter operation: it does not enforce makePCB's policy or proposal hashes.
If rejected, no subset is applied. After applying to a copy, reopen that XML and review
the result. A file transaction is **not** native DipTrace DRC or manufacturing sign-off.

## Draw a missing schematic wire

A connection already assigned in the netlist may have no drawing. Start with a
DipTrace schematic XML in mm. Use new output names; the original stays untouched.

```sh
uv run makepcb-wire design.dchxml --out requests.json
uv run --extra mcp makepcb-wire design.dchxml --nets SIG --out plan.json \
  --candidate wired.dchxml --diptrace-stdio /path/to/diptrace-mcp
```

The first command and the read-only MCP tool `plan_schematic(path, nets?)` return
`makepcb.wiring.v1`: the source SHA-256, up to 32 `plan_add_wire` requests, and
`left_count` with up to 12 actions under `left`. The points are **seeds, not routes**.
Only two distinct, unwired parts on one sheet qualify. The pin list and both part
assignments must agree. No net creation, reconnects, placement or branch removal.
Omit `--nets` to discover eligible nets; select exact names to focus on a subset.

With `--diptrace-stdio` (last), DipTrace MCP plans each seed once against a temporary
copy. A refused route gives placement feedback rather than another attempt. Without
`--candidate`, the proposed `operations` stay in JSON. With it, one SHA-guarded
transaction previews and commits the accepted routes together. If the batch fails,
nothing is published. On readback makePCB checks endpoints and geometry, rejects
changes outside the new wires and new wire-form, contact or crossing issues. No
approved routes means no candidate. This is file editing, **not** ERC: run
`makepcb wired.dchxml --rules rules.json --native evidence/` separately.

## Review the saved design

A blocking gate looks for what can stop the circuit or the board from working or being
made; its finding is a FAIL. A remarking gate looks at how the drawing reads; its finding
is a REMARK, counted but never a reason to stop.

The harness accepts DipTrace XML, native KiCad projects, imported boards and portable netlists.
Use it from the CLI, the Python API or an MCP host.

The core reads exported files without a CAD program, or asks a CAD's own MCP server when one is given (`makepcb-live`).

```
uv run makepcb-handoff <project-dir> [--stage board|schematic] [--offline]   # PCB_BUILD.md: gate order, SHAs, design gates
uv run makepcb-memory <project-dir>                                           # append that result to a RAG-readable memory note
uv run makepcb <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>]
               [--schematic <file.dchxml>] [--refill] [--json] [--offline]
uv run pytest
```

For frames or annotations on a flat DipTrace schematic, keep the actual exported drawing:
`makepcb framed.dchxml --preserve-drawing original.dchxml --schematic original.dchxml --offline --json`.
[**SCH-DRAWING**](docs/QUALITY_GATES.md#protect-an-original-drawing) checks retained symbols,
paths and joints; **SCH-IDENTITY** compares electrical declarations independently.
For explicitly linked child sheets or buses, run the drawing check alone with
`makepcb framed.dchxml --preserve-drawing original.dchxml --offline --json`.
This protects supported graphics and links, not electrical hierarchy or bus connectivity.
Neither a graph match nor a matching drawing replaces native ERC. Run both on supported
presentation-only edits; for a deliberate circuit change review the electrical delta separately.

Check firmware GPIO declarations against schematic terminals with
`makepcb control.dchxml --pin-contract pins.json --offline --json`.
The [pin contract](docs/PIN_CONTRACT.md) also supports exact PCB pad groups.
It does not attest a compiled image or a live board.

Every gate, its limit and the source of that limit: [docs/QUALITY_GATES.md](docs/QUALITY_GATES.md).

The gates that read poured copper judge a DipTrace board's own fill when the file holds a fresh one. When a
pour has no fill in the file, when the saved fill is stale (traces laid after the last refill), or with
`--refill`, makePCB pours the copper itself the way DipTrace does, in about a second, so no refill in the CAD
is needed between edits; each such gate says which copper it judged (`pour_fill`). With `--refill` a KiCad
board's zones are refilled by KiCad's DRC. See [Poured copper](docs/QUALITY_GATES.md#poured-copper).
How a schematic is made (sources, circuits, symbols, drawing): [docs/DESIGN_RULES.md](docs/DESIGN_RULES.md).
For schematic agents and manual drawing review: [layout skill](.opencode/skills/makepcb-schematic-layout/SKILL.md).

## Run checks from any CAD or MCP host

Install Python 3.11+ and clone the repository. The core CLI has no runtime dependencies.

```sh
git clone https://github.com/fireostendere/makePCB.git
cd makePCB
uv sync --frozen --all-extras
uv run --frozen --all-extras makepcb-mcp
```

| Input | Checks | Requirements |
|---|---|---|
| DipTrace schematic or board XML | Existing schematic or board gates, rules and native evidence | Python |
| EasyEDA Pro project: `.epro` or `.epro2` archive, `.eprj` or `.eprj2` database | The same schematic and board gates, read here: the board is compared with the sheets of the same file. Cleanup, the router and `makepcb-spice` take such a file too | Python |
| KiCad `.kicad_sch` or `.kicad_pcb` | KiCad error-level ERC or DRC on the project | `kicad-cli` on PATH, tested with 9.0.2 |
| Altium Designer `.PcbDoc`, EasyEDA Standard board JSON, an EasyEDA Pro archive with `--adapter board-import` | Import into a temporary KiCad project and run DRC on converted geometry | KiCad CLI and Python with matching `pcbnew` bindings |
| Altium binary `.SchDoc`, EasyEDA Standard schematic and multi-sheet JSON | Missing and duplicate references. Altium multi-part sections are distinguished by section number | Python, plus `makepcb[altium]` for `.SchDoc` |
| KiCad XML netlist, Protel/Altium text netlist, PADS ASCII netlist | Duplicate references, unknown components, conflicting pin assignments, optional reference connectivity comparison | Python |
| Other CAD drivers and remote MCP tools | The same connectivity checks on inline JSON, or custom gates via an installed Python adapter | Python |

```sh
makepcb project.eprj --json                      # sheets and board of an EasyEDA Pro project
makepcb "project.eprj#PCB2" --json               # one board of a project that holds several
makepcb-cleanup "project.eprj#PCB2" --out plan.json
makepcb-easyeda-apply "project.eprj#PCB2" plan.json --out edited.eprj
makepcb controller.kicad_pcb --json
makepcb controller.PcbDoc --json
makepcb --adapter board-import easyeda-pro-project.zip --json
makepcb board.net --schematic reference.xml --offline --json
```

A DipTrace design goes over to EasyEDA Pro as one project, sheets and board together:

```sh
makepcb-diptrace-easyeda board.dipxml schematic.dchxml --out project.epro2
makepcb-diptrace-easyeda board.dipxml schematic.dchxml --out project.eprj2 --editor "C:\path\to\easyeda-pro.exe"
```

Export both files from DipTrace 5.3 as XML in mm. The project is read back and its pins, pads, tracks, vias, copper
shapes, pours, keep-outs, holes, outline and pairs are compared with the sources; the file is kept only if all agree.
Drawing (silk, assembly, symbols' figures, texts) is carried over and not compared. The command stops on what it cannot
carry over: files in inches, blind vias, jumpers, cut-outs, lands off their holes, parts turned by odd angles on a
sheet, hierarchy sheets used twice. The report lists what is drawn otherwise. EasyEDA has one rule for all pours and
pours anew, so the poured copper differs in places: with `--editor` read `OPEN_ONLY_HERE`, the nets joined in DipTrace
and left open by EasyEDA's own pour. An `.epro2` has empty pours until they are rebuilt. 3D models are not carried.

A KiCad project goes over the same way, from its `.kicad_pcb` with the `.kicad_sch` and `.kicad_pro` beside it:

```sh
makepcb-kicad-easyeda board.kicad_pcb --out project.epro2 --editor "C:\path\to\easyeda-pro.exe"
makepcb-kicad-easyeda board.kicad_pcb --out project.eprj2 --editor "C:\path\to\easyeda-pro.exe"
```

It needs KiCad (its `kicad-cli` gives the netlist), EasyEDA Pro 4 and Node.js: the drawing is done by the KiCad importer
inside EasyEDA, which `node` runs from the editor's files. Used from EasyEDA's own menu that importer joins every net that
has a `PWR_FLAG`, splits a hierarchy into separate schematics, loses keep-outs inside footprints, takes footprints of one
name for the same and joins wires that only touch. The command gives it copies without those traps, draws anew from KiCad's
file every kind of object that still came out otherwise, names every wire as KiCad names its net, sets KiCad's clearances, widths, via sizes, net
classes with their own clearances, differential pairs and pour order, and keeps the file only if the pins agree with
KiCad's netlist and the pads, tracks, vias with their layers, copper shapes, pours, keep-outs, holes, cut-outs and outline
with the board. Drawing (silk, symbols' figures, texts) is carried over and not compared. Each use of a sheet becomes a
page of its own. The KiCad files are not written.

The rules of a `.kicad_dru` go over when their condition names a kind of copper, a net class or a net; a rule that allows
less under any other condition becomes the common one for its kinds of copper, and a stricter one is listed in
`not_carried`. A project of KiCad 5 or 6 is renewed in a temporary copy; the sheets of KiCad 5 (`.sch`) need the
`<project>-cache.lib` KiCad kept beside them, which holds their symbols. For an `.eprj2` the editor pours and checks as
above. EasyEDA lays no spokes between neighbouring pads of a net, as KiCad does: where its pour leaves a pad open and
KiCad's is copper, a short track is laid over KiCad's copper and the pour is made again. `OPEN_ONLY_HERE` lists the nets
that stay open even so. Its DRC knows neither KiCad's allowance for a part's own pads at a board edge drawn in that part,
nor pads joined inside a part.

The other way, an EasyEDA Pro project of any of its formats becomes a KiCad 10 project: sheets, board, a library of its
symbols and one of its footprints, and the rules:

```sh
makepcb-easyeda-kicad project.eprj2 --out new-folder
makepcb-easyeda-kicad "project.eprj#Board 2" --out new-folder
```

It needs KiCad and not EasyEDA: makePCB reads the project and writes KiCad's files itself. KiCad then gives the netlist of
the sheets, fills the zones, saves the board and checks it, and the folder is kept only if KiCad joins the same pins under
the same names and the pads, tracks, vias, copper shapes, pours, keep-outs, holes, cut-outs and outline read back are the
source's, before KiCad saved the board and after. Drawing (silk, symbols' figures, texts) is carried over and not compared.
Names that EasyEDA keeps at a wire without showing them become labels. A clearance that differs by the kind of copper, a net
class's own ones and the widest track go into the `.kicad_dru`. The project's folder is only read.

The report lists KiCad's findings in `kicad_check`, nets that stay open in `OPEN_ONLY_HERE` or, when the source has them open
too, in `open_in_the_source_too`, copper of two nets that touches in the source in `SHORTED_IN_THE_SOURCE`, and what KiCad has
no place for in `not_carried`: 3D models, pictures in colour, stiffeners, bends and the shell of a device.

An EasyEDA Pro project is read as saved: the `.epro` export and the `.eprj` database of editor 2, the `.epro2` archive
of editors 3 and 4, and the `.eprj2` database of editor 4. An `.eprj2` is read from its save history, as the editor opens
it, and a proposal is added there as one more save. Nets of the
sheets are worked out from where pins and wires lie. `makepcb-easyeda-apply` writes a proposal into a copy, reads
the copy back and keeps it only if it holds exactly the proposed board; the source is never written. Open the copy
in EasyEDA Pro, rebuild the copper pours and run its DRC: makePCB does not run EasyEDA. Read from the board besides
parts, tracks, vias and pours: copper fills, regions that prohibit routing (as keep-outs) and declared differential
pairs. Not read: the poured copper saved in the file (it is computed here), cut-outs inside the outline, net classes,
hierarchy blocks, buses and no-connect marks. `SCH-WIRE-FORM` reads DipTrace's records and is
`NOT_RUN` on such a schematic.

Run these commands inside the installed environment, or prefix each with `uv run`. Keep KiCad project settings and hierarchical sheets alongside native input files. For board imports set `MAKEPCB_KICAD_PYTHON` to the absolute path to KiCad's Python executable if its bindings are outside the active Python or the system Python on Linux. Additional PCB formats depend on the importers in that KiCad installation. Use `--adapter board-import` to select the importer explicitly.

KiCad XML netlists can be produced with `kicad-cli sch export netlist --format kicadxml -o reference.xml controller.kicad_sch`. In EasyEDA Standard select **File → Export NetList → Protel/Altium for PCB**. Altium schematics can supply a Protel-format netlist. Netlist checks cover exported components and pin connectivity. Pins absent from the export, placement, copper, values and original CAD rules are outside that check. Net names may change between designs if the connected groups of pins stay the same. Imported boards and netlists report `CAD-NATIVE: NOT_RUN`. Strict mode blocks on this, while `--offline` allows a partial verdict. DipTrace-specific options stay available for DipTrace inputs.

### Check the open board through its CAD server

Install the MCP extra and start the upstream CAD bridge as described by its provider. These commands target the currently active PCB.

```sh
uv run --extra mcp makepcb-live --profile kicad --url http://127.0.0.1:8765/mcp
uv run --extra mcp makepcb-live --profile easyeda --stdio npx -y easyeda-live-mcp
uv run --extra mcp makepcb-live --profile altium --stdio eda-agent
```

For HackInvent HTTP set `MAKEPCB_CAD_TOKEN` to the server's bearer token. The stdio alternative is `--stdio kicad-mcp serve --transport stdio`. To expose the same connection to an MCP host, append `--profile kicad --cad-url http://127.0.0.1:8765/mcp` to the makePCB server launch arguments below. For a subprocess use `--cad-stdio` followed by the upstream command. The host can then call `check_active_board` with no file path.

| Tested adapter contract | Tools used | Scope |
|---|---|---|
| [HackInvent/kicad-mcp](https://github.com/HackInvent/kicad-mcp/tree/ad60d6dcf9c8a5ab11648e169a03249f3450aef5) | `list_nets`, `list_tracks`, optional `run_drc` | Routing on the open PCB. The provider runs DRC on the saved snapshot |
| [EasyEDA-MCP](https://github.com/SrijanCherupally/EasyEDA-MCP/tree/ace37eeea92e74f3aa9acd26b7b52cea04d65e31) | `pcb_read`, `pcb_drc` | Routing on reported tracks, native DRC, shorts and unrouted connections. Provider coordinates are rounded to 0.001 mm |
| [Altium MCP](https://github.com/LDA-AudioTech/altium-mcp-server/tree/22bb2dfaed92d2015206dbfa8e92d033318fbe2d) | `pcb_run_drc` | Native board DRC with violation counts, locations and provider verdict when available |

Shared routing checks measure straight-segment angles, supply widths, differential-pair lengths and copper layers. They also run on KiCad board files and imported boards when the KiCad Python reader is installed. `ROUTE-MIN-WIDTH` applies a 0.5 mm supply default or a uniform IPC-2221 minimum for a scalar current rule such as `{"nets":{"VBUS":2.0}}`. The snapshot checks have no per-load current paths or short-neck thermal allowance. Another MCP can supply geometry through `check_routing` in millimetres. Missing native DRC evidence on this path is reported as `NOT_RUN`.

For connectivity comparison, supply `--schematic reference.kicad_sch` or a supported reference netlist with a KiCad or imported PCB file. The comparison uses footprint references, numbered pads and connected groups. KiCad footprints explicitly marked board-only are excluded. Conversion can lose source-specific metadata.

### MCP configuration

Add the server alongside your CAD server in a stdio-capable host. Replace the directory with the absolute checkout path.

```json
{
  "mcpServers": {
    "makepcb": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/makePCB", "--all-extras", "makepcb-mcp"]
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

### Clean routed copper

`python -m makepcb.cleanup board --out edits.json [--frozen other-board] [--box x0,y0,x1,y1] [--rules rules.json]`
lays each run of trace again as 0/45/90 degree segments with few bends: square into pads and ending at their
centres, into vias at their centres, every segment within the fab's limits (`fab` in the rules file, JLCPCB's by
default). It reads the board through makePCB's board model and writes CAD-neutral edits; a CAD adapter applies them
to its own file (for DipTrace, the DipTrace MCP server). Before it writes, it applies them to the model, runs the
cleanup invariants and rejects proposals that introduce new findings in them; it prints the workmanship gates
before and after. `--frozen` names a board whose copper is not to be moved (someone else's routing).

```json
{"schema": "makepcb.edits.v1", "board": "board.dipxml",
 "edits": [{"net": "SIG", "layer": "Top", "width": 0.25,
            "old": [[5.3, 4.3], [9, 8], [12, 8]], "new": [[5, 4], [5.75, 4], [9.75, 8], [12, 8]]}]}
```

An edit replaces the run of segments through `old` (net, layer, points in order) with segments through `new`;
the two share their ends unless an end moves onto the centre of the pad or via it lies on.

### Route, rip up and place

`python -m makepcb.router board --out edits.json --box x0,y0,x1,y1 [--nets A,B] [--rules rules.json]` joins the
pieces of nets inside a window (needs the `route` extra: numpy). It searches a 0.05 mm grid in 0/45/90 degree moves
with turns of at most 90 degrees, keeps the fab's limits and the board's own DRC gap to other nets (holes and pads
grown by what their own limits ask), places vias only where the drill keeps the hole-to-hole gap and the pad the mask
web to every pad, leaves pads square to an edge, and lays every route again with the cleanup. A net that finds no way
around the routes of the same run negotiates (PathFinder): it may cross them at a growing price and they are routed
again. Copper on the board before the run never moves. `router.rip(board, box, frozen=...)` gives the remove edits
for the routing inside a window; `placement.free_places(board, ref, target, radius)` the places where a part's
courtyard (its pads' box grown 0.25 mm) and pads keep clear of other parts, holes, the edge and fixed copper.

Edits besides a replaced run: `{"op": "add", "net", "width", "via": {"pad", "drill"}, "points", "layers", "vias"}`
(a new trace, the layer of each segment, every via including a plane tap at an end), `{"op": "remove", "net",
"layer", "points"}` and `{"op": "remove", "net", "vias": [[x, y]]}`, `{"op": "move", "ref", "dx", "dy", "rotate",
"about"}` (a part turned about the point, then shifted). `cleanup.apply` makes all of them on the model.
