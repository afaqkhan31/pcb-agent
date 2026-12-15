"""Sourcing Agent: find and verify LCSC numbers for parts the catalog cannot place yet.

When a netlist has a part without an LCSC number (for example a resistor value that is not in
`lcsc_by_value`, or a part that is not in the catalog), this agent:

  1. searches EasyEDA's own part library (through the bridge) for real parts. This needs no
     Google Search and no paid API: Gemini's Google Search tool is not available on the free tier;
  2. lets Gemini (plain generation, no tools) pick up to MAX_CANDIDATES from that list. If Gemini
     is down, the first search results are used instead. A number that is not in the list is dropped;
  3. checks every proposal with plain code before it can be used:
       - the number is not already the catalog's number for a different part,
       - the number is not already chosen for another part in this run,
       - EasyEDA has it (exists), the footprint is through-hole, and the symbol's pin names
         match the pins of our part,
       - its identity is confirmed from EasyEDA's own text: for a resistor the description must
         say a resistor of the right value and power. No text at all = rejected (never guessed);
  4. keeps the first proposal that passes and logs every rejected proposal with its reason.

Gemini only RANKS real search results. Code decides. The LLM never writes EasyEDA code: the JavaScript below is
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
MAX_RETRIEVED = 30                      # candidates handed to Gemini per part
LCSC_RE = re.compile(r"\bC\d{4,9}\b")
LCSC_FULL = re.compile(r"C\d{4,9}")

SearchFn = Callable[[str, str], str]               # (prompt, system) -> Gemini's text answer
RetrieveFn = Callable[["Need"], list[dict]]        # Need -> real parts {lcsc, name, footprint, description}
VerifyFn = Callable[[list[str]], dict[str, dict]]  # LCSC ids -> {id: EasyEDA info}

RANK_SYSTEM = f"""You choose parts for a tool that makes hand-etched, single-layer through-hole PCBs.
You are given a numbered list of REAL parts from the EasyEDA / LCSC library. Choose from that list only.

Rules:
- Through-hole only (leaded, axial, radial, DIP, TO-220, screw terminal). Never surface-mount
  (0402, 0603, 0805, SOT, SOIC, ...).
- Copy LCSC numbers exactly from the list. Never write a number that is not in the list.
- Give at most {MAX_CANDIDATES} candidates, best first, one per line, in exactly this format:
  C123456 | manufacturer part number | one short reason
- If none of them fits, answer exactly: NONE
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


SMD_EXTRA = re.compile(r"CASE-|(?<![0-9])(3528|3216|7343|6032|2012|1608|1005|0201|2010)(?![0-9])")


def looks_surface_mount(footprint: str | None) -> bool:
    """looks_smd plus tantalum/chip case names such as CASE-B_3528, which looks_smd does not know."""
    return looks_smd(footprint) or bool(SMD_EXTRA.search((footprint or "").upper()))


def candidate_text(item: dict | None) -> str:
    """All descriptive text EasyEDA gave about one part (name, description, raw record).
    The footprint name is NOT included: it says how the part is packaged, not what it is."""
    item = item or {}
    return " ".join(str(item.get(k) or "") for k in ("name", "description", "text")).strip()


def _words(text: str) -> str:
    """Lower-case text with Ω/ohm removed and '2.7 k' closed up to '2.7k', but words kept apart,
    so that '2.7k 250mW' is not read as one number."""
    t = (text or "").lower().replace("µ", "u").replace("μ", "u")
    t = re.sub(r"ω|ohms?", " ", t)
    return re.sub(r"(?<=[0-9.])\s+(?=[kmgrwu])", "", t)


def _has_token(text: str, token: str, before: str = "0-9.") -> bool:
    return re.search(rf"(?<![{before}])" + re.escape(token) + r"(?![0-9])", text) is not None


def power_aliases(watts: float) -> set[str]:
    out = {f"{watts:g}w", f"{round(watts * 1000):g}mw"}
    for num, den in ((1, 16), (1, 10), (1, 8), (1, 4), (1, 2)):
        if abs(watts - num / den) < 1e-9:
            out.add(f"{num}/{den}w")
    return out


def resistor_power(key: str) -> float | None:
    cat = find_part(key) or {}
    if cat.get("power_w"):
        return float(cat["power_w"])
    m = re.search(r"(\d+(?:\.\d+)?)W$", key.upper())
    return float(m.group(1)) if m else None


