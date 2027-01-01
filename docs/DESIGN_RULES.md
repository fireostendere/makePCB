# How a schematic is made

The owner's rules for drawing and checking a schematic, recorded on 2026-11-30. The gates in
[QUALITY_GATES.md](QUALITY_GATES.md) check what they can of these; the rest is what a reviewer
looks for at page fit.

## Sources first

1. **The engineering RAG** (`knowledge-mcp`, Qdrant on the ThinkCentre) is searched first, for
   every part: datasheet, typical application circuit, recommended layout, required external
   parts (`knowledge_get_part_evidence`, `knowledge_search`, `knowledge_figures`). A missing
   manufacturer datasheet is added to it (`knowledge_ingest` with the manufacturer's URL) before
   it is used, so the next task finds it there.
2. Only when the RAG and the manufacturer have nothing does anything else count, and the
   report says so.

## Circuits

- Each IC is built from its datasheet's typical application circuit, **unmodified**: the same
  external parts, values and connections. A deviation is a decision, recorded with its reason
  and source, never a silent change.
- Values come from the datasheet's own equations or tables, cited.
- A pin the data sheet says to leave open stays open: no pull-up or pull-down added "to be safe".
  (A CH334 hub's RESET# pulled up at power-up turns its charging mode on; the data sheet says to
  leave it floating.)
- Every rail's worst case holds every part on it: with the regulator's and the divider's tolerances
  (and the load steps of a radio on the same rail) the rail stays inside each part's supply range
  and above the highest threshold of its under-voltage reset.
- The design names the part that is bought. A part swapped for price or stock goes into the
  schematic (name, maker, order number) and gets its own data sheet's land pattern before the board
  is built; the BOM is written from the schematic, never kept apart from it.

## Symbols

- Symbols come from the **installed CAD libraries** (in DipTrace the libraries under
  `Program Files/DipTrace/Lib`, the JLCPCB basic-parts library among them).
- A part that no installed library has may have its library **installed** (the owner allows it:
  manufacturer, SnapMagic/Ultra Librarian, JLCPCB/EasyEDA libraries).
- A symbol is drawn by hand only when no library has the part; the report lists those parts.
- Changing a symbol never changes a pin's number, pad or net.

## Drawing

Drawn the way an engineer draws it, and the way the datasheet figure draws it:

- One functional block per area: the IC with its own support parts around it, as in the
  datasheet figure. Signals flow left to right, positive rails at the top, GND at the bottom.
- Short local connections are wires. A net port (label) is for a signal that leaves the block or
  the sheet, not a replacement for a wire to the part next door.
- Every decoupling capacitor is **wired** to the supply pin it serves: the supply runs from the
  pin at the pin's own height, the capacitor hangs from that line to GND. A capacitor drawn apart
  with a rail symbol of its own does not read as belonging to the IC.
- A pull-up or pull-down resistor stands at its own pin with its own rail or GND symbol. No
  "staircases": resistors are not chained along a shared rail wire that wanders between pins.
- **Ground symbols always point down, supply symbols always point up**, never sideways. A pin
  that points sideways gets a short stub and the symbol stands upright at its end. When a
  labelled neighbour below blocks the drop, the wire goes out past the obstacle and then straight
  down (a top pin may hook up and hang its ground from there). Inside a dense column of net
  labels on a large IC, the supply pin takes a net label in the column's own style instead.
- **Grounds of one block stand on one level**: symbols side by side drop to the same height, so
  the block is symmetric.
- A supply symbol that feeds several parts on one bus stands **in the middle of the bus**, so one
  source visibly feeds many; not at one end.
- No loops and no wires wandering up and down around an IC: a support part stands right at its
  pins (a resistor between two adjacent pins stands upright beside them), outputs run straight
  to the right, inputs come straight from the left.
- **Blocks keep visible space between them**; two functional blocks must never read as one.
- A USB-C receptacle ties its GND pins and its shield on one frame around the body, with one
  ground symbol; the signal pins carry their net names outside the body.
- All connectors of one kind face the same way, pins toward the circuit; pin names and numbers
  are readable, never drawn inside other graphics.
- No text overlaps a line, a symbol or another text. Values and references sit beside their
  part, horizontal; a lying two-pin part carries both on one line ("R8 10k"). Net labels are
  small enough (7 pt) that labels on neighbouring 2.54 mm pins stay apart.
- Unused gates of a multi-gate IC are drawn together with their inputs tied as the datasheet
  says, next to the IC's supply section, not spread over the sheet.
- The whole design is covered: every sheet, the overview included.


### Frames, grid, and overview

- Give every functional circuit group a frame with a title and one line describing its job.
  Keep its actual wires, support components and matching connector together. Put shared circuitry
  in its own named frame; do not leave unnamed or unassigned groups.
- Use one grid, consistent frame and title styles, aligned edges and equal gaps. Match cell sizes,
  internal offsets and orientations for repeated channels. A large block may span multiple cells
  if that keeps the page legible. Do not trade readable wires or text for forced symmetry.
- For multiple sheets, the first sheet is a map of signal and power flow with sheet references.
  Its documentary graphics must not imply a nonexistent connection. A simple single-sheet design
  does not need a separate overview page.
- For finishing, follow the [schematic layout skill](../.opencode/skills/makepcb-schematic-layout/SKILL.md) on every sheet.
  Inspect at page fit and detail scale, run the applicable makePCB checks, and preserve electrical
  identity for visual-only changes. Deliver native CAD separately from interchange and previews.

## Board layout

- **The fab's published limits are the standard**, JLCPCB's unless the owner names another fab: trace and gap, a via's hole 0.2 mm from any trace and from another hole, a pin's hole 0.28 mm from a trace, rings, pad spacing, copper 0.2 mm from the routed edge. The board file's own DRC values are what DipTrace checks, not what the fab makes; vias the fab makes only at extra cost are used only where nothing standard fits.
- **Every part is laid out on its data sheet's PCB recommendation**, not on a library footprint as it
  comes: the land pattern (pad sizes and places), the vias the data sheet puts in a thermal pad (their
  places and drill, or none), the stencil (paste windows, coverage), the mask, and the layout example
  around the part. A library footprint is used only once it matches; otherwise it is corrected to the
  data sheet. The land pattern goes into the rules file (`land_patterns`, with the data sheet page) before
  the part is placed, and PCB-LANDPATTERN holds the board to it. Generic tools (ground stitching,
  autorouters) put nothing inside a part's pads that its data sheet does not.
- **No via in or against a soldered pad** (0.1 mm of solder mask between them), except the thermal vias a
  data sheet places. A trace that leaves a pad for another layer leaves it on the pad's own layer first,
  through a short neck to a via outside the pad.
- **Under a thermal pad every layer is the pad's net**, stitched by its vias: no other signal, pour or
  part passes under it, and on a power layer the pad's net gets its own island there.
- **A differential pair on an outer layer runs over unbroken plane copper** of the next layer in: no trace of
  another net and no split between two pours under it; inner signal traces keep their clearance moat from under the
  lanes. A tap from a trace into a plane is a static via, not a via mark on the trace's end, which DipTrace does
  not drill. The gates that read poured copper pour it themselves when the saved fill is missing or stale;
  the board that goes to the fab is refilled in the CAD and saved.
- **Every board's rules declare the current of each supply net** (`nets` in the rules file): the width
  of a power path follows its current, never a default. A supply net the rules leave out fails
  PCB-WIDTH.
- **Headers and connectors that stand side by side share their pin rows**: a 1x4 and a 2x3 header next
  to each other start on the same row, so their pins line up for the cable and the eye.
- **A trace enters a pad through one edge, square to it** (within 10 degrees), no wider than that edge
  and not across a corner; a round pad along its radius. PCB-PADENTRY.
- **No copper without a job: no stub, overhang or orphan via.** No trace that joins nothing the net
  does not join without it (a dead end, a piece from a pad back to it, a second path), no trace tip
  past the pad it ends on, no via that one trace reaches and that joins no plane or other layer.
  PCB-APPENDIX.
- **Every trace runs at 0, 45 or 90 degrees, and it is a FAIL** (PCB-ANGLES). Decided 2026-12-02 by the
  owner, reversing the 2026-11-28 decision that angles are only a remark: an off-grid trace is
  workmanship left undone ("тебе впадлу двигать было"). Only stubs under 0.05 mm (rounding at a
  pad's neck) are let through.
- **No needless bends**: no zigzag of two bends that cancel over less than 0.5 mm; a trace more than
  twice its shortest 0/45/90 path is looked at (a remark). PCB-JOGS.
- **A pair passes a part in it straight and symmetric**: at an ESD array or series part the two lines
  leave the pair for no longer than TI's break-out (0.25 in, 6.35 mm; a SOT-723 ESD diode takes about
  2.2-2.5 mm per line), alike to 0.1 mm, with one 45 degree jog per side and no sharper turn (TI
  SPRAAR7J 3.3, 3.10, 3.11, 3.13: choose parts that allow flow-through routing). No T-stub past the
  part: it would bypass the protection. PCB-PAIRFANOUT.
- **A supply capacitor stands at the pin it serves**: its supply pad within 2 mm of that pin (an
  electrolytic within 25 mm), and a ground via within 1 mm of its ground pad, so the loop pin -
  capacitor - ground is short. A 10 uF input capacitor 4.4 mm from its power switch on a 0.2 mm
  trace does nothing at the switch (owner, 2026-12-16). Sources: RAG `pcb-layout`, `adc-dac`.
  PCB-DECOUPLING.
- **No signal beside a converter's switching node**: on the node's layer every signal keeps 2 mm off its
  pads, traces and poured copper; only ground, the supplies and the converter's own parts stand there.
  The router keeps to it by itself. PCB-NOISE.
- **The mains side keeps its gap**: `"mains"` in the rules file, `{"nets": [every net of the mains side],
  "wires": ["L", "N"], "earth": ["PE"], "gap_mm": 5.6, "between_mm": 3.0, "slots": [[x0, y0, x1, y1]]}`. The
  numbers are the designer's, from the standard the product is built to; makePCB guesses neither them nor the
  nets. `gap_mm` holds to every other net and across the layers, `between_mm` on one layer, from wire to wire and
  from the earth to the mains side. No copper comes within 0.3 mm of a slot or of a cut-out of the file, and a
  slot shortens no gap. A pad placed nearer is reported, and its trace comes no nearer than the pad. A pour of
  the CAD's own does not know the gap: draw its outline back, or PCB-MAINS fails on the saved fill. PCB-MAINS.
- **A protection part stands on the way from the connector to the load**, not at the end of a branch: on
  a supply no more than 1 mm of copper off that way, for every contact of the connector (a USB-C socket
  has two pairs of VBUS contacts: they join before the TVS or on its pad). On data lines a remark.
  PCB-PROTECTION.
- **Every RefDes is on the silk of its side**, readable and clear of pads and of bodies, its own
  part's too: a fitted part covers it. A RefDes kept only on the assembly layer prints over the pads.
  PCB-REFDES.
- **Stitching vias and traces stand wholly inside their pour or wholly outside it; nothing bites the
  pour's edge or a keep-out.** A via of the pour's net keeps its ring 0.05 mm inside the poured copper
  or stands clear of it; a trace of that net does not run along the pour's edge half out of it; no
  trace, via or pour lies in a keep-out of its layer. PCB-POUREDGE.
- **A trace ends on a via's centre**, and a via a trace runs over sits on its centre line (within
  0.01 mm). PCB-VIAJOINT.
