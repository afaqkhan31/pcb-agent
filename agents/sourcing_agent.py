"""Sourcing Agent: find and verify LCSC numbers for parts the catalog cannot place yet.

When a netlist has a part without an LCSC number (for example a resistor value that is not in
`lcsc_by_value`, or a part that is not in the catalog), this agent:

  1. asks Gemini (with Google Search) for up to MAX_CANDIDATES LCSC numbers;
  2. checks every proposal with plain code before it can be used:
       - the number is not already the catalog's number for a different part,
       - the number is not already chosen for another part in this run,
       - EasyEDA has it (exists), the footprint is through-hole, and the symbol's pin names
         match the pins of our part;
  3. keeps the first proposal that passes and logs every rejected proposal with its reason.

Gemini only PROPOSES. Code decides. The LLM never writes EasyEDA code: the JavaScript below is
a fixed template filled in by Python.

  python -m agents.sourcing_agent output/dual_rail/netlist.json
  python -m agents.sourcing_agent --part RES-0.25W --value 2.7k
  add --no-pin-check if EasyEDA has no schematic page open (then pin names are NOT verified)

Sourced parts are NOT written into data/components.json (the catalog is curated and reviewed).
Owner: Hamna.  EasyEDA review: Shammas.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from agents.structured import RETRY_CODES
from core.components import find_part, load_components
from core.schemas import Netlist, Part
from easyeda.bridge import Bridge, BridgeError, js_value
from easyeda.builder import compare_pins
from easyeda.spike import JS_FIND, js_parts, looks_smd

MAX_CANDIDATES = 3
LCSC_RE = re.compile(r"\bC\d{4,9}\b")

SearchFn = Callable[[str, str], str]               # (prompt, system) -> Gemini's text answer
VerifyFn = Callable[[list[str]], dict[str, dict]]  # LCSC ids -> {id: EasyEDA info}

SYSTEM_PROMPT = f"""You find LCSC part numbers for a tool that makes hand-etched, single-layer
through-hole PCBs. Use Google Search on lcsc.com (and jlcpcb.com part pages if needed).

Rules:
- Through-hole only (leaded, axial, radial, DIP, TO-220, screw terminal). Never surface-mount
  (0402, 0603, 0805, SOT, SOIC, ...).
- Give an LCSC number (the letter C followed by digits, for example C474881) only if you saw it on
  a search result or product page. Never guess or invent one.
- Give at most {MAX_CANDIDATES} candidates, best first, one per line, in exactly this format:
  C123456 | manufacturer part number | one short reason
- If you cannot find one, answer exactly: NONE
"""


# ------------------------------------------------------------------ data
@dataclass
class Need:
    """One distinct part (catalog key + value) that still has no LCSC number."""
    key: str
    value: str
    part: Part                      # one representative part (gives the pin names to check)
    refs: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.key} {self.value}"


@dataclass
class Accepted:
    key: str
    value: str
    lcsc: str
    name: str | None
    footprint: str | None
    notes: list[str] = field(default_factory=list)


@dataclass
class Rejection:
    part: str                       # "<key> <value>"
    lcsc: str
    reason: str


@dataclass
class SourcingResult:
    accepted: list[Accepted] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)      # parts where nothing passed
    log: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ pure helpers (tested)
def find_needs(netlist: Netlist) -> list[Need]:
    """Parts without an LCSC number, one entry per (catalog key, value)."""
    groups: dict[tuple[str, str], Need] = {}
    for part in netlist.parts:
        if part.lcsc:
            continue
        k = (part.catalog_key, part.value)
        if k in groups:
            groups[k].refs.append(part.ref)
        else:
            groups[k] = Need(part.catalog_key, part.value, part, [part.ref])
    return list(groups.values())


def build_prompt(need: Need) -> str:
    p = need.part
    return (f"Find an LCSC part number for this through-hole part:\n"
            f"- What: {p.description}\n"
            f"- Value: {need.value}\n"
            f"- Catalog family: {need.key}\n"
            f"- Package: {p.package or 'any through-hole package'}\n"
            f"- Pins: {p.pins}\n"
            f"Answer in the required format.")


def extract_lcsc(text: str) -> list[str]:
    """LCSC numbers found in Gemini's answer, in order, without duplicates."""
    seen: list[str] = []
    for m in LCSC_RE.findall(text or ""):
        if m not in seen:
            seen.append(m)
    return seen


