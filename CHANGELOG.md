# Release notes

## Unreleased

- Router, whole boards: `--plan`, `--plane-nets` and `--relay` plan all nets together, lay
  each again among the others and finish the board as a whole (docs/ROUTER.md). The search
  has a C core with the same results as the Python one.
- Router: a pair whose lines ran apart is laid again as a pair among the finished copper, and
  the steps after it keep the two lines together.
- Router: supply capacitors are joined source, capacitor, pin; a source's links carry its whole
  current; pins of one net in a row share one bar, fine pins a bar with a finger each.
  `width_mm` beside a net's `amps` asks for more width than the current needs. A supply
  with no way at full width narrows in steps and is widened again wherever there is room.
- PCB-NOISE: no signal within 2 mm of a converter's switching node on its layer. The router, its plan
  and the steps after it keep signals off the node by themselves.
- PCB-PROTECTION: a TVS or ESD part stands on the way from the connector to the load, no more than 1 mm
  of copper off it; on supplies a failure, on data lines a remark.
- PCB-DECOUPLING: a TVS between the connector and the supply capacitor is no load passed by.
- Router: nets are ranked by the parts they join, and a pull-up, an LED line or a plain signal
  makes room for a supply before the supply narrows. A supply keeps one width from pad to pad,
  with a neck only at a pin that takes no wider.
- `makepcb-spice verify-route` judges each narrow run by its own voltage drop. Runs with wide
  copper between them were added up before and called too hot.
- New: `makepcb-refdes` places all part names on the top silk at once. No name
  stands on a body, its own part's too, and PCB-REFDES fails a name whose letters a part covers.
- New: `makepcb-diptrace-easyeda board.dipxml schematic.dchxml --out project.epro2` converts a
  DipTrace board and its schematic into one EasyEDA Pro project. The project is read back and
  compared with both sources before it is kept; what cannot be carried over stops it, what is
  drawn otherwise is listed. With `--editor` the installed EasyEDA Pro 4 imports it in a hidden
  window, pours the copper, runs its DRC and its own netlist is compared too (`.eprj2`).
- New: `makepcb-kicad-easyeda board.kicad_pcb --out project.eprj2 --editor easyeda-pro.exe` converts a KiCad project,
  board and schematic, into one EasyEDA Pro project. EasyEDA's own KiCad importer draws it from prepared copies, so that
  `PWR_FLAG` no longer joins nets, a hierarchy stays one schematic and keep-outs inside footprints are kept; the result is
  compared with the board and with KiCad's netlist before it is kept. Net classes keep their own clearances, differential
  pairs and the rules of a `.kicad_dru` go over as EasyEDA's rules, blind vias keep their layers, copper that joins pads
  inside a footprint becomes bridging copper. What the importer draws otherwise than KiCad (pads, tracks, copper shapes,
  pours, keep-outs, holes, outline) is drawn anew from KiCad's file. Projects of KiCad 5 with their `-cache.lib`, projects
  with several top sheets, and boards with doubled designators or different footprints of one name are taken too. With
  `--editor` a pad that only EasyEDA's pour leaves open gets a short track over KiCad's copper.
- New: `makepcb-easyeda-kicad project.eprj2 --out folder` converts an EasyEDA Pro project (`.eprj2`, `.epro2`, `.eprj`,
  `.epro`) into a KiCad 10 project: sheets, board, symbol and footprint libraries, net classes and custom rules. KiCad's
  netlist and the board as KiCad saves it are compared with the source before the folder is kept, and the report holds
  KiCad's own check of both.
- EasyEDA Pro: vertical pins of `.epro2`/`.eprj2` symbols point the right way, a board with several schematics in one project
  is read with its own, a flag without a name of its own takes its symbol's, footprints changed on one board are read in the
  new formats too, copper drawn as a path is read as tracks, and an outline of pieces shorter than 0.13 mm is read whole.
- KiCad boards: a custom pad is read as the true outline of its figures, a zone with its holes, a circle written as an arc
  whole, and a round pad by its first size; a hole with a mask opening and no copper is only a hole.