def identity_problems(need: Need, lcsc: str, text: str) -> list[str]:
    """Is this really the part we need? Judged only from EasyEDA's own text.
    Resistors (RES-*): must say resistor, the right value, the right power, and not surface-mount."""
    if not text.strip():
        return [f"{lcsc}: EasyEDA gave no name or description, so its identity cannot be verified"]
    if not need.key.upper().startswith("RES-"):
        return []
    low = text.lower()
    norm = _words(text)
    problems: list[str] = []
    if not any(w in low for w in ("resistor", "ω", "ohm")):
        problems.append(f"{lcsc}: EasyEDA text does not say this is a resistor")
    first = need.value.split()[0].lower()
    forms = {_words(first).strip()}
    m = re.fullmatch(r"(\d+)\.(\d+)([kmr])", first)
    if m:
        forms.add(f"{m.group(1)}{m.group(3)}{m.group(2)}")             # 2.7k -> 2k7
    if not any(_has_token(norm, f) for f in forms):
        problems.append(f"{lcsc}: EasyEDA text does not show the value {first}")
    watts = resistor_power(need.key)
    if watts and not any(_has_token(norm, a, "0-9./") for a in power_aliases(watts)):
        problems.append(f"{lcsc}: EasyEDA text does not show the power rating {watts:g}W")
    if re.search(r"smd|surface\s*mount", low):
        problems.append(f"{lcsc}: EasyEDA text says surface-mount")
    return problems


def check_candidate(need: Need, lcsc: str, info: dict | None,
                    check_pins: bool = True) -> tuple[list[str], list[str]]:
    """Judge one proposal against what EasyEDA reported. Returns (problems, notes).
    No problems = the proposal may be used."""
    problems: list[str] = []
    notes: list[str] = []
    if not info or not info.get("found"):
        return [f"{lcsc} was not found in the EasyEDA library"], notes

    footprint = info.get("footprint")
    if looks_surface_mount(footprint):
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

    text = info.get("text") or candidate_text(info)
    problems += identity_problems(need, lcsc, text)
    low = text.lower()
    if need.key.upper().startswith("RES-") and (not footprint) and not any(
            w in low for w in ("through hole", "through-hole", "axial", "plugin")):
        problems.append(f"{lcsc}: could not confirm that it is through-hole (no footprint name)")
    if not need.key.upper().startswith("RES-"):
        notes += value_notes(need.value, info.get("name"), info.get("description"))
    return problems, notes


# ------------------------------------------------------------------ search helpers (tested)
def parse_ohms(value: str) -> float | None:
    """'2.7k' -> 2700.0, '470' -> 470.0, '1M' -> 1e6, '2k7' -> 2700.0. None if not a plain resistance."""
    t = _words(value).strip().replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmr]?)", t)
    if m:
        return float(m.group(1)) * {"": 1, "r": 1, "k": 1e3, "m": 1e6}[m.group(2)]
    m = re.fullmatch(r"(\d+)([kmr])(\d+)", t)                    # 2k7
    if m:
        return float(f"{m.group(1)}.{m.group(3)}") * {"r": 1, "k": 1e3, "m": 1e6}[m.group(2)]
    return None


def uniroyal_mpn(value: str) -> str | None:
    """MPN of the UNI-ROYAL MFR0W4F axial 1/4 W 1% metal-film resistor for an E24 value, e.g.
    2.7k -> MFR0W4F2701A50, 240 -> MFR0W4F2400A50, 2.7 -> MFR0W4F2R70A50. None if it cannot be built.
    Same series as the catalog's other 1/4 W resistors, so one exact MPN search replaces a
    generic '2.7k resistor' search that EasyEDA answers with SMD chips."""
    ohms = parse_ohms(value)
    if not ohms or not 1 <= ohms <= 1e7:
        return None
    if ohms < 100:
        s = f"{ohms:.1f}"                       # 2.7 -> 2.7, 47 -> 47.0
        whole, frac = s.split(".")
        code = f"{whole}R{frac}" + ("0" if len(whole) == 1 else "")
    else:
        digits = f"{ohms:.0f}"
        code = f"{digits[:3]}{len(digits) - 3}"
    return f"MFR0W4F{code}A50"


