"""BOM Verifier: check EVERY LCSC number in a netlist against EasyEDA before anything is built.

The Sourcing Agent only looks at parts that have no LCSC number. This one looks at the parts
that already have one (from the catalog) and asks EasyEDA what each number really is:

  - EasyEDA has the number (exists),
  - the footprint is through-hole (never SMD),
  - resistors: the description must show the right value and power (same strict rule as the
    Sourcing Agent, so a wrong number such as a 0603 chip is caught),
  - other parts: a mismatch in value or MPN is a WARNING (check by hand), never a silent pass,
  - with --pins: the symbol's pin names match our part (places a symbol far from the circuit
    and deletes it again, so a schematic page must be open).

No LLM and no guessing: plain code compares what EasyEDA says with what the catalog says.

  python -m agents.bom_verifier output/dual_rail/netlist.json
  python -m agents.bom_verifier output/dual_rail/netlist.json --pins
  python -m agents.bom_verifier --lcsc C118907 C60620      what does EasyEDA know about these numbers?
Owner: Hamdan.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agents.sourcing_agent import (Need, VerifyFn, _norm, bridge_verifier, candidate_text,
                                   check_candidate, looks_surface_mount)
from core.schemas import Netlist
from easyeda.bridge import BridgeError


@dataclass
class LineCheck:
    lcsc: str
    key: str
    value: str
    refs: list[str]
    name: str | None = None
    footprint: str | None = None
    problems: list[str] = field(default_factory=list)      # blocks the build
    notes: list[str] = field(default_factory=list)         # warnings: check by hand

    @property
    def status(self) -> str:
        return "FAIL" if self.problems else ("WARN" if self.notes else "OK")


@dataclass
class VerifyReport:
    lines: list[LineCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(line.problems for line in self.lines)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "lines": [dict(asdict(line), status=line.status) for line in self.lines]}

    def text(self) -> str:
        out = []
        for line in self.lines:
            out.append(f"  {line.status:4} {line.lcsc:9} {line.key} {line.value}  "
                       f"({', '.join(line.refs)})  [{line.name or '?'} | {line.footprint or '?'}]")
            out += [f"         problem: {p}" for p in line.problems]
            out += [f"         note: {n}" for n in line.notes]
        bad = sum(1 for line in self.lines if line.problems)
        warn = sum(1 for line in self.lines if not line.problems and line.notes)
        out.append(f"  {len(self.lines)} part number(s): {len(self.lines) - bad - warn} ok, "
                   f"{warn} to check by hand, {bad} failed")
        return "\n".join(out)


def _is_resistor(key: str) -> bool:
    return key.upper().startswith("RES-")


def mpn_note(key: str, text: str) -> list[str]:
    """Soft check for ICs and diodes: the catalog key (a real part number) should appear in EasyEDA's text."""
    if not re.search(r"[A-Za-z]", key) or not re.search(r"\d", key) or key.upper().startswith(("CAP-", "POT-")):
        return []
    core = _norm(key).split("-")[0]                              # 1N4007-TP -> 1n4007
    return [] if core in _norm(text) else [f"EasyEDA text does not mention {key}: check the part by hand"]


def check_line(need: Need, lcsc: str, info: dict | None, check_pins: bool = False) -> LineCheck:
    """One catalog number judged against what EasyEDA reported. Pure code, no bridge."""
    line = LineCheck(lcsc, need.key, need.value, list(need.refs),
                     (info or {}).get("name"), (info or {}).get("footprint"))
    problems, notes = check_candidate(need, lcsc, info, check_pins)
    notes = [n for n in notes if "pin names were NOT checked" not in n]   # the sch stage checks pins
    if not _is_resistor(need.key):
        # EasyEDA often has no description for IC/connector records: warn, never block the build
        moved = [p for p in problems if "no name or description" in p]
        problems = [p for p in problems if p not in moved]
        notes += moved
        notes = [n for n in notes if not n.startswith("EasyEDA text does not mention")]      # re-done below
        if info and info.get("found"):
            text = _norm(candidate_text(info))
            missing = [t for t in need.value.split() if re.search(r"\d", t) and _norm(t) not in text]
            if missing and (info.get("name") or info.get("description")):
                notes.append(f"EasyEDA text does not mention {', '.join(missing)}: check the value by hand")
            notes += mpn_note(need.key, candidate_text(info))
    line.problems, line.notes = problems, notes
    return line


def verify_netlist(netlist: Netlist, verify: VerifyFn | None = None, check_pins: bool = False) -> VerifyReport:
    """Check every distinct (LCSC, catalog key, value) in the netlist. A part with no number is a failure."""
    report = VerifyReport()
    groups: dict[tuple[str, str, str], Need] = {}
    for part in netlist.parts:
        k = ((part.lcsc or "").upper(), part.catalog_key, part.value)
        if k in groups:
            groups[k].refs.append(part.ref)
        else:
            groups[k] = Need(part.catalog_key, part.value, part, [part.ref])

    numbered = sorted({k[0] for k in groups if k[0]})
    infos = (verify or bridge_verifier(check_pins=check_pins))(numbered) if numbered else {}
    for (lcsc, _key, _value), need in groups.items():
        if not lcsc:
            report.lines.append(LineCheck("(none)", need.key, need.value, need.refs,
                                          problems=["no LCSC number: run with --source or add it to the catalog"]))
        else:
            report.lines.append(check_line(need, lcsc, infos.get(lcsc), check_pins))
    return report


def probe(ids: list[str], bridge=None) -> list[dict]:
    """What EasyEDA knows about bare LCSC numbers (to try replacement parts before using them)."""
    from easyeda.bridge import Bridge
    from easyeda.spike import js_parts
    return (bridge or Bridge()).run(js_parts([i.upper() for i in ids])) or []


def format_probe(rows: list[dict]) -> str:
    out = []
    for r in rows:
        if not r.get("found"):
            out.append(f"  NOT IN EASYEDA  {r['lcsc']}")
            continue
        smd = " (looks SMD!)" if looks_surface_mount(r.get("footprint")) else ""
        out.append(f"  FOUND  {r['lcsc']}  name={r.get('name') or '?'}  footprint={r.get('footprint') or '?'}{smd}")
        if r.get("description"):
            out.append(f"         {str(r['description'])[:200]}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Check every LCSC number of a netlist against EasyEDA")
    ap.add_argument("netlist", nargs="?", help="path to output/<board>/netlist.json")
    ap.add_argument("--lcsc", nargs="+", metavar="C12345",
                    help="instead of a netlist: show what EasyEDA knows about these LCSC numbers")
    ap.add_argument("--pins", action="store_true", help="also check pin names (needs a schematic page open)")
    args = ap.parse_args()
    if args.lcsc:
        try:
            print(format_probe(probe(args.lcsc)))
        except BridgeError as e:
            print(f"EasyEDA bridge problem: {e}. Start the EasyEDA bridge and try again.")
            return 3
        return 0
    if not args.netlist:
        ap.error("give a netlist.json path, or --lcsc C12345 ...")
    path = Path(args.netlist)
    netlist = Netlist.model_validate_json(path.read_text(encoding="utf-8"))
    try:
        report = verify_netlist(netlist, check_pins=args.pins)
    except BridgeError as e:
        print(f"EasyEDA bridge problem: {e}. Start the EasyEDA bridge and try again.")
        return 3
    print(report.text())
    out = path.parent / "verify_report.json"
    out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    print(f"\nReport saved to {out}")
    return 0 if report.ok else 2


if __name__ == "__main__":
    sys.exit(main())