- `--editor` lists the pours the editor left without copper as `pours_without_copper`.
- `makepcb-diptrace-easyeda`: a part of several sections and a part that only the board has no longer count as a "Netlist
  Error" in EasyEDA's DRC; what it still reports is a difference between the sheets and the board, listed in
  `source_sheets_and_board_differ`. A pour's distance to the board's edge stands in the table's row for the edge; it stood
  in the row for cut-outs alone.
- EasyEDA Pro boards: blind and buried vias are read with the layers they join. KiCad boards: the same, and a teardrop is
  read as it was poured.
- EasyEDA Pro: the corner of a rectangular pad is read and written as a percentage, as the editor draws it (it was taken
  for a length). Holes off the middle of their pad and unplated holes are read from `.epro2`/`.eprj2` too, and a pin that
  lies off the sheet's grid is joined to its wire.
- `makepcb-diptrace-easyeda --editor` pours twice: a pour inside another got no spokes to its through-hole pads.
- EasyEDA Pro boards: a pad drawn as a polygon is read where it lies. Its outline is kept in the
  footprint's frame and was shifted by the pad's place before. Rounded rectangular pads are read
  with their corners, and holes without copper are read as holes.
- PCB-SPACING: two parts' body outlines keep JLCPCB's published minimum for their
  package pair (chip, SOT, SOP/SOIC, QFP, QFN, BGA; jlcpcb.com/help/article/minimum-spacing-for-smd-components,
  read 2026-12-20), told from the pads and the outline, not from names; a pair the table does not
  name or a part it cannot class keeps 0.25 mm. The table lives in the fab limits as `part_spacing_mm`.
- PCB-SPACING: a part's body outline (its assembly drawing, a round body as its circle) keeps
  0.25 mm off another part's on its side; two bodies that overlap or touch with every pad
  clear of them now fail the gate. `parts_without_body` counts the parts it cannot judge.
- Router: without a rules file a supply net at the house default width is no longer
  laid narrower (into a narrow pad, at a halved fall-back width, or in a capacitor
  chain). PCB-WIDTH fails such a segment and the route guard then rejected the whole
  plan; the connection is now left open and the rest of the plan stands.
- PCB-WIDTH, without a rules file: a supply net may neck down within 1 mm of a pad
  too narrow for the default width (before, such a pin had no legal trace: PCB-PADENTRY
  forbids the wide one). The router lays that neck and the full width beyond it.
- PCB-DIFFPAIR fails a declared pair whose two lines touch or cross on one layer
  (`pair_metric.py`); before, equal lengths let a crossed pair pass.
- PCB-RETURNPATH, a remark gate on the filled copper (`return_path.py`): clearance
  holes merged into a slot under a pair trace, a layer change without a legal
  stitching via, open pour islands. Plain gaps stay PCB-REFPLANE's.
- PCB-3DMODEL, a remark gate for now: every file a part's `<Model3D Type="File">`
  names is a STEP file beside the board (`mcad_bridge.read_parts`). It appears only
  when the board names a model file.
- PCB-IR-DROP: the rules file's `ir` cases through the DC copper solver, each drop
  against its `max_drop_v`; a case with a missing input leaves the gate NOT_RUN. It
  appears only when the rules file has `ir` cases.
- `makepcb --presentation-of ORIGINAL`: SCH-PRESENTATION (same circuit, symbols and
  drawn wires) and SCH-PRESENTATION-REVIEW (frames and descriptions for a human)
  on a presentation-only edit, run on the file the CAD saved and re-exported.
- `--rule-deck PATH...` on the planning CLIs (router, cleanup): the author's rule
  files hashed before planning and `<out>.evidence.json` written beside the plan
  (`Plan.evidence`, `evidence.py`).
- Coverage counts (`evaluated`, `required`) from PCB-STUB, PCB-FAB, PCB-VIAINPAD,
  PCB-DIFFPAIR and PCB-REFPLANE, read by the evidence envelope. PCB-CLEARANCE,
  PCB-FABLIMITS, PCB-VIAS, PCB-THERMAL and PCB-WIDTH report none yet, so an
  envelope that requires them is refused.