def search_queries(need: Need) -> list[str]:
    """Keyword searches for EasyEDA's library, most specific first (plain code, no LLM)."""
    p = need.part
    queries: list[str] = []
    if not need.key.upper().startswith("RES-"):
        queries.append(need.key)                                  # a real MPN such as LM317T
    elif resistor_power(need.key) == 0.25 and (mpn := uniroyal_mpn(need.value.split()[0])):
        queries.append(mpn)                                       # exact MPN: no SMD noise
    queries.append(f"{need.value} {p.description}")
    queries.append(f"{need.value} {p.package or ''} through hole")
    if need.key.upper().startswith("RES-"):
        queries.append(f"{need.value.split()[0]} ohm axial resistor")
    out: list[str] = []
    for q in queries:
        q = " ".join(q.split())
        if q and q not in out:
            out.append(q)
    return out


def is_pseudo_number(lcsc: str) -> bool:
    """EasyEDA's fuzzy search can return community pseudo-numbers (C99xxxxxxx), not real LCSC parts."""
    digits = lcsc[1:]
    return digits.startswith("99") and len(digits) >= 8


def build_rank_prompt(need: Need, candidates: list[dict]) -> str:
    lines = [f"{i}. {c['lcsc']} | {c.get('name') or '?'} | {c.get('footprint') or '?'} | "
             f"{(c.get('description') or '')[:100]}" for i, c in enumerate(candidates, 1)]
    return build_prompt(need) + "\n\nReal parts found in the EasyEDA library:\n" + "\n".join(lines)


def rank_candidates(need: Need, candidates: list[dict], rank: SearchFn | None = None) -> str:
    """Gemini (no tools) picks from the REAL list. Anything not in the list is dropped. If Gemini
    fails, the first results are used, so the agent still works without it."""
    allowed = {c["lcsc"] for c in candidates}
    try:
        text = (rank or _gemini_rank)(build_rank_prompt(need, candidates), RANK_SYSTEM)
    except Exception as e:                          # quota, no key, network...
        why = f"ranking unavailable: {type(e).__name__}"
        return "\n".join(f"{c['lcsc']} | {c.get('name') or '?'} | first search results ({why})"
                          for c in candidates[:MAX_CANDIDATES])
    chosen = [n for n in extract_lcsc(text) if n in allowed][:MAX_CANDIDATES]
    if not chosen:
        return "NONE"
    by_id = {c["lcsc"]: c for c in candidates}
    return "\n".join(f"{n} | {by_id[n].get('name') or '?'} | picked by Gemini" for n in chosen)


# ------------------------------------------------------------------ Gemini + EasyEDA (not unit-tested)
def _gemini_rank(contents: str, system: str, tries: int = 3) -> str:
    """Plain Gemini generation, NO tools (works on the free tier). Retries on 429/500/503."""
    from google.genai import errors, types

    from agents.llm import MODEL, client

    for attempt in range(1, tries + 1):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=types.GenerateContentConfig(system_instruction=system, temperature=0.1),
            )
            return response.text or ""
        except errors.APIError as e:
            if e.code in RETRY_CODES and attempt < tries:
                print(f"  (Gemini busy: {e.code}. Retrying in {5 * attempt} s...)")
                time.sleep(5 * attempt)
            else:
                raise
    return ""


def js_library_search(query: str, limit: int = 20) -> str:
    """Keyword search in EasyEDA's system library. Fixed template, no // comments."""
    return f"""
const safe = (x) => {{ try {{ return JSON.stringify(x).slice(0, 3000); }} catch (e) {{ return ''; }} }};
const items = await eda.lib_Device.search({js_value(query)}, undefined, undefined, undefined, {int(limit)}, 1);
return (items || []).map(d => ({{ lcsc: d.supplierId, name: d.name, footprint: d.footprintName || (d.footprint && d.footprint.name), description: d.description, raw: safe(d) }}));
"""


def js_inspect(query: str) -> str:
    """Debug helper: the raw EasyEDA records for a search, to see which fields exist."""
    return f"""
const safe = (x) => {{ try {{ return JSON.parse(JSON.stringify(x)); }} catch (e) {{ return String(x); }} }};
const items = await eda.lib_Device.search({js_value(query)}, undefined, undefined, undefined, 3, 1);
const first = (items || [])[0];
let direct = null;
if (first && first.supplierId) {{
  const r = await eda.lib_Device.getByLcscIds(first.supplierId);
  direct = Array.isArray(r) ? r[0] : r;
}}
return {{ search: (items || []).slice(0, 2).map(safe), direct: safe(direct) }};
"""