def catalog_owner(lcsc: str) -> tuple[str, str | None] | None:
    """(catalog key, value) if this LCSC number is already in our catalog, else None.
    value is None for parts with one fixed number, or the resistor value for lcsc_by_value."""
    for p in load_components().values():
        if (p.get("lcsc") or "").upper() == lcsc.upper():
            return p["mpn"], None
        for value, number in (p.get("lcsc_by_value") or {}).items():
            if number.upper() == lcsc.upper():
                return p["mpn"], value
    return None


def catalog_conflict(need: Need, lcsc: str) -> str | None:
    """Reason to reject because the catalog already uses this number for something else."""
    owner = catalog_owner(lcsc)
    if owner is None:
        return None
    key, value = owner
    same_part = key.upper() == need.key.upper() and (value is None or value == need.value.split()[0])
    if same_part:
        return None
    what = f"{key} {value}" if value else key
    return f"{lcsc} is already the catalog number for {what}, not for {need.label}"


def _norm(text: str | None) -> str:
    t = (text or "").lower()
    for old, new in (("µ", "u"), ("μ", "u"), ("ω", ""), ("ohm", ""), (" ", "")):
        t = t.replace(old, new)
    return t


def value_notes(value: str, name: str | None, description: str | None) -> list[str]:
    """Soft check only: warn if EasyEDA's text does not mention the value (never rejects)."""
    if not (name or description):
        return ["EasyEDA gave no name or description, so the value could not be compared"]
    text = _norm(f"{name} {description}")
    missing = [t for t in value.split() if _norm(t) not in text]
    if missing:
        return [f"EasyEDA text does not mention {', '.join(missing)}: check the value by hand"]
    return []


def check_candidate(need: Need, lcsc: str, info: dict | None,
                    check_pins: bool = True) -> tuple[list[str], list[str]]:
    """Judge one proposal against what EasyEDA reported. Returns (problems, notes).
    No problems = the proposal may be used."""
    problems: list[str] = []
    notes: list[str] = []
    if not info or not info.get("found"):
        return [f"{lcsc} was not found in the EasyEDA library"], notes

    footprint = info.get("footprint")
    if looks_smd(footprint):
        return [f"{lcsc} looks surface-mount ({footprint}); this tool is through-hole only"], notes

    if check_pins:
        pins = info.get("pins")
        if pins is None:
            problems.append(f"{lcsc}: pin names could not be read from EasyEDA "
                            f"({info.get('pin_error') or 'no pin data'})")
        else:
            errors, warnings = compare_pins(need.part, pins)
            problems += [f"{lcsc}: {e}" for e in errors]
            notes += warnings
    else:
        notes.append("pin names were NOT checked")

    value = need.value.split()[0] if need.key.upper().startswith("RES-") else need.value   # "120 0.25W" -> "120"
    notes += value_notes(value, info.get("name"), info.get("description"))
    return problems, notes


# ------------------------------------------------------------------ Gemini + EasyEDA (not unit-tested)
def _gemini_search(contents: str, system: str, tries: int = 3) -> str:
    """Gemini with Google Search. Retries when the free tier is busy (429/500/503)."""
    from google.genai import errors, types

    from agents.llm import MODEL, client

    for attempt in range(1, tries + 1):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.1,
                ),
            )
            return response.text or ""
        except errors.APIError as e:
            if e.code in RETRY_CODES and attempt < tries:
                print(f"  (Gemini busy: {e.code}. Retrying in {5 * attempt} s...)")
                time.sleep(5 * attempt)
            else:
                raise
    return ""


