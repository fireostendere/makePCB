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
- Every decoupling capacitor stands at the supply pin it serves, rail symbol above, GND below.
- A pull-up or pull-down resistor stands at its own pin with its own rail or GND symbol. No
  "staircases": resistors are not chained along a shared rail wire that wanders between pins.
- All connectors of one kind face the same way, pins toward the circuit; pin names and numbers
  are readable, never drawn inside other graphics.
- No text overlaps a line, a symbol or another text. Values and references sit beside their
  part, horizontal.
- Unused gates of a multi-gate IC are drawn together with their inputs tied as the datasheet
  says, next to the IC's supply section, not spread over the sheet.
- The whole design is covered: every sheet, the overview included.
