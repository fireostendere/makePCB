# Quality gates

The gates read one DipTrace XML export, a schematic (`.dchxml`) or a board (`.dipxml`),
and answer per gate: PASS, FAIL, REMARK or NOT_RUN, with the numbers behind the answer and a list
of findings (sheet or layer, objects by RefDes and net name, place in mm, measured value,
limit). Code: `src/makepcb/`. Every limit is a constant at the top of
`schematic_gates.py` or `board_gates.py`.

```bash
makepcb <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>]
        [--schematic <file.dchxml>] [--preserve-drawing <original.dchxml>]
        [--pin-contract <pins.json>] [--presentation-of <original.dchxml>]
        [--refill] [--json] [--offline]
```

For [firmware pin contracts](PIN_CONTRACT.md), `--pin-contract` adds FW-PINS
(static GPIO declarations, source references and physical peers) and FW-HIL
(always NOT_RUN). These are independent of all CAD checks.

## Two classes of gate

A gate either **blocks** or **remarks**, and the split is one question: can the defect stop
the circuit or the board from working, or from being made?

- Blocking gates look at the netlist, at what DipTrace itself does with the file, at
  conductors in contact, at copper. A finding is a FAIL and stops the stage.
- Remarking gates look at how the drawing reads: labels, spacing, the look of wires and
  traces. A finding is a REMARK: printed, counted, in the report, never a reason to stop.
  They are named in one place, `REMARK_GATES` in `model.py`: SCH-CROSSING,
  SCH-CLEARANCE, SCH-TEXT, SCH-LABEL-OWNER, SCH-POWER-UP, SCH-LOCAL, SCH-PAGE, PCB-SILK.
  (PCB-ANGLES was one until 2026-12-02; the owner made board workmanship blocking.) A few
  blocking gates also give remarks of their own: PCB-PADENTRY on through-hole pads, PCB-PIN1
  on connectors, PCB-JOGS on detours; such a gate is a REMARK when it finds nothing else.

One line per gate, then every finding. Exit 0 only when no gate FAILs and none is NOT_RUN;
exit 1 when a gate stops the file; exit 2 when the file cannot be read. `--offline` lets
NOT_RUN gates through and prints that it did: an offline pass is a working check, not an
acceptance. The DipTrace MCP's `run_quality_gate` tool and `scripts/pcb_quality_gate.py`
do not call these gates yet; until they do, their verdict is not a makePCB verdict.

Where a limit comes from is named in the last column: **measured** (DipTrace 5.3
behaviour seen on its own output), **file** (a value the document itself holds),
**IPC-2221**, or **house** (a rule of this project, `AGENTS.md`).

## Schematic gates

Every gate looks at every sheet; the gates on the drawing report the count per sheet.
SCH-NET through SCH-WIRE-FORM and SCH-NATIVE block; the drawing checks below them remark.
SCH-IDENTITY and SCH-DRAWING are independent blocking gates only when requested.