- **Every part whose orientation matters carries a pin-1 mark on the silk**: a dot, a bar or a chamfer
  at pin 1 (the cathode of a diode or LED, the plus of a polarised capacitor), beside the pad and clear
  of it, that the part's outline alone does not repeat at another pin. PCB-PIN1.
- **No pour sliver or needle**: no part of a pour that is only its own line over a room the fab could
  not etch (a strip between two clearances, a tongue beside a via), no pour island smaller than
  1 mm2. PCB-SLIVER.
- **No copper is left behind**: when a via or a trace goes, the traces that ended on it go too or are
  re-landed; every trace end lands on copper of its net (a tap into its pour counts).
- **Ports follow the pin order round the package.** Before an IC's ports (a hub's downstream pairs, a
  switch's channels) are tied to connectors on a board edge, the order of their pins round the package
  (most number counter-clockwise) is checked against the order of the connectors along the edge; where
  they differ, pairs must cross. The schematic's port assignment follows the floor plan, not the reverse.
- **An edge connector stands at its drawing's PCB-edge dimension** (HRO TYPE-C-31-M-12: the locating-hole
  line 5.79 mm from the edge), not where it merely fits. A connector that stands past the edge is ordered
  without a V-cut neighbour.
- **Under a metal connector shell that sits on the board, the outer layer carries only the shell's net**
  (its ground): solder mask is a thin coating, not insulation against metal pressed onto it. Ground copper
  under the shell is wanted, as the return path for the shield and for ESD. Another net there is a remark
  (bad practice), not a failure.
- A module with a PCB antenna stays inside the board outline; the board stays solid. The antenna's clearance
  (the module maker's keep-out figure, e.g. Espressif's: 15 mm beside the antenna) is a copper keep-out on every
  copper layer: no trace, via, pad or pour there, bare laminate under and beside the antenna. The outline is not
  notched or cut for it unless the owner asks.
- A change to part of a routed board reworks only that part: moving parts drops and reroutes the nets that touch
  them; every other net keeps the copper that was already reviewed (and the hand fixes made to it). A fresh
  autorouter run over the whole board loses those fixes and invalidates the review.

## Showing a board

- Before a board is exported, shown, reviewed or judged, the CAD refills its copper pours and the
  file is saved (DipTrace: Objects > Update All Copper Pours). A saved `.dipxml` keeps its pours
  unpoured, so a board opened raw shows bare traces; "no ground plane" read from such a picture
  is a mistake of the viewer, not a defect of the board. PCB-POUR and PCB-NATIVE check the same
  thing on the file.