def js_probe_pins(lcsc: str) -> str:
    """Place the symbol far from the circuit, read its pin names, delete it again.
    Needs a schematic page open in EasyEDA. No // comments: EasyEDA may run this as one line."""
    return JS_FIND + f"""
const dev = await findDevice({js_value(lcsc)});
if (!dev) {{ throw new Error('Not in EasyEDA library: ' + {js_value(lcsc)}); }}
const comp = await eda.sch_PrimitiveComponent.create(dev, 6000, 6000, undefined, 0, false, true, true);
const id = comp.getState_PrimitiveId();
const pins = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id);
const out = pins.map(p => ({{ number: String(p.pinNumber), name: p.pinName }}));
await eda.sch_PrimitiveComponent.delete(id);
return out;
"""


def bridge_verifier(bridge: Bridge | None = None, check_pins: bool = True) -> VerifyFn:
    """Ask EasyEDA about each LCSC number. BridgeError (EasyEDA not reachable) is NOT caught:
    without EasyEDA nothing can be verified, so nothing may be accepted."""
    def verify(ids: list[str]) -> dict[str, dict]:
        b = bridge or Bridge()
        out: dict[str, dict] = {}
        for r in b.run(js_parts(ids)):
            out[r["lcsc"]] = {"found": bool(r.get("found")), "name": r.get("name"),
                              "footprint": r.get("footprint"), "description": r.get("description"),
                              "pins": None, "pin_error": None}
        if check_pins:
            for lcsc, info in out.items():
                if info["found"] and not looks_smd(info["footprint"]):
                    try:
                        info["pins"] = b.run(js_probe_pins(lcsc))
                    except BridgeError as e:
                        info["pin_error"] = str(e)
        return out
    return verify


# ------------------------------------------------------------------ the agent
def source_parts(netlist: Netlist, search: SearchFn | None = None, verify: VerifyFn | None = None,
                 max_candidates: int = MAX_CANDIDATES, check_pins: bool = True) -> SourcingResult:
    """Find and verify an LCSC number for every part that has none. Never raises for a
    failed search; raises BridgeError if EasyEDA cannot be reached (nothing can be verified)."""
    result = SourcingResult()
    needs = find_needs(netlist)
    if not needs:
        result.log.append("sourcing: every part already has an LCSC number")
        return result

    search = search or _gemini_search
    verify = verify or bridge_verifier(check_pins=check_pins)
    chosen: dict[str, str] = {}                     # LCSC number -> part label, this run

    def reject(need: Need, lcsc: str, reason: str) -> None:
        result.rejected.append(Rejection(need.label, lcsc, reason))
        result.log.append(f"sourcing: {need.label}: REJECTED {lcsc}: {reason}")

    for need in needs:
        try:
            answer = search(build_prompt(need), SYSTEM_PROMPT)
        except Exception as e:                      # API down, no key, quota...
            result.unresolved.append(need.label)
            result.log.append(f"sourcing: {need.label}: search failed ({type(e).__name__}: {e})")
            continue

        proposals = extract_lcsc(answer)[:max_candidates]
        if not proposals:
            result.unresolved.append(need.label)
            result.log.append(f"sourcing: {need.label}: Gemini proposed no LCSC number")
            continue
        result.log.append(f"sourcing: {need.label}: Gemini proposed {', '.join(proposals)}")

        usable = []
        for lcsc in proposals:
            if lcsc in chosen:
                reject(need, lcsc, f"already chosen for {chosen[lcsc]} in this run")
            elif (reason := catalog_conflict(need, lcsc)):
                reject(need, lcsc, reason)
            else:
                usable.append(lcsc)

        infos = verify(usable) if usable else {}
        winner = None
        for lcsc in usable:
            problems, notes = check_candidate(need, lcsc, infos.get(lcsc), check_pins)
            if problems:
                for reason in problems:
                    reject(need, lcsc, reason)
            elif winner is None:
                info = infos[lcsc]
                winner = Accepted(need.key, need.value, lcsc, info.get("name"),
                                  info.get("footprint"), notes)
            else:
                result.log.append(f"sourcing: {need.label}: {lcsc} also passed, kept {winner.lcsc}")

        if winner:
            chosen[winner.lcsc] = need.label
            result.accepted.append(winner)
            result.log.append(f"sourcing: {need.label}: ACCEPTED {winner.lcsc} "
                              f"({winner.name}, {winner.footprint})"
                              + "".join(f"; note: {n}" for n in winner.notes))
        else:
            result.unresolved.append(need.label)
            result.log.append(f"sourcing: {need.label}: no proposal passed the checks")
    return result


