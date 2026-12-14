# makePCB project instructions

## Schematic work in this repository

For every schematic creation, generation, drawing cleanup, or review with makePCB,
load the `makepcb-schematic-layout` OpenCode skill. If the skill tool is unavailable,
read [SKILL.md](.opencode/skills/makepcb-schematic-layout/SKILL.md) directly. Downstream agents using makePCB from another
checkout should read that same file from their makePCB checkout before editing.
The [design rules](docs/DESIGN_RULES.md) are the source of truth for drawing;
[quality gates](docs/QUALITY_GATES.md) document the automated checks. Follow the
same review standard even on a one-sheet design. Review-only requests do not
authorize edits. Presentation-only requests do not authorize circuit changes.