- MCP tools over the route action catalog: `observe_route`, `enumerate_actions`,
  `simulate_action` (the policy's strict JSON choice, through the selector),
  `verify_candidate`, `apply_verified`.
- Opt-in, not default (docs/ROUTER.md): reference search, diagnosis of open
  connections, global soft guide, scoped repair, incremental check, action catalog,
  grid job and H/V/Z sweep backend with negotiation, polish operators; also the
  control boards, bench runner, native readback and DRC, ECAD/MCAD bridge, DC copper
  solver, SPICE screening and physics profiles as Python modules.

## 0.3.1

- EasyEDA Pro 4: an `.eprj2` is read from its save history, which is what the editor
  itself opens. The tables beside it go out of date with the first save, so 0.3.0 could
  read an old board there and its edits did not show in the editor. A proposal is now
  added to the copy as one more save on top of the editor's own.
- `makepcb-easyeda-apply` writes `.epro2` archives too. Routed arcs and regions are read
  from `.epro2` and `.eprj2`.
- `makepcb-easyeda-apply` writes beside `--out` and replaces that file only when the copy
  reads back right. The source named by another path (a hard link, a second mount) is
  refused: it could be damaged before.
- Read as the editor does: a part stands on its footprint's origin, the default design
  rule is the one marked so, and the markings of a moved part turn with it.
- PCB-NETLIST leaves out schematic parts the EasyEDA project marks "Convert to PCB: no".

## 0.3.0

- EasyEDA Pro projects are read here, without KiCad: the `.epro` export, the editor's
  own `.eprj` database and the `.epro2` archive of editor 3. `makepcb project.eprj`
  runs the schematic gates on the sheets and the board gates on the board, with
  PCB-NETLIST comparing the board with the sheets of the same file. `project.eprj#PCB2`
  names one board of a project wherever a board path is taken (cleanup, router,
  placement, impact, `makepcb-spice`, MCP). Read from a board: parts on both sides,
  tracks and arcs, vias, pours, copper fills, regions that prohibit routing, declared
  differential pairs, the clearance and the least track width. Not read: the poured
  copper saved in the file, cut-outs, net classes, blind via spans, hierarchy blocks,
  buses and no-connect marks. SCH-WIRE-FORM is NOT_RUN on such a schematic.

- `makepcb-easyeda-apply project.eprj#PCB2 plan.json --out edited.eprj` writes a
  `makepcb.edits.v1` proposal into a copy of an `.epro` or `.eprj` project. The copy
  is read back and kept only when it holds exactly the proposed board; the source is
  never written. Rebuild the pours and run DRC in EasyEDA Pro after opening the copy.

- `makepcb-spice`: circuit simulation through BetterSPICE (`bspice`) as evidence for
  the gates: operating point and transient scenarios compiled from the schematic and
  a models file, drafts of that file, and the voltage drop of a routed board read
  back from its copper (traces, vias and pours, the pour solved on its mesh) against
  a per-net budget. Without the backend the checks are NOT_RUN, never PASS.

- PCB-SPACING: a pad keeps 0.25 mm (the courtyard excess) off another part's body
  outline, a round body as its circle, in both assembly modes (owner, 2026-12-20:
  a capacitor's pad 0.06 mm short of a USB-A socket's body, its centre outside the
  body's box, passed).
- Net classes (owner, 2026-12-20): PCB-WIDTH fails a supply net whose DipTrace net
  class lays it narrower than its current needs; PCB-DIFFPAIR fails a pair by its
  names that the file does not declare a differential pair. The board reader reads
  each net's class (`Board.net_classes`).

- Hand soldering is the default (owner, 2026-12-18). PCB-SPACING fails pads of two
  parts closer than 1.0 mm, 1.5 mm beside a connector or a module, and the placer
  keeps the same gaps; `"assembly": "machine"` in the rules file brings back the
  courtyard remark. PCB-SPACING also fails a part under another's body (its
  assembly drawing), in both modes.

- PCB-WIDTH: every ordinary signal net runs at one width, `signal_width_mm`, else
  0.25 mm, with necks only at fine-pitch pins; the router lays signals at that width
  by default.

- PCB-DECOUPLING: the supply runs into the capacitor's pad and on to the pin, the
  capacitor on the trace, not on a branch off it. The router lays it so: per part
  and supply net it chains the capacitors at the part (farthest -> nearest -> pin,
  the part's other pins onto that link) and brings the rest of the supply to the
  farthest capacitor only.

- Router: copper laid at a capacitor's pins counts as a chain laid before only
  when it reaches the capacitor (else the pins' copper was left out of the net).
- Pairs by name (gates, router, impact): a tail after the mark counts too,
  ESP_DP_SER / ESP_DM_SER (owner, 2026-12-18); one `named_pairs` for all five places.
- PCB-DECOUPLING (owner, 2026-12-18): a capacitor fed through a nearer one at the
  same pin may stand up to 4 mm off it; on a trace of 1 A or more a capacitor whose
  pad lies on the wide trace, which runs on past it, counts as on the trace.
- Router: no 0.2 mm fall-back for a whole route (an ordinary signal stays at the
  signal width; one narrow net had the route guard turn down the whole plan), and a
  capacitor chain laid before the router keeps the rest of the supply coming into
  the farthest capacitor, not into the pin.
- Board reader: an arc's chords no longer overwrite `Board.path`.

- `python -m makepcb.placement <board> --out edits.json [--rules]` (legalize): moves
  the smaller part of each pair PCB-SPACING fails to the nearest place that keeps
  the gaps, a part under another's body out from under it, a supply capacitor
  within reach of its pin.

- PCB-REFDES and PCB-SILK read a positioned marking as DipTrace draws it: the
  offset in the board's frame and the letters at the marking's own angle, whatever
  the part's angle (DipTrace's PDF of a Rev I board: 149 of 149 texts). The part's
  frame was 2-13 mm off on turned parts and gave false "RefDes on a pad" findings.

- Cleanup cuts 90 degree corners at 45 degrees (`chamfer`): the largest cut of
  0.5-0.1 mm that keeps the fab's limits and puts no bend on a pad or via of the
  net; a kink too short to cut goes, and a last piece into a via enters it at 45
  degrees. When the runs laid again do not pay off, their corners are still cut.
  A run splits where its width changes instead of being skipped.

## 0.2.0

- PCB-POUR: thermal spokes are the default on SMD pads; protection parts (TVS, ESD
  arrays) and the pads the rules file's `solid_pour_joints` names (data sheet, 1 A or
  more) must join solid by their own DipTrace thermal setting, which the board reader
  now reads (`Pad.pour_joints`). Replaces solid joints for every capacitor and diode.

- Check a SHA-pinned firmware pin contract at schematic and PCB stages via
  CLI, MCP and project handoff. Keep static FW-PINS evidence separate from
  unmeasured FW-HIL status.

- Preserve explicitly linked DipTrace child sheets, connector assignments, bus
  declarations, physical taps, bound labels, classes and differential-pair
  polarity in SCH-DRAWING. Report unlisted taps and collapsed paths in
  SCH-WIRE-FORM without guessing connectivity.

- Protect the original DipTrace symbol graphics, wire paths and junctions across
  edit stages with `--preserve-drawing` (SCH-DRAWING). Support the documented
  non-bus wire sentinel and identify native schematic binaries by signature.

- Compare a redrawn flat DipTrace schematic against the original with `--schematic`.
  The optional SCH-IDENTITY gate reports part, footprint, pin and named-net changes.

## 0.1.0

First release candidate for the makePCB design quality harness. Python 3.11 or later is required.

- Run schematic and PCB checks on DipTrace exports, including connectivity, manufacturing limits and native evidence.
- Check KiCad designs and imported Altium and EasyEDA boards. Compare a board's pin connectivity with a supported schematic or reference netlist.
- Use the stdio MCP server or connect to a supported CAD MCP through `makepcb-live`. For binary Altium schematic files install the `altium` extra.
- Validate project handoffs with `makepcb-handoff` and record the report with `makepcb-memory`. Duplicate gate numbers, failed gates and unrecognized statuses block the handoff.
- A strict run blocks on unavailable checks. Use `--offline` for a partial verdict. A consistent handoff can still contain pending manual work.

See the [compatibility table and setup examples](README.md#run-checks-from-any-cad-or-mcp-host) for the checks available on each format. Board conversion runs KiCad DRC on converted geometry. Native Altium and EasyEDA DRC require their respective CAD environments.