def bridge_retrieve(bridge: Bridge | None = None, limit: int = 20) -> RetrieveFn:
    """Real parts from EasyEDA's library. BridgeError is NOT caught (no EasyEDA = nothing can be verified)."""
    held = [bridge]

    def retrieve(need: Need) -> list[dict]:
        if held[0] is None:
            held[0] = Bridge()
        found: list[dict] = []
        seen: set[str] = set()
        for query in search_queries(need):
            for item in held[0].run(js_library_search(query, limit)) or []:
                lcsc = str(item.get("lcsc") or "").strip().upper()
                if (not LCSC_FULL.fullmatch(lcsc) or is_pseudo_number(lcsc) or lcsc in seen
                        or looks_surface_mount(item.get("footprint"))):
                    continue
                seen.add(lcsc)
                found.append({"lcsc": lcsc, "name": item.get("name"), "footprint": item.get("footprint"),
                              "description": item.get("description"), "text": item.get("raw")})
        return found[:MAX_RETRIEVED]
    return retrieve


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
                 max_candidates: int = MAX_CANDIDATES, check_pins: bool = True,
                 retrieve: RetrieveFn | None = None, rank: SearchFn | None = None) -> SourcingResult:
    """Find and verify an LCSC number for every part that has none. Never raises for a
    failed search; raises BridgeError if EasyEDA cannot be reached (nothing can be verified).

    Default: `retrieve` (EasyEDA library search) then `rank` (Gemini, no tools). Passing `search`
    replaces both with one function (prompt, system) -> text."""
    result = SourcingResult()
    needs = find_needs(netlist)
    if not needs:
        result.log.append("sourcing: every part already has an LCSC number")
        return result

    verify = verify or bridge_verifier(check_pins=check_pins)
    if search is None:
        retrieve = retrieve or bridge_retrieve()

        def search_for(need: Need) -> str:
            found = retrieve(need)
            candidates = [c for c in found if not identity_problems(need, c["lcsc"], candidate_text(c))]
            result.log.append(f"sourcing: {need.label}: EasyEDA library search returned {len(found)} "
                              f"candidate(s), {len(candidates)} look like the right part")
            for c in candidates:
                retrieved[c["lcsc"]] = c
            return rank_candidates(need, candidates, rank) if candidates else "NONE"
    else:
        def search_for(need: Need) -> str:
            return search(build_prompt(need), RANK_SYSTEM)
    chosen: dict[str, str] = {}                     # LCSC number -> part label, this run
    retrieved: dict[str, dict] = {}                 # LCSC number -> what the library search told us

    def reject(need: Need, lcsc: str, reason: str) -> None:
        result.rejected.append(Rejection(need.label, lcsc, reason))
        result.log.append(f"sourcing: {need.label}: REJECTED {lcsc}: {reason}")

    for need in needs:
        try:
            answer = search_for(need)
        except BridgeError:
            raise                                   # no EasyEDA: nothing can be verified
        except Exception as e:                      # API down, no key, quota...
            result.unresolved.append(need.label)
            result.log.append(f"sourcing: {need.label}: search failed ({type(e).__name__}: {e})")
            continue

        proposals = extract_lcsc(answer)[:max_candidates]
        if not proposals:
            result.unresolved.append(need.label)
            result.log.append(f"sourcing: {need.label}: no LCSC number was proposed")
            continue
        result.log.append(f"sourcing: {need.label}: proposed {', '.join(proposals)}")

        usable = []
        for lcsc in proposals:
            if lcsc in chosen:
                reject(need, lcsc, f"already chosen for {chosen[lcsc]} in this run")
            elif (reason := catalog_conflict(need, lcsc)):
                reject(need, lcsc, reason)
            else:
                usable.append(lcsc)

        infos = verify(usable) if usable else {}
        for lcsc in usable:                         # fill gaps in EasyEDA's answer with the search record
            info, found = infos.get(lcsc), retrieved.get(lcsc)
            if info is not None and found:
                for k in ("name", "description", "footprint"):
                    info[k] = info.get(k) or found.get(k)
                info["text"] = (candidate_text(info) + " " + candidate_text(found)).strip()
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
    ap.add_argument("--inspect", metavar="QUERY",
                    help="debug: print the raw EasyEDA records for a search, e.g. --inspect \"2.7k resistor\"")
    ap.add_argument("--no-pin-check", action="store_true",
                    help="skip the pin-name check (EasyEDA needs no schematic page open)")
    args = ap.parse_args()

    if args.inspect:
        try:
            print(json.dumps(Bridge().run(js_inspect(args.inspect)), indent=2, ensure_ascii=False)[:8000])
        except BridgeError as e:
            print(f"EasyEDA bridge problem: {e}")
            return 3
        return 0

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