| Gate | What it measures | Limit | Source |
|---|---|---|---|
| SCH-NET | Every pin of a part is on a net or marked not connected, never both. No net ends on a single pin of a part, and no net has ports only (a port is a name, not a load). The net a part names for a pin is the net that lists the pin. No two parts share a RefDes: sections of one multi-section component do, but two components, or one section placed twice, do not, since the board and the BOM hold one part per name. | | file |
| SCH-DRIVE | By the pin types of the library symbols: a net with two or more pins that are all `Input` has nothing to set its level; a net with more than one `Output` pin has outputs driving each other. Other types (passive, power, bidirectional, open, three-state) are not judged. | | file |
| SCH-PADS | Every part has a footprint with pads. Every pin points at a pad the footprint has. No pad of a part carries pins of different nets. Every pad has a pin, so that it can be connected (all sections of a multi-section component counted). No footprint is a mirror image: the pads with whole numbers, taken in order, run counter-clockwise with Y up. A row of pads or a zigzag header encloses no area and is not judged. | ring covers 20 % of the pads' bounding box | measured: all 17 footprints with three or more pads in DipTrace 5.3's own "IC Logic Comparators" library run counter-clockwise |
| SCH-RULES | The project's electrical contract, the `schematic` list of the rules file: what the data sheets demand of this design, checked on every run. Without a rules file the gate is NOT_RUN, which blocks. | | the project's contract |
| SCH-CONTACT | Wires and pin stubs of different nets do not touch: no pin near a foreign pin or wire, no end or corner of a wire on a foreign wire, no wire along a foreign wire. A plain crossing of two wires is not a contact. Symbol glyphs are not conductors and are left to SCH-CLEARANCE. | 0.25 mm | measured: DipTrace reported a pin 0.07 mm from a foreign pin as superimposed and saves a wire of about 0.25 mm as a point |
| SCH-WIRE-FORM | Every wire starts on a pin and has no `Free` end. An end on another wire names a wire of the same net and sheet by its position in the net's wire list and a point `k` of it, and lies on the segment that ends in point `k`. A pin end sits on the pin tip. Every pin listed in a net has a wire end on its tip. No drawn tree reaches fewer than two pins. Bus taps remain blocking: the report distinguishes missing buses, unlisted taps and declared but electrically unverified taps. Empty or malformed member tables and collapsed bus paths also block. | end within 0.001 mm; wire at least 0.5 mm long | measured: DipTrace redraws, on open, every wire whose first end is on a wire or that has a free end, straight through parts; it saves a mid-run joint without a point of its own; it saves a wire of about 0.25 mm as a point, 0.5 mm survives. 0.001 mm is the size of its coordinate rounding. |
| SCH-IDENTITY | Across two flat schematic exports: same physical RefDes and section, part name, value, footprint name and pad numbers. Each zero-based pin index retains its name, electrical type, declared number, resolved footprint pad number, net name and NC flag. Net declarations and both directions of pin membership must agree. | exact | file; only with `--schematic` |
| SCH-DRAWING | Original placed symbol graphics, pins, ports, physical wires, junctions, explicit hierarchy and supported bus records survive. Documentary additions are allowed. See [scope](#protect-an-original-drawing). | exact records with multiplicity | file; only with `--preserve-drawing` |
| SCH-NATIVE | The folder of a native acceptance run: `result.json` is complete and names this file's SHA-256, `result.json` and `erc.json` say `no_errors_found`, and DipTrace's saved copies (`open-save.dchxml`, `reexport.dchxml`) hold the same pin records (RefDes, section, pin, pad, name, net, NC) and draw the same lines per net and sheet. | lines equal within 0.001 mm | measured. `review_required` fails: the gate cannot read the dialog picture. |
| SCH-CROSSING | No wire crosses, touches or runs along a wire of another net; no wire lies on a pin stub of another net; no wire runs through a symbol (a port of the wire's own net excepted; the last 0.05 mm of a wire on a part's own pin is not "through"). Documentary lines of the overview sheet are checked among themselves: they may share an end, not cross or overlap. | contact is anything nearer than 0.01 mm | house |
| SCH-CLEARANCE | Distance between a symbol or pin stub and a wire, pin stub or symbol of a different net. A normal part's body belongs to no net. Not foreign: the same net, the pins and glyph of one part, a wire that reaches a pin tip of that part, and two ports of one style whose pin tips are 2.54 mm apart. | at least 1.0 mm | house. DipTrace reports "Pin superimposing" at 0.07 mm and nothing at 0.19 mm, so its ERC cannot stand in for this. |
| SCH-TEXT | No visible text box (RefDes, value, port name, pin name, text of a symbol, sheet note) within the margin of another text, a wire, a pin stub, a documentary line or a symbol of another part; a RefDes, value or name not on the lines of its own part's symbol (inside the body is allowed). | 0.3 mm margin | house; text size is measured, see below |
| SCH-LABEL-OWNER | Every visible RefDes and value is near its own part's box (symbol and pins) and nearer to it than to any other part's box. | 8 mm | house |
| SCH-POWER-UP | A supply flag's pin points down and a ground symbol's pin up; the flag is not below, and the ground symbol not above, the far end of the wire on its pin. Flags and ground symbols are ports with a `Power` pin; the net is ground when its name is in the file's `GNDTemplate` or looks like `GND`, `AGND`, `VSS`. | pin within 1 degree of vertical | house |
| SCH-LOCAL | A two-pin part with RefDes prefix R, C, L, FB, D or F whose both pins reach only net ports, while a pin of another part on one of those nets is near on the same sheet. Such a part has to be wired, not labelled. | 40 mm between pin tips | house |
| SCH-PAGE | Symbols, pins, wires, texts and sheet shapes are inside the sheet's margins. The page is `SheetWidth` x `SheetHeight` around the origin. | 0 mm outside | file |

To compare electrical declarations alone, use
`makepcb redrawn.dchxml --schematic original.dchxml --offline --json`.
The report includes both SHA-256 digests and counts in SCH-IDENTITY. Net ports are
not physical parts. Renumbering local IDs, moving symbols between sheets, adding an
overview and rerouting wires are allowed; renaming nets or swapping even passive pins
is not. Hierarchy links, ambiguous pin membership and empty comparisons fail closed.
The check compares declarations, not electrical correctness, footprint geometry or
drawing quality. Missing footprints on both sides are still for SCH-PADS to judge.
Run the other gates, including SCH-NATIVE on the reopened candidate, separately from
any claim that the two exports match.

Text size: DipTrace's vector font advances about 0.235 mm per character per point and is
about 0.28 mm high per point, so a 9 pt label of 8 characters is about 17 mm wide and
2.5 mm high (measured). A marking takes the part's font size only with
`CustomMarkingFont="Y"`, otherwise `Schematic/Settings/Markings`, otherwise 8 pt.
A board marking (RefDes, value) is measured character by character instead (`MARK_ADVANCE_MM_PER_PT` in
`text.py`, DipTrace's PDF of a calibration board, 2026-12-08): "I" 0.08, "1" 0.14, "_" 0.31, "W" 0.32,
most capitals and digits 0.24..0.27 mm per point; "_" and "Q" hang 0.05 mm per point below the capitals.
A schematic marking (RefDes, value, name of a part) uses the same table and the same alignment: DipTrace's PDF
of a schematic sheet drew a 6 pt value 26.8 mm long as the table says, and put the middle of the letters
0.243 mm per point under a `Vert="Top"` anchor and over a `Vert="Bottom"` one.

### Protect an original drawing

```sh
makepcb candidate.dchxml --preserve-drawing original.dchxml --offline --json
makepcb framed.dchxml --preserve-drawing approved.dchxml --schematic approved.dchxml --offline --json
```

Start from a frozen **real export**, not a reconstructed drawing. SCH-DRAWING is a
one-way loss check. In the first command it permits additions but no implicit
exception for a replacement, reroute, segment split, changed net name, or moved
symbol. The second command also guards electrical identity against the reviewed
revision on **flat** designs. A deliberate replacement requires an independently reviewed change
and new baseline; no wildcard or per-object waiver is implemented.

- File profile: explicit mm DipTrace schematic XML with unique sheet names, embedded
  symbols and explicit vector geometry. A new overview may change page indices
  but not electrical page names. See the linked-sheet and bus limits below.
  Unsupported or ambiguous profiles, including picture glyphs, fail closed.
  Unsupported input is never a successful comparison. Binary `.dch` is not XML.
- Compare placed section and local pin/shape records, including arc vertices,
  stroke, text, angle and flip, rather than bounding boxes. Global PinNumbers,
  LineWidth and BusConnections settings are protected. Repeated port references are distinguished by
  sheet and position. Preserve directed conductor point sequences and endpoint
  targets including wire-to-wire attachments; compare segments per net and page,
  not just totals. Internal part IDs are resolved to their placed references.
  Numeric spellings inside symbol XML and serialization order can matter; this is
  a conservative edit guard, not a general equivalence test.
- Unbound sheet graphics such as frames, notes and overview arrows are not
  pinned. Net- and bus-bound text labels are protected. The gate does not judge final appearance or all marking settings. A netlist
  represented only by labels cannot serve as an unwired baseline. A pre-existing
  free end is counted as such: retaining it can pass SCH-DRAWING while SCH-WIRE-FORM
  still fails. Nonpositional part IDs are counted; a delta cannot attest native
  binding. With `--native`, available saved copies are also checked against the
  *candidate*, including its new circuitry. SCH-NATIVE still owns actual acceptance.
- In `PCB_BUILD.md` declare `Input schematic:` explicitly, and add `Original drawing:`
  with a project-relative path and `Original drawing SHA-256:` with the frozen
  lowercase digest in backticks. `makepcb-handoff` checks the digest and protects
  the input schematic at schematic and board stages. The MCP `check_design`
  argument is `preserve_drawing`.

Format references: [DipTrace Component Editor XML §14](https://diptrace.com/support/tutorials/xml_specs_CompEdit_html/)
and [Schematic Capture XML §§5, 14–18](https://diptrace.com/support/tutorials/xml_specs_Schematic_html/).

### Check a presentation-only edit

```sh
makepcb edited.dchxml --presentation-of original.dchxml --offline --json
```

Run on the edited file as the CAD saved and re-exported it, never on a file written by a
script. Two gates (`presentation.py`):

- SCH-PRESENTATION (blocking): the same circuit as the original (identity.py: every pin on
  its net), every symbol with its own drawing, the same hierarchy records, net classes and
  differential pairs, and every connection drawn as a wire still drawn as one. Part positions
  and rotations, wire routes, frames, texts and group boxes may change. Flat designs only.
  The command line lists no net whose wires may become ports or labels: `check_presentation`'s
  `form_may_change` is for a caller in Python.
- SCH-PRESENTATION-REVIEW (remark, `blocks=False`): the frames and descriptions of the edited
  file listed for a human, with remarks on a frame with no part or no title, a part in two groups that do not nest,
  and a description over a part or wire.
  How a page reads is not machine-provable: a human reviews the reopened file at page fit and
  detail zoom; an empty list is not proof.

### Linked sheets and buses: drawing delta, not electrical acceptance

Use the first command above for a hierarchical drawing. SCH-IDENTITY still
rejects hierarchy: do not flatten, rename or replace symbols to get a green
report. Never use a delta against an interchange reconstruction to claim the
original binary or a native round trip was verified.

- [DipTrace schematic XML §§9.1, 11, 14–17](https://diptrace.com/support/tutorials/xml_specs_Schematic_html/):
  each placed hierarchy block must identify a unique child sheet by `BlockId`,
  **not** by page index or a name guess. The supported subset requires one
  instance per child and each block pin's `PadId` (or `PadIndex`) to resolve to
  a different single-pin child connector. Orphans, cycles and ambiguous links
  fail. The report counts `blocks` and `hierarchy_links` as well as all placed
  `pins`, symbol `primitives` and `sheets` used by the comparison.
- Preserve the ordered `net_classes`, each net's class, global/merge flags and
  color, and `differential_pairs` including their ordered, resolved positive and
  negative nets. A pair must reference two distinct nets assigned to its
  Differential Pair class. Unknown or overlapping members and positional ID
  conflicts fail closed. This checks declarations, not impedance or skew.
- A bus needs a unique name and ID, a nonempty list of distinct net IDs and
  nonnegative unique connection ordinals, and at least one noncollapsed path.
  Bus branches may end on a bus wire or be free. Bus connectors, missing targets,
  repeated identical paths on one sheet within a net or bus, and off-segment
  junctions are unsupported. A tap or joint may land **inside** the target
  segment ending at the specified point. The geometry check allows less than
  0.0000001 mm of numerical error for incidence; comparison does not snap points.
- Count `wire_points` and `bus_points` including repeated vertices, and `segments`
  only for nonzero net segments. Preserve directed paths and stored point
  directions. A two-point collapsed Pin→Pin (distinct pins), Pin→Wire or bus
  Free→Bus Wire record can be preserved as evidence, not as a visible stroke or
  a junction target. See `collapsed_wires` and `collapsed_bus_wires`.
- Count `bus_members` independently of `bus_taps`, `bus_wires` and
  `bus_junctions`. If a tap lands on a known bus but its net is absent from the
  declared table, SCH-DRAWING retains that discrepancy as `unlisted_bus_taps`.
  It never invents membership. SCH-WIRE-FORM counts the affected taps and
  distinct `unlisted_bus_nets` (DipTrace saves such files itself). A bus entry is
  accepted as a connection when it lies on the line of its bus and the same net
  enters that bus at least once more on the sheet; an entry off the line, on a
  missing bus, or the only one of its net is a finding. Entries of one net on one
  bus join its drawn trees.

For a non-bus wire joint, SCH-WIRE-FORM accepts the documented `Bus2="-1"`
as well as the enclosing net ID used by legacy exports, not an unrelated ID.

## Board gates

| Gate | What it measures | Limit | Source |
|---|---|---|---|
| PCB-UNROUTED | The component pads of every net with two or more pads are one piece of copper: traces, vias and pads that touch on a shared layer, pads a part joins inside itself when the rules file names that part under `joined_inside` (DipTrace's `InternalConnection` group is not believed otherwise: on a flow-through ESD array the far pins may be NC and the line then needs a trace through both pads), plus what a poured pour of the net joins. A pour joins only the copper that one of its islands covers or sends a spoke into, read from its poured copper (see [Poured copper](#poured-copper)); a ground pad between two traces that the copper does not reach is an open. Ratlines in the file: DipTrace keeps a ratline after a pour has joined its two pads, so only ratlines between pads that copper does not join are findings. The number of nets joined only through a pour is reported. | copper nearer than 0.001 mm is joined | house |
| PCB-ANGLES | Every trace segment runs at 0, 45 or 90 degrees: a FAIL since 2026-12-02 (a 0.6 mm power trace from C4 to Q2 a few degrees off, run 94). Arcs are counted, not judged. | 0.5 degree; segments under 0.05 mm are rounding (a stub at a pad's neck); the way into a pad turned off 0/45/90 (from its centre along its own axis, no further than the trace's width past it) runs with the pad and is counted, not judged (`turned_pad_stubs`) | house |
| PCB-WIDTH | Every nonzero-length segment of a power net, including segments below the angle gate's 0.05 mm cutoff, against the width for its current. For current and cooling calculations, join equal-width collinear subdivisions at degree-two vertices except at pads and drilled vias. Otherwise overlapping segment caps can skip length or count one cooler twice. With a rules file that width follows IPC-2221, `I = k * dT^0.44 * A^0.725` with `k = 0.048` on an outer layer and `0.024` inside, `A` in square mil, 1.378 mil per oz. A net given as a number carries that current in every segment. A net given with `from` and `to` carries each load's current along the widest copper path from a source, the shortest of them when several are as wide; a tap that feeds no named load carries none and is not judged. A run of narrower segments passes when it ends on copper of the full width (or a poured pour) and gets no more than the allowed rise hotter than that copper, as a bar cooled only along itself: `dT = rho * I^2 * L^2 / (2 * k * A^2)` with one such end, `/ (8 * k * A^2)` with two, `rho = 2.0e-8 ohm m`, `k = 385 W/(m K)`. With a rules file, a supply-named net the rules give no current is a finding of its own ("declare its current"), whatever its width: a board whose rules give no current for a supply net does not pass on a default (the fixture's 3 A input passed at 0.5-0.8 mm that way). A rules file with no `nets` at all (land patterns only) declares none, so every supply net fails it. Without a rules file every supply-named net needs the default width, as before: a board without one fails PCB-LANDPATTERN anyway. Such a net may be narrower only as a short neck: a segment that lies wholly within 1 mm of a pad of its net too narrow for the default width to enter (owner, 2026-12-20); with no current declared, the neck is not judged by its heating. A rule that matches no net, a named pad that is not on the net, and a load no copper joins to the source are findings. Every ordinary signal net (not ground, not a supply by its name or the rules file's currents, not a differential pair, whose width its impedance sets) runs at one width, the rules file's `signal_width_mm`, else 0.25 mm (a reviewer, 2026-12-18: "толщина дорожек сигнальных разная"); a narrower neck within 1 mm of a fine-pitch pin of its net (narrower than 0.4 mm) is no exception. The router lays signals at that width by default. | from the current; default 0.5 mm, without a rules file only, for `+*`, `VBUS*`, `VCC*`, `VDD*`, `VIN*`, `VBAT*`, `3V3`-like names, not for a line named after one (`5V_EN`, `VBUS_SENSE`, `..._PG`, `..._OK`) | IPC-2221; the default and the declared current are house |
| PCB-VIAS | Where a trace changes layer, or two traces of a net on two layers end on the same point, there is a via or a through-hole pad of that net. A two-layer board with traces on both layers has at least one via. Only drilled barrels with positive hole diameter count: an undrilled ViaStyle mark or unresolved style is not a layer transition. | ends within 0.01 mm are one point | house |
| PCB-POUR | Each outer layer has a pour on a ground net, the pour is poured, and through-hole pads join it by spokes when the board has through-hole ground pads. No trace, via or pad of another net lies in the saved poured copper: DipTrace keeps its fill clear of every other net, so copper inside it was laid after the last refill, and whatever the gates read from that fill (PCB-UNROUTED, PCB-REFPLANE) is about a board that no longer exists (`copper_in_stale_fill`). The other gates then judge copper computed by makePCB; this gate still fails, as the file would go to the fab with that fill. `pour_fill` says which copper the gates judged. | `Poured="Y"`, `Spoke` not `Direct` | house; measured: a pour stays `Poured="N"` until DipTrace's "Update All Copper Pours" runs and the file is saved Surface-mount pads in a pour of their net join it by thermal spokes, so the joint solders (owner, 2026-12-18: "по умолчанию они должны быть везде"); a pad joined solid fails unless it is one of these, which must join solid and fail on spokes: every pad of a protection part (its value a TVS or ESD part number: SMAJ/SMBJ/SMCJ, P6KE, PESD, TPD, USBLC, ...; owner: "защитный диод должен быть без термобарьера", a spoke is a neck the surge current burns through), and the parts or pads the rules file's `solid_pour_joints` names with why (`{"J1.A12": "3 A port return"}`): one whose data sheet asks for a solid joint, or one a large current runs through, even in theory (from 1 A, house). A pad joins solid by its own thermal setting (DipTrace `<Pad><CustomSpokes><CustomSpoke Lay="-1" Type="1" Spoke="0"/>`: Connect Yes, Direct), the pour keeping spokes for the rest. An exposed pad with data-sheet thermal vias (PCB-THERMAL) may join either way. |
| PCB-STITCH | Ground vias per board area, and the farthest point of the board from a ground via or through-hole ground pad, sampled every 1 mm. | one via per 4 cm2; 25 mm | house |
| PCB-SILK | Silk texts: not mirrored on the top side, not turned to read upside down (between 90 and 270 degrees), high enough, not on a pad, via or hole, not on each other, inside the outline. Lines drawn on a silk layer, the board's and every footprint's (a polarity "+", a diode's bar, a body outline: `Line`, `Polyline` and `Polygon` as drawn, an obround as a capsule, a `Rectangle` as its four sides, an arc or `FillRect` as its box, 0.127 mm wide when a line gives no `LineWidth`, turned and mirrored with the part), are checked against pads, vias, holes, silk texts and the outline as well. | 0.8 mm high; the document's `SilkClearance`, else 0 | house; text height from the font model above |
| PCB-REFPLANE | Each continuous run of a declared differential pair on an outer layer runs over poured copper of the next layer in (Top over the second layer, Bottom over the one above it), sampled on its centre line at most 0.05 mm apart; detected transitions are refined. Gaps continue through matching endpoints on the same net and layer, across bends and XML traces; reversing or subdividing a straight does not reset the measurement. A gap longer than the lane is wide is a crossing: a trace of another net or a split between two pours there sends the return current round it. A shorter one is a clearance hole the lane passes over (`centre_over_holes_mm`), and copper missing only under an edge, where the clearance hole of a via beside the lane reaches in, is counted (`edge_over_clearance_holes_mm`); neither is a finding. Within 0.5 mm of the pair's drilled vias and through holes (not undrilled marks) the plane has their clearance holes and is not judged. PASS without declared pairs; NOT_RUN when those layers hold no poured pour. | a gap no longer than the lane's width | house; the KVM board's lanes, its original over a power trace and pour splits |
| PCB-RETURNPATH | A remark gate (`blocks=False`): what `return_path.py` finds on the filled copper beyond PCB-REFPLANE's plain gaps. Per trace of a declared pair: the clearance holes of other drilled pads that merge into one slot under it, and at a layer change whose two reference layers differ, a stitching via of another net within the limit that lands on the very islands under the trace on both layers (one that does not is named, and no legal one is a remark). For the board: islands of a filled pour that no copper of its net touches (open islands). A trace over a pour without its fill is not judged (the note names it). NOT_RUN when the board declares no pair and holds no filled pour. A remark, not a FAIL: the stitching distance has no source. | stitching via within 1 mm of the signal via | house, no source |
| PCB-DIFFPAIR | The differential pairs the file declares (`DifferentialPairs`), and nets that pair by name, `..._DP`/`..._DM` or `...D+`/`...D-`: trace lengths and the set of layers; for a declared pair also every signal path between two of its parts (connector pin to mux port, each port of a mux that takes the lane twice): the trace length between the two pads of one net against the length between the pads of the other net beside them. A length bump (a line leaves its straight run and comes back onto the same line, on one layer) on a stretch between two parts of a declared pair with no part of the pair between them fails where that stretch's lines would match within 0.1 mm without it and differ by more with it: the bump was set for a difference elsewhere (owner 2026-12-08, a bump on MON_RX1_N set for the branch to the mux's other port). The two lines of a declared pair touching or crossing on one layer fail (`pair_metric.py`'s crossings): a crossed pair is not a pair, however equal its lengths. | 1.5 mm; 0.1 mm for a bump's stretch | house |
| PCB-CLEARANCE | Gap between a trace or via and a trace, via or pad of another net on the same layer, and between a trace or via and the board outline. A gap within 0.0005 mm of the rule is rounding of the file's four decimals, not a finding. Pad to pad is the footprint's own geometry and is not judged. The two nets of a declared differential pair keep the pair class's `DifClearance` between them, also in a class with `PerformDRC="N"`: DipTrace's DRC checks it there. | the document's `DRC/LayClearances` value for the pair, else `TraceToTrace`, else the net-class clearance; between the nets of a declared pair, the class's `DifClearance`; the outline takes `TraceToTrace` | file. NOT_RUN when the file holds no clearance. |
| PCB-FAB | Every trace segment is at least the minimum width of its layer; every hole (vias, through-hole pads, footprint holes) at least the minimum drill; every hole's annular ring (from the hole's centre to the nearest edge of its land, minus the hole's radius) at least the minimum ring. Drill and ring take the strictest layer. A value within 0.0005 mm of the limit is file rounding. Does not judge current (PCB-WIDTH) or gaps (PCB-CLEARANCE). Note that DipTrace's own DRC skips these sizes when the board has `CheckSize="N"`. | `DRC/LaySizes/LaySize` `MinTrace`, `MinDrill`, `MinRing` (per layer, or one set with `DRC AllLayers="Y"`) | file. NOT_RUN when the file holds no `LaySizes`. |
| PCB-FABLIMITS | The board against its fab's published limits; the house standard is JLCPCB's (read 2026-12-01, 1 oz outer copper; "multilayer" values from 4 layers, "two_layer" ones for 1-2). Trace width; copper gap between traces and vias of two nets; a trace to an SMD or through-hole pad; pads of two different parts, of any nets (two pads of one net that touch are two parts placed on one spot, which no copper rule sees); a trace to a via's hole, a through-hole pin's hole, an unplated hole (hole edge to copper, on every layer); hole edge to hole edge where a via is one of them, and between pins of two parts; via drill, via pad and pad over drill; the annular ring of a through-hole pin; traces and vias to the routed board edge. A plated hole inside another pad of its part is that pad's thermal via and takes the via rules. A part's own pads and holes are its footprint's (PCB-LANDPATTERN). Connector pads may meet the edge by design and are not judged there. Vias the fab makes only at extra cost (JLCPCB: a drill under 0.2 mm, or 0.2-0.25 mm under a pad below 0.45 mm) are counted (`vias_at_extra_cost`), not findings. The board's own DRC values (PCB-CLEARANCE, PCB-FAB) do not stand in for these: a board drawn to 0.09 mm everywhere still puts a trace 0.18 mm from a via's hole. | JLCPCB multilayer: trace and gap 0.09 mm, via hole to trace 0.2, via hole to hole 0.2, pin hole to hole 0.45, pin hole to trace 0.28, unplated hole to trace 0.2, pad to trace 0.1, pad to pad 0.15, via drill 0.15, via pad 0.25, pad over drill 0.1, pin ring 0.15 (0.18 on 1-2 layers), copper to edge 0.2 | jlcpcb.com/capabilities/pcb-capabilities; the rules file's `fab` |
| PCB-LANDPATTERN | Every part with three or more pads sits on the land pattern its data sheet recommends, as the rules file records it (`land_patterns`). The recorded pads are laid on the part's by number: turned by any angle, mirrored or not, shifted, the best fit; every pad is then within the tolerance of its place and size, no pad is missing or extra. A via (or a through hole of the part) inside a pad sits at one of the places the data sheet gives for that pad, with its drill; when the data sheet's vias are not `optional`, every place has one. A pad with a recorded stencil has exactly those openings (`"pad"`: the pad itself, `"none"`: none). A part with three or more pads and no record fails, unless `land_pattern_exempt` gives the reason it has none. Two-pad parts take the IPC-7351 chip land and are not judged. Solder mask openings are not judged. | 0.01 mm | the data sheet's land pattern and stencil, recorded with its page |
| PCB-VIAINPAD | No drilled via (a static via, or a trace point where the layer changes; DipTrace drills nowhere else) has its copper in, or nearer than the limit to, a soldered pad: an SMD pad with a stencil opening. Solder runs down the drill and starves the joint; with no mask web between via and pad it runs over to the via. Vias in a pad whose data sheet land pattern gives it thermal vias are PCB-LANDPATTERN's. A via in a test point (a part of one pad without paste) is a finding as well: the probe lands on its hole. | 0.1 mm via copper to pad copper | house: solder-mask web |
| PCB-THERMAL | Every pad whose recorded land pattern gives it thermal vias: inside the pad grown by the margin, every copper layer holds only copper of the pad's net (no trace, via, pad or poured pour of another net), and each of the pad's vias meets copper of that net on every layer (a trace, a pad, or a pour island). | margin 0.15 mm | house: a thermal pad is stitched to its net's copper on every layer On the far outer layer a solder mask opening drawn on the board (`Top Mask`/`Bottom Mask` shape) lies over every via of the pad: the copper that carries the heat away is bare. |
| PCB-STUB | Each end of every trace lands on copper of its net on its layer: a pad, a via that is not the trace's own end via, another trace (the end's own width counted), or the poured copper of its net's pour (a tap into the plane). An end on none of these is a tail left behind when a via or a trace was taken away. | contact within 0.001 mm | house |
| PCB-APPENDIX | Copper with no electrical job, which PCB-STUB passes because its ends lie on copper of its own net. (a) A trace, whole or from one end, whose removal leaves every pad-to-pad connection of its net as it is: a dead end, a piece from a pad back to it, a piece between two pads of a part that other copper already joins, the second of two paths. A trace joins a pad or via where its centre line reaches it; copper that only grazes one does not stand in for the trace that enters it. Pieces are taken one after another, each judged with those before it gone, so of two paths between the same pads one is reported. A run of traces and vias that reaches a pour or plane of its net without passing a pad taps it and is not judged (a ground fan-out to a plane via). A piece whose copper lies wholly inside other copper (a trace's last bit run in to a pad's middle) adds none and is counted (`spare_inside_other_copper`). (b) The tip of a trace (its end plus half its width along its last segment) past the pad or via it ends on, touching no other copper of its net and no poured copper. (c) A drilled via that at most one trace reaches and that meets no pour and no copper of its net on a second layer. Each finding gives place, net and length. | overhang 0.01 mm; contact 0.001 mm | house: no copper without a job |
| PCB-PADENTRY | A trace that ends on a pad enters it through one edge: where its centre line crosses into the pad, its direction is square to that edge, its copper stays inside the edge's length (not across the corner) and it is no wider than the edge. A rectangular pad (rounded or not) has four edges; a round pad, and the round end of an oval one, are entered along the radius, the straight side of an oval as an edge; another polygon is judged on the angle to the edge crossed. At a corner the edge entered most squarely is taken. A trace that never leaves the pad (between the thermal vias of an exposed pad) is not judged; spokes are the pour's, not traces. A soldered SMD pad (with a stencil opening) fails; a through-hole pad is a remark (the gate is a REMARK when only those are found); an SMD pad without paste is counted (`unsoldered_pads_skipped`). | 10 degrees; the copper fits the edge within 0.01 mm | house |
| PCB-SLIVER | The poured copper as DipTrace saved it (`CopperPourFills/Fill`): every hatch line and island outline (`<P>`) is drawn with the pour's `LineWidth`, every spoke with its own width, so the copper is each island's region (inside its outline lines) grown by half a line. (1) The pour's line and every spoke at least the fab's minimum trace: exact, since nothing in the fill is narrower than its own line. (2) No needle or neck: where an island's region is narrower than the fab's minimum trace, the copper there is the pour's line alone over a room the fab could not etch, `LineWidth + trace_mm` wide at most (a ground strip one line wide between two traces' clearances, a tongue between a via's clearance and a trace's). Measured on the exact outline geometry: from every point of every island outline, 0.01 mm apart, along the inward normal to the opposite side of the same island (holes included). A thin stretch at least as long as that copper limit is a finding; a shorter one is a sharp corner narrowing to its point and is counted (`sharp_corners`); nothing else is set aside, however small. (2b) No neck the pour's lines make: where two parts of an island's outline face each other across no copper closer than the line is wide (a hole's waist where a pin's anti-pad and its neighbour's thermal gap nearly meet, run 89's L2/L3 between J12's and J13's contacts 3 and 4: 0.199 mm), the two lines overlap and join across the gap in a sliver; the cut through the middle of the gap, square to it, walked every 0.001 mm while it lies within half a line of the outline or on a spoke, must be at least the copper limit wide. A cut that reaches the pour's own hatch is no such neck. A `<P>` whose ends lie further apart than the line is a piece of a broken outline (DipTrace breaks some): it is drawn but never closed, the side its hatch lies on is the region's, and an island with such pieces takes its area from its hatch lines. (3) No island smaller than the pour's own `MinimumArea` or 1 mm2 (its outline's area plus half a line round it). A pour without its fill in the file is counted, not judged; the fab limit comes from the rules file's `fab` as for PCB-FABLIMITS, JLCPCB's when it names none. | JLCPCB `trace_mm` (0.09 mm on more than two layers, 0.10 on one or two); copper `LineWidth + trace_mm` (0.29 mm on the fixture's 0.2 mm pours); island 1 mm2 | jlcpcb.com/capabilities/pcb-capabilities; the pour's own `LineWidth` and `MinimumArea`; the island floor is house: smaller than an 0805 part's two pads, an island does no plane's job |
| PCB-PIN1 | Every part whose orientation matters carries a mark on its silk at pin 1. Judged: ICs (U), transistors (Q), diodes and LEDs (D, LED), crystals and oscillators of three pads or more (Y), polarised capacitors (a pad numbered "+", or a land pattern named polarised: IPC-7351 `CAPPR`, `CAPPA`, `CAPAE`, `CAPT`, `CAPMP`, or `ELEC`, `TANT`, `POLAR`, `RADIAL`, `CP_`): FAIL; connectors and headers (J): REMARK (the gate is a REMARK when only those are found). Pin 1 is the pad numbered "1" (a polarised capacitor's "+" pad first; else the first pad by number, `A1` of a USB-C receptacle); a two-pad diode, LED or capacitor may be marked at either pad, as the board file does not say which is the cathode or plus. A mark is a silk line, a segment of a polyline, a polygon, a dot (obround) or a silk text "1" or "+", of the part's footprint or drawn on the board, on the part's side, that lies within the reach of pin 1, is clear of every pad (the document's `SilkClearance`) and tells pin 1 apart: for the half turn, and for the quarter turns when a quarter turn maps the pad layout onto itself, it lies nearer pin 1 than the pad pin 1 turns into and the silk holds no twin of it turned so. A body outline as symmetric as the pads marks nothing; a chamfer or notch of it at pin 1 does. | reach 1.0 mm; twin 0.1 mm; nearer by 0.05 mm | house; the fixture's run 89: 28 parts without a mark |
| PCB-POUREDGE | Copper of a pour's net stands wholly inside the pour's saved fill or wholly outside it, and no copper lies in a keep-out. The fill's copper is its hatch lines (round ends) and island outlines, each the pour's line wide. (a) A drilled via of the pour's net that meets the fill keeps its ring the margin inside the copper's edge (sampled in 48 directions); one across the edge takes a bite out of the pour (the fixture's stitching vias beside the M3 holes' keep-outs); one wholly outside is joined by its trace. (b) A trace of the pour's net whose centre line runs on the fill keeps its whole width on it, sampled every 0.02 mm at five points across: partly out for longer than two of its widths, it runs along the pour's edge; leaving the pour across its edge takes about one width and passes. (c) No trace, via or poured copper lies in a Route Keepout of its layer (`LayId`; every layer with `AllLayers="Y"`): DipTrace 5.3 writes no flags on a board's route keep-out, which keeps out traces, vias and pours alike. | margin 0.05 mm; 2 trace widths; 0.001 mm into a keep-out | house |
| PCB-VIAJOINT | A trace that ends on a via ends at its centre, and a via a trace runs over sits on the trace's centre line (R62 on the fixture's run 94: the via off the trace's end). Every point of a trace of the via's net inside the via's ring is judged, and a trace that runs over the via's centre without a point there; a T junction at the centre passes; a trace that only grazes the ring is not judged. A via and a via mark on one spot are one via. | 0.01 mm | house |
| PCB-JOGS | No needless bends. A zigzag, two consecutive bends of a trace that cancel (the runs before and after them parallel, on the same layer) over an offset under the limit, fails ("лишние петляния" at the QSOP fan-outs). A trace more than twice, and 2 mm longer than, the shortest 0/45/90 path between its two ends is a remark: whether the board forces the detour is not in the file. Segments under 0.05 mm are rounding; the nets of differential pairs, whose meanders match their lengths, are left out (PCB-DIFFPAIR, PCB-PAIRFANOUT). | offset 0.5 mm; detour factor 2 and 2 mm | house |
| PCB-REFDES | Every part with pads shows its RefDes on the silk of its side, not only on the assembly layer (whose text prints over the pads of a review PDF); placed in the file (Align Position); readable as PCB-SILK reads it (high enough, not upside down, not mirrored on the top side); clear of every pad and hole; its letters under no part's body, its own too (the part's assembly drawing; a part without one is not judged); on the board. | 0.8 mm high; the document's `SilkClearance`, else 0 | house; the marking is read as DipTrace draws it (its own PDF of Rev I run-m27, 149 texts): the offset in the board's frame and the text at the marking's own angle, whatever the part's angle, bottom side not mirrored, `Vert="Bottom"` = descent line 0.243 mm/pt under the middle of the letters |
| PCB-PAIRFANOUT | Where a differential pair passes through a part (an ESD array, a series resistor: each of its two pads joined by traces on two sides that lead on to the pair's coupled run or to another part), each line's uncoupled stretch at the part, from the last coupled run before it to the first after it (or to the next part; a segment counts up to the point where the other line comes beside it, so the longer outer line of a bend or a via pair set further on is not the part's fan-out), is no longer than TI's break-out (a three-pin ESD part on a 0.5 mm pair, SOT-723 pins 0.8 mm apart with its ground pad between the lines, takes about 2.2-2.5 mm per line), the two lines' alike, every bend in it a turn of 45 degrees at most, and one oblique run per side (one 45 degree jog toward the pad; oblique to the pair's own direction where that side joins it, so a part set at 45 degrees is judged like any other). Coupled: a segment parallel to one of the other line at the pair's pitch within 0.05 mm, or closer, down to a declared pair's own gap rule (a pair necks down between the holes of a connector). The pitch is the widest spacing that holds a fifth of the pair's parallel length. Pairs as PCB-DIFFPAIR finds them. | 6.35 mm uncoupled per line; 0.1 mm between the two lines; 45 degree turns | TI SPRAAR7J (High-Speed Interface Layout Guidelines, 2023) 3.3 (pairs symmetric and parallel; deviations as short as possible, "package break-out must occur within 0.25 inches": 6.35 mm), 3.10 (parts on a pair placed symmetrically), 3.11 (bends over 135 degrees), 3.13 (ESD parts that allow flow-through routing); the 0.1 mm is house |
| PCB-SPACING | No part stands under another's body on its side: a pad of it inside the box of the other part's assembly drawing (C46 and C50 under the USB-A sockets, owner 2026-12-18). No pad comes within 0.25 mm of another part's body outline, and no part's body outline nearer another part's on its side than the fab's published minimum for the two packages, in both assembly modes (owner 2026-12-20: "по минималке разрешенной jlc"; JLCPCB's table, jlcpcb.com/help/article/minimum-spacing-for-smd-components, read 2026-12-20, kept as `part_spacing_mm` in the fab limits: chip-chip 0.15-0.35 by size, chip-SOT 0.2, chip-SOP 0.4, chip-QFP 0.5, chip-QFN/BGA 1.0, SOT-SOT and SOT-SOP 0.4, SOP-SOP 0.5, QFN with anything 1.0, QFP-QFP/SOP 1.25, QFN/QFP-BGA 1.5, BGA-BGA 2.0); a pair the table does not name, or a part whose package cannot be told, keeps 0.25 mm. The package comes from the pads and the outline's box, never from names: two SMD pads are a chip by body length (up to 1.3 mm 0201/0402, 2.4 mm 0603/0805, 3.6 mm 1206), two facing rows of pads SOT (up to 8 pads, body up to 3.6 mm) or SOP/SOIC (pitch up to 1.3 mm), pads on four sides at a pitch up to 0.8 mm QFN (pad centres inside the outline) or QFP (outside), a full grid of equal square pads BGA; through-hole parts, four pads in a square (crystals, LEDs), two rows with a pad under the body (DFN, modules) and parts at an angle are not told. A rules file's `"fab"` without `part_spacing_mm`, or `"fab": "none"`, leaves 0.25 mm for every pair. The finding names the classes and the source of its limit. Distances are from the outlines, not from the lands (owner 2026-12-20): a round body is its circle, a closed outline is the body's area, so a body inside another's overlaps it. A part without an assembly drawing is not judged (`parts_without_body`); a pair already reported by a pad is not reported again. Hand soldering is the default: the pads of two parts on one side keep 1.0 mm apart, 1.5 mm beside a connector (RefDes J, P, X, CN, CON, USB) or a module (WROOM, WROVER, MODULE, PICO in its pattern or value), room for an iron's tip. The rules file's `"assembly": "machine"` asks for machine assembly: then two parts whose courtyards overlap (the box round the part's pads grown by 0.25 mm, IPC-7351's nominal excess) are a remark, with the gap between their nearest pads. The placer keeps the same gaps. |
| PCB-DECOUPLING | Every capacitor between a supply net and ground (RefDes C, two pads) stands at a pin it serves: its supply pad within 2 mm of a pad of the same net of a part with three pads or more (an IC, a transistor, a connector) or of an inductor (a regulator's output capacitor belongs at its coil), a through-hole (electrolytic) one within 25 mm; and a ground via or ground through-hole pad within 1 mm of its ground pad. A supply net is one the rules file gives a current, or one named +..., VCC, VDD, VBUS, VIN, VBAT. Sources: RAG `pcb-layout` ("Decoupling caps within 2 mm of IC power pins. Via to ground within 1 mm of cap ground pad."), RAG `adc-dac` ("10-100uF electrolytic within 25mm"); the owner's review of 2026-12-16. | The supply runs into the capacitor's pad and from there on to the pin: every path of the net's copper from the pin to another part's pad (not a protection part's, not the pin's own part's, not a capacitor's) passes the capacitor's pad, two traces that meet inside the pad meeting through it; a net with a pour of its own is not judged so (a reviewer, 2026-12-18: "а чо он не кладет конденсаторы прям на дорожки?").
| PCB-NOISE | No signal beside a converter's switching node. The node joins an inductor (RefDes L, two nets) and an IC or a transistor; the inductor's other end is a supply (by name, by the rules file, or a net with 0.47 uF or more to ground), and the node has no capacitor straight to ground (a filter's inductor and an RF match have one). Its copper is its pads, traces and poured islands. Every trace and via of another net on the same layer keeps the distance, but ground, the supplies and the converter's own nets (on one of its pins, or behind a two-pin part on the node). A net with a pad nearer than that keeps as far as its pad: the rest is the placement's. Other layers are not judged: a plane between shields them. | 2 mm | house; a reviewer of the fixture, 2026-12-23, on EN_C1 laid between the pads of L1 (run-m42k, 0.21 mm off BUCK_SW): only power belongs round so noisy a node |
| PCB-MAINS | Only with `"mains"` in the rules file (docs/DESIGN_RULES.md): pads, traces, vias and poured copper of its nets keep `gap_mm` from every other net on whatever layers the two lie, and `between_mm` on one layer from wire to wire and from the earth to the mains side, measured straight, a slot giving no allowance. Two pads too near are the placement's, or the part's own; a trace of such a pad may come as near as the pad. Of each pair of nets the worst place is told. A rule that cannot be used fails here and stops the router. Copper of no net is not judged. Cut-outs are judged as keep-outs by PCB-POUREDGE. | the rules file's | the designer's standard (IEC 60664-1 and the product's own) |
| PCB-PROTECTION | A protection part (TVS, ESD array, by its value) stands on the way from the connector to the load: on each contact's shortest copper to the nearest part of three pads or more, the part's pad is no more than the limit of copper off that way, for a surge takes the way past a stub. A part guards the connector nearest to it by copper, within 20 mm; farther off it guards a rail and is not judged. Of several parts on a line the nearest to the contact's way counts. The supply pin of an array is its reference, not a line it protects. A net with a pour is not judged. On a supply a finding fails, on any other line it is a remark (owner, 2026-12-20: on a prototype the ESD parts are not worth the trouble). | 1 mm of copper | house; the fixture's D11 in run-m42k: 4.3 mm off the way J1 - Q2 |
| PCB-3DMODEL | Every file a part's `<Model3D Type="File">` names is a `.step` or `.stp` file beside the board (its file name, as `mcad_bridge.read_parts` resolves it); one finding per missing file, naming the parts that use it. `evaluated`, `required`: the files named. The gate appears only when the board names at least one model file; a board without one has no PCB-3DMODEL in its results (nothing judged is not a PASS). A remark gate (`blocks=False`) for now: the reference board names a `.stp` for its USB socket that does not ship beside it, and whether a missing model file blocks is the owner's decision. | | file |
| PCB-IR-DROP | The DC voltage drop of each case in the rules file's `ir` list (`{"from": "J1.1", "to": "U2.1", "current_a", "copper_um": {"<layer>": um}, "resistivity_ohm_m", "alpha_per_c", "reference_c", "temperature_c", "cell_mm", "plating_um", "layer_depth_mm": {"<layer>": mm}, "max_drop_v"}`, the last two layer maps and `plating_um` needed only when the path holds a via) through `copper_solver.solve` on the net's copper, its pours computed first (`pour_fill`). A case the solver finds no copper path for is a finding ("open path"); a solved drop above `max_drop_v` is a finding. A case with a missing input is not judged and the gate is NOT_RUN with the solver's note (unless another case fails); so is the gate without numpy. An unknown key or a value of the wrong type is a rules finding. Each case's drop, resistance and `evaluated`/`required` are in `numbers.ir`. The gate appears only when the rules file has a nonempty `ir` list. | the case's `max_drop_v` | the author's case: inputs without defaults |
| PCB-NETLIST | The board against its schematic (`--schematic`). Every part of the schematic is on the board (a part the rules file names under `no_footprint` is schematic-only by decision); a board part with connected pads is in the schematic (an unconnected one, a fiducial or mounting hole, is only counted); values are equal; no two board components share a RefDes. Connections are compared as groups of pads, each pad by RefDes and pad number (the schematic pin's pad through its footprint): every group the schematic joins is joined exactly so on the board, and the board joins no pads the schematic leaves apart. A hierarchical schematic is read flat: a hierarchy block's pin and its connector in the block's sheet are one net (linked by the pin's `PadId`, the connector's part Id; by name when that is missing), and neither is a part. A board pad no schematic pin stands for (the partner pad of a flow-through line the part joins inside) is left out. Net names are not compared: a renamed net is the same circuit and is only counted (`renamed_nets`). A net that joins fewer than two pads joins nothing and is left out. A resistor, inductor or ferrite bead (RefDes R, L, FB) with two pads placed end for end is the same circuit and is only listed (`swapped_unpolarized`); a capacitor, diode or any other part is not, since some are polarised. | | file. NOT_RUN without `--schematic`. |
| PCB-NATIVE | The evidence of `python -m diptrace_mcp.pcb_native_acceptance run` in the given folder (`result.json`, `evidence.json` or `*.native-evidence.json`): the run is complete, was made on this file (the file it opened, or the file DipTrace saved after its DRC) and has a pour refill step. The DRC: `drc_status` `pass`; or, when the run could not read DipTrace's drawn message (`review_required`) and the file judged is the one DipTrace saved, that file's own record of the DRC, `DRC/DRCDone` `Y` and no `DesignErrors`. Errors listed in the saved board fail the gate whatever the run says. | | measured |

## Rules file

One JSON file per project (`--rules`, or a `Design rules:` line in `PCB_BUILD.md`).

`schematic` is the contract for SCH-RULES: a list of requirements, each with the data
sheet it comes from in `why`. A design review writes them once; from then on no edit can
break one unnoticed. Three forms:

```json
{"schematic": [
  {"pin": "U8.7", "net": "GND", "why": "CHG low: default USB current, TPS25810 table 3"},
  {"pin": "U2.12", "net": null, "why": "test pin, leave open, data sheet 3.1"},
  {"between": ["EN_C1", "GND"], "value": "100k", "min": 1, "max": 1,
   "why": "EN must not float, TPS25810 7.3.3.8"},
  {"part": "U15", "value": "TLV803EA29DBZR", "why": "2.93 V threshold under the 3.27 V rail"}
]}
```

- `pin`: RefDes, a dot, and the pad number or the pin name. The pin must be on exactly
  this net; `null` means it must be marked not connected. A pin that does not exist fails.
- `between`: two-pin parts with one pin on each net, counted. `min` defaults to 1, `max`
  to none.
- `part`: the part's value field. For a part whose exact type decides whether the circuit
  works (a threshold option, a logic-level transistor).
- A `value` is compared as written, ignoring case, spaces and a trailing unit letter
  (`100n` is `100nF`, `5k1` is `5.1k`); it is not converted (`0.1uF` is not `100nF`). It
  may be the whole field (`10uF / 10V`) or its first word (`10uF`; `18pF` of `18pF C0G`).

`impedance` is read by the router only (no gate judges impedance): `{"height_mm": <an outer layer to the
plane under it>, "er": <the dielectric's>, "copper_oz": 1, "nets": {"<name or pattern>": <ohms>}}`. A net of a
differential pair takes the number as the pair's differential impedance and gets its width and gap, any other
net its width to the plane; IPC-2141A's surface microstrip formulas, so these nets stay on the outer layers.

`reference_planes` optionally limits PCB-REFPLANE to particular pours:
`{"reference_planes": {"L2": ["GND"], "L3": ["GND"]}}` on a stack named
Top/L2/L3/Bottom. Keys are the exact names of **adjacent reference layers**, not
signal layers. Include each layer used as a reference by a routed outer pair,
with a nonempty list of exact net names. Missing required names, ambiguous or unknown
layer names and malformed lists fail. A VBUS pour cannot fill a GND gap in that example.
Omitting the option retains the geometry-only check against any poured net.
This check adds the unsupported lengths of connected segments (conservatively, all
arms at an explicit junction) and uses the narrowest width over the gap. It samples
the fill, not electrical connectivity of each island, impedance or return-current quality.

`no_footprint` is a list of RefDes that are on the schematic only, by a recorded decision
(an interface that is documented but not fitted). SCH-PADS lets these through and names
them in its numbers; a name that is no part of the schematic fails.

`joined_inside` is a list of RefDes whose `InternalConnection` pad groups are one piece of
metal by the data sheet (a connector's shell tabs). PCB-UNROUTED joins those pads without
copper; a name without such pads fails.

`clockwise_footprints` is a list of footprint names whose data sheet numbers the pads
clockwise; SCH-PADS does not call these mirror images.

`fab` names the fab whose published limits PCB-FABLIMITS holds the board to: left out, JLCPCB's; `"none"`, no fab (the gate does not run); or an object with the same keys as `JLCPCB_LIMITS` in `board_gates.py` (`trace_mm`, `space_mm`, `via_hole_to_trace_mm`, ...; a value may be `{"multilayer": x, "two_layer": y}`; a key left out is not checked).

`land_patterns` holds, per package, the land pattern its data sheet recommends (the
"example board layout" and "example stencil" pages), in the data sheet's own axes and
pad numbers, with the page in `source`, and the parts that use it. A group of pads is
`numbers` (`"1-17"`, `"18-21,43"` or a list), the first pad's centre `at`, the step
`pitch` to the next, `size` [x, y]; optionally `paste` and `thermal_vias` (`drill`, `at`
places, `optional` when the data sheet calls them so). `land_pattern_exempt` maps a RefDes
to the reason it has no data sheet land pattern (a house solder jumper):

```json
{"land_patterns": {"TI RUA0042A": {
  "source": "TMUXHS4412 SLASEW5A pp. 27-28: RUA0042A example board layout and stencil",
  "parts": ["U29"],
  "pads": [
    {"numbers": "1-17", "at": [-1.65, 4.0], "pitch": [0, -0.5], "size": [0.6, 0.25], "paste": "pad"},
    {"numbers": "43", "at": [0, 0], "size": [2.05, 7.55],
     "paste": [[-0.56, 2.925, 0.92, 0.97]],
     "thermal_vias": {"drill": 0.2, "optional": true, "at": [[0, 0], [0, 3.525]]}}]}},
 "land_pattern_exempt": {"JP1": "house solder jumper, no data sheet"}}
```

`nets` holds the currents for PCB-WIDTH, one for every supply net of the board (a supply-named net
left out fails). Net names may be shell patterns; `copper_oz`
defaults to 1 and `temperature_rise_c` to 10. A number is the current of the whole net.
An object says where the current comes in and where it goes, pads as `RefDes.pad`; `amps`
is the most the net carries at once and defaults to the sum of the loads. `width_mm` in the
object is for the router alone: it lays the net at least that wide; the gate judges by current:

```json
{"copper_oz": 1, "temperature_rise_c": 10, "nets": {
  "VBUS*": 1.5,
  "+5V": {"amps": 3.0, "from": ["Q2.5"], "to": {"U8.3": 1.8, "U11.1": 0.7, "U3.3": 0.7}}}}
```

Without `from` and `to` a 0.2 mm tap to a pull-up resistor fails like the trunk would, and
so does the last half millimetre into a 0.2 mm pad.

## Poured copper

The gates that read a pour's copper (PCB-UNROUTED, PCB-WIDTH's load paths, PCB-POUR, PCB-REFPLANE,
PCB-THERMAL, PCB-STUB, PCB-APPENDIX) read it in the form DipTrace saves after Objects > Update All Copper Pours
(`CopperPourFills`): hatch lines, each tagged with its island, and the spokes into thermally
relieved pads. They judge the copper saved in the file when it is there and fresh. makePCB pours
the copper itself (`pour_fill.py`, about a second for a 4-layer board) when a poured pour has no
fill in the file, when PCB-POUR finds the saved fill stale, or when `--refill` (API:
`run_gates(path, refill=True)`) asks for it, so a board is judged the moment its traces change,
without the refill in the CAD. Every gate that read the copper says which in `pour_fill`: `saved`,
or `computed:` and why. PCB-SLIVER always judges the fill saved in the file, the copper DipTrace
would send to the fab, by its island outlines, which computed copper does not carry.

The copper is computed by the pour's own settings (`<CopperPour>`: `Clearance`, `LineWidth`,
`Priority`, `Spoke`, `SpokeWidth`, `SMD_Separate` with `SMD_Spoke` and `SMD_SpokeWidth`,
`ViaDirect`, `IslandRegion` with `MinimumArea`, `IslandConnection`) and by DipTrace's behaviour
measured on a 4-layer board it refilled (13 poured pours): the pen that draws the pour is
`LineWidth` wide, so no copper is narrower; the copper reaches the pour outline itself and keeps
`Clearance` plus 3.4 um from copper and holes of other nets (`BoardClearance` is not applied with
`SnapToBoard="N"`); a pour keeps clear of the whole outline of every pour of another net that pours
before it, poured or not (lowest `Priority` first, the smaller outline first on a tie); keepouts on
the layer stay bare; islands are the parts of copper that touch, also through a sliver no hatch
line crosses; `IslandConnection` takes away the islands no copper of the net reaches directly or by
a spoke, `IslandRegion` the islands whose copper is under `MinimumArea`; a thermally relieved pad
gets a spoke along each of its own axes whose end copper covers. On that board the computed copper
matched DipTrace's to 0.9986 of the area where the pen goes (intersection over union, per pour
0.994 to 1.000) and to 0.995 of its hatch lines; every gate gave the same findings with either
fill except one PCB-REFPLANE gap measured one 0.05 mm step shorter. On an earlier save of the board,
one PCB-STUB end lay on a computed hatch line 0.09 mm long where DipTrace drew none.

A KiCad board is DRC-checked by KiCad; with `--refill` its zones are refilled by KiCad's DRC
first (`kicad-cli pcb drc --refill-zones`, KiCad 9). Altium and EasyEDA boards are converted
into a KiCad board and take the same path.

## How the files are read

A trace point's `ViaStyle` is the style a via there would take, not a via: DipTrace writes it on
points where nothing changes layer and draws no via there. A via is drilled at a point where the
trace changes layer, and at a trace end where copper of its net on another layer meets it (an SMD
pad, another trace's end). A pour of its net under the end is not enough: DipTrace drills no via
there, and on the KVM board its refill poured other nets' copper right over seven such marks that
an autorouter had laid as taps into a plane; a tap needs a static via. A trace of one point (a via
with no segment) is dropped by DipTrace when it loads the file. Marks DipTrace does not drill are no copper for any gate
(`via_marks_not_drilled` in the reader's numbers); counting them filled every layer with phantom
vias and reported 361 shorts on the KVM board that DipTrace's DRC never saw.

- Schematic: Y points up. A part is flipped in its own frame, then turned
  counter-clockwise by `Angle` radians (checked on wire ends that sit on pin tips of
  turned parts and of flipped parts; none at hand was both, and the gates that use
  symbols report how many are). `Sheet="n"` is the position of the sheet in the list.
- Symbol shapes `Line`, `Polyline`, `Rectangle` and `Polygon` are read as their outline,
  rectangles and polygons as areas. Every other shape (`Arc`, `Obround`, `FillObround`,
  `Arrow`, ...) is read as its bounding box; each gate that uses symbols reports how many.
- Board: a pad is turned counter-clockwise by the component's `Angle` radians. DipTrace's
  own PDF export of the reference board shows all 49 pads of its quarter-turned parts
  there and 34 with the opposite sense. A bottom-side component is mirrored in X first;
  that follows this repository's adapters and no native board with bottom-side parts was
  at hand, so the count of such components is reported with the gates that depend on it.
- Copper drawn on a copper layer (a board `<Shape Layer="Signal/Plane" LayId=...>`: a polygon or
  filled rectangle as its area, a line, polyline, rectangle outline or arc as a line of its width,
  an obround as a capsule) is copper of its `NetId`'s net, or, without one, of the copper it
  touches. Every gate that judges copper sees it: PCB-UNROUTED (it joins what it touches, and a
  shape that joins none of its net's pads is loose copper), PCB-CLEARANCE and PCB-FABLIMITS (as a
  trace, also against pads), PCB-POUREDGE (in a keep-out; DipTrace's DRC: run 103's ground
  rectangle under U11 in seven keep-outs), PCB-STUB and PCB-APPENDIX (a trace may end on it, and
  tapping it is tapping a plane), PCB-THERMAL (under a thermal pad), PCB-POUR (in stale fill). It is
  no part's pad: PCB-SILK lets silk cross it as it crosses a trace, and the part gates leave it out.
- A trace point carries the layer and width of the segment that ends in it and the via on
  it. A marking offset is in board axes and does not turn with the component.

## What the gates do not see

A gate never passes what it could not measure in silence; it reports the count or fails.

- The netlist gates know no data sheet. SCH-DRIVE trusts the pin types of the library
  symbols; a symbol drawn with every pin `Passive` passes it. What a part needs beyond
  that (straps, pull-ups, decoupling, configuration pins) is checked only where the
  project's contract says so: SCH-RULES is as complete as the review that wrote it.
- SCH-PADS checks that pins and pads match each other and that the pad numbers run the way
  DipTrace's do, not that the footprint matches the part's package. A connector whose pads
  stand in a row can be a mirror image and pass: compare it with its drawing.
- A marking whose `Align` is not `Position` is placed by DipTrace; its place is not in the
  file. SCH-TEXT, SCH-LABEL-OWNER and PCB-SILK report the count of such markings.
- Pin numbers are not modelled (count reported). Pin names are assumed to start 1 mm
  inside the body from the pin; the distance between the lines of a note is assumed to be
  0.52 mm per point. Texts in a TrueType font use the vector font's size.
- Copper computed by makePCB fills a hatched pour (`Type="Hatch"`) solid and takes a copper
  shape in a pattern for no obstacle. At a sharp tip of the copper it may keep a hatch line a
  few hundredths of a millimetre long that DipTrace leaves out, or the reverse. PCB-POUR finds a
  stale fill only by copper of other nets laid into it; copper taken away since the refill is
  not seen, and the saved fill is judged. PCB-SLIVER counts a pour without its saved fill and
  does not judge it. Whether DipTrace's own fill keeps its clearances is its own check, which
  is what PCB-NATIVE is for.
- Trace arcs are read as chords and reported. No sample of a mirrored board text was at
  hand: the attributes `Mirror`, `Mirrored`, `TextMirror`, `Flip`, `HorzFlip` on a text
  are taken as "mirrored".
- Not gated at all: via-in-pad, courtyard overlap, pour-to-copper clearance, impedance.
