# makePCB

Quality gates for PCB designs, separate from any CAD driver.

A blocking gate looks for what can stop the circuit or the board from working or being
made; its finding is a FAIL. A remarking gate looks at how the drawing reads; its finding
is a REMARK, counted but never a reason to stop.

Today the gates read DipTrace XML exports (`.dchxml`, `.dipxml`).

It has no dependency on any CAD tool, and no CAD tool depends on it: it reads exported
files and writes reports.

```
uv run makepcb-handoff <project-dir> [--stage board|schematic] [--offline]   # PCB_BUILD.md: gate order, SHAs, design gates
uv run makepcb-memory <project-dir>                                           # append that result to a RAG-readable memory note
uv run makepcb <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>]
               [--schematic <file.dchxml>] [--json] [--offline]
uv run pytest
```

Every gate, its limit and the source of that limit: [docs/QUALITY_GATES.md](docs/QUALITY_GATES.md).