def apply_result(netlist: Netlist, result: SourcingResult) -> Netlist:
    """Copy of the netlist with the accepted LCSC numbers filled in."""
    chosen = {(a.key, a.value): a.lcsc for a in result.accepted}
    parts = [p.model_copy(update={"lcsc": chosen[(p.catalog_key, p.value)]})
             if not p.lcsc and (p.catalog_key, p.value) in chosen else p
             for p in netlist.parts]
    return netlist.model_copy(update={"parts": parts})


def save_result(result: SourcingResult, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "sourcing_log.json"
    path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    return path


def print_summary(result: SourcingResult) -> None:
    for a in result.accepted:
        print(f"  ACCEPTED  {a.key} {a.value}: {a.lcsc} ({a.name}, {a.footprint})")
        for n in a.notes:
            print(f"            note: {n}")
    for r in result.rejected:
        print(f"  REJECTED  {r.part}: {r.lcsc}: {r.reason}")
    for u in result.unresolved:
        print(f"  NOT FOUND {u}")
    if not (result.accepted or result.rejected or result.unresolved):
        print("  Nothing to source: every part already has an LCSC number.")


# ------------------------------------------------------------------ command line
def netlist_for_part(key: str, value: str) -> Netlist:
    """A one-part netlist, to source a single part by hand."""
    cat = find_part(key)
    pins = {str(k): str(v) for k, v in cat["pins"].items()} if cat else {"1": "1", "2": "2"}
    part = Part(ref="X1", value=value, description=cat["description"] if cat else key,
                catalog_key=key, lcsc=None, package=cat.get("package") if cat else None,
                pins=pins, pinout_verified=bool(cat))
    return Netlist(blocks=[], parts=[part], nets=[])


def main() -> int:
    ap = argparse.ArgumentParser(description="Sourcing Agent: find and verify LCSC numbers")
    ap.add_argument("netlist", nargs="?", help="path to a netlist.json from output/<name>/")
    ap.add_argument("--part", help="catalog key to source by hand, e.g. RES-0.25W")
    ap.add_argument("--value", help="value for --part, e.g. 2.7k")
    ap.add_argument("--no-pin-check", action="store_true",
                    help="skip the pin-name check (EasyEDA needs no schematic page open)")
    args = ap.parse_args()

    if args.part:
        if not args.value:
            ap.error("--part needs --value")
        netlist, folder = netlist_for_part(args.part, args.value), Path("output") / "sourcing"
    elif args.netlist:
        path = Path(args.netlist)
        netlist, folder = Netlist.model_validate_json(path.read_text(encoding="utf-8")), path.parent
    else:
        ap.error("give a netlist.json path, or --part and --value")

    try:
        result = source_parts(netlist, check_pins=not args.no_pin_check)
    except BridgeError as e:
        print(f"EasyEDA bridge problem: {e}. Start the EasyEDA bridge and try again.")
        return 3

    print_summary(result)
    print(f"\nLog saved to {save_result(result, folder)}")
    if args.netlist:
        sourced = folder / "netlist_sourced.json"
        sourced.write_text(apply_result(netlist, result).model_dump_json(indent=2), encoding="utf-8")
        print(f"Netlist with the new LCSC numbers saved to {sourced}")
    if result.accepted:
        print("These parts are NOT in data/components.json yet. Add them there and ask Hamdan to review.")
    return 1 if result.unresolved else 0


if __name__ == "__main__":
    sys.exit(main())
