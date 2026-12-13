# AI PCB Designer

An agentic system that turns a plain-English request ("5V + adjustable supply, 8x10 cm, single layer")
into a routed, hand-etchable **single-layer THT PCB**: spec → circuit → BOM → placement → routing → etch-ready PDF.

EC-360 Software Engineering CEP · Team: Hamdan, Afaq, Shammas, Hamna

## Architecture
```
User prompt
  → Spec Agent (asks clarifying questions)          → Spec JSON
  → Circuit Designer Agent (validated templates)     → Netlist JSON
  → Sourcing Agent (search + component DB / RAG)     → BOM
  → Layout tools (plain Python): trace width → placer → maze router → DRC
  → Review Agent (reads DRC report, triggers fixes)
  → Outputs: BOM CSV, board SVG, mirrored PDF for toner transfer
```
**Rule:** LLMs make decisions; deterministic code does geometry. The LLM never outputs coordinates.

## Setup (each member)
```bash
git clone <repo-url>
cd pcb-agent
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env      # macOS/Linux: cp .env.example .env
# paste your key from https://aistudio.google.com into .env
python -m agents.hello_gemini
python -m agents.spec_agent
pytest
```

## Layout
| Folder | Contents |
|---|---|
| `agents/` | LLM agents + shared Gemini client |
| `core/` | Schemas, trace width, placer, router, DRC (deterministic) |
| `templates/` | Validated circuit templates (owned by Hamdan) |
| `data/` | Curated THT component list + footprints |
| `ui/` | Streamlit app (Sprint 4) |
| `tests/` | Unit tests + prompt test cases |
| `docs/` | SRS, architecture, team charter, sprint reports |

## Run everything with ONE command
EasyEDA Pro open, the bridge running (`node scripts/bridge-server.mjs`), a schematic page open, then:
```bash
python -m pipeline --example dual_rail --all                          # offline example, no Gemini key needed
python -m pipeline --prompt "5V and adjustable 1-8V supply from 12V DC, 8x10 cm" --all   # from one plain-English line
run_pcb.bat dual_rail                                                 # Windows shortcut for the same thing
```
`--all` = design, **verify every LCSC number against EasyEDA** (`--verify`), find numbers for parts that have none
(`--source`), build parts, schematic, ERC, then (once you switch to an empty PCB tab, no Enter key: `--yes`) PCB layout,
bottom-layer routing, DRC and the Review Agent (`--review`). It stops at the first problem and ends with a
`Run summary` listing every stage as OK / WARN / FAIL. All results are in `output/<name>/`: `netlist.json`, `bom.csv`,
`design_report.md`, `verify_report.json`, `erc.json`, `drc.json`, `review.json`, `agent_log.json`.
Then export Gerber and PDF from EasyEDA (File > Export). Each flag also works on its own, for example `--verify` alone.
Checked parts of the dual-rail board: `docs/dual_rail_parts_check.md`.

## Sourcing Agent (finds LCSC numbers for parts that have none)
Real parts come from EasyEDA's own library search (through the bridge): no Google Search, no paid API.
Gemini (plain generation, free tier) picks up to 3 from that list; if Gemini is down, the first results are
used. Plain code then checks every proposal before it can be used: not already another catalog part's
number, found in EasyEDA, through-hole, and pin names match. Rejected proposals are logged with the reason in `sourcing_log.json` and in
`design_report.md`. Needs the EasyEDA bridge running (and a schematic page open for the pin check).
```bash
python -m pipeline --prompt "..." --source            # sourcing inside the pipeline
python -m agents.sourcing_agent output/<name>/netlist.json
python -m agents.sourcing_agent --part RES-0.25W --value 2.7k    # source one part by hand
```
Add `--no-pin-check` if no schematic page is open (pin names are then NOT verified).
A part is accepted only if EasyEDA's own text confirms it: for a resistor it must say resistor, the right
value and the right power (for example 2.7k and 0.25W / 250mW / 1/4W), and not be surface-mount. A part
with no name or description is rejected, never guessed.
Debug: `python -m agents.sourcing_agent --inspect "2.7k resistor"` prints the raw EasyEDA records.
Sourced parts are not added to `data/components.json`: add them there and have them reviewed.

See `docs/team_charter.md` for roles, Git workflow and Definition of Done.

Setup done by HAMNA
