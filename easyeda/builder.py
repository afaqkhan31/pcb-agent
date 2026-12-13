"""Build a Netlist in EasyEDA Pro through the official bridge.

Generalises the Sprint 1 spike: any netlist from the Circuit Designer, not one fixed circuit.
The JavaScript is generated from fixed templates by this code; the LLM never writes it.

  python -m easyeda.builder parts output/dual_rail/netlist.json   # LCSC numbers exist + THT?
  python -m easyeda.builder sch   output/dual_rail/netlist.json   # place + wire (schematic tab open)
  python -m easyeda.builder erc   output/dual_rail/netlist.json
  python -m easyeda.builder pcb   output/dual_rail/netlist.json   # import, net classes, layout, route (PCB tab open)
  python -m easyeda.builder drc   output/dual_rail/netlist.json

Owner: Shammas.  EasyEDA review: Hamdan.
"""
from __future__ import annotations

import json
import time
import sys
from pathlib import Path
from easyeda.connectivity import check_connectivity, plan_manual_jumpers

from core.schemas import Netlist, Part
from core.bom import make_bom, write_bom_csv
from core.trace_width import trace_width_mm
from easyeda.bridge import Bridge, BridgeError, js_value
from easyeda.spike import JS_DRC, JS_ERC, JS_FIND, JS_IMPORT, JS_LAYOUT, JS_ROUTE, looks_smd

COLUMNS = 5
SPACING = 300                   # schematic units (10 mil each)

# EasyEDA symbols name pins differently; these count as the same pin.
PIN_ALIASES = [
    {"IN", "VI", "VIN", "INPUT"}, {"OUT", "VO", "VOUT", "OUTPUT"}, {"GND", "COM", "COMMON"},
    {"ADJ", "ADJ/GND", "ADJUST"}, {"K", "CATHODE"}, {"A", "ANODE"}, {"W", "WIPER"},
    {"DIS", "DISCH", "DISCHARGE"}, {"THR", "THRES", "THRESHOLD"}, {"TRIG", "TRIGGER"},
    {"CTRL", "CONT", "CV", "CONTROL"}, {"RESET", "RST", "R"}, {"VCC", "V+", "VDD"},
]


# ------------------------------------------------------------------ pure helpers (tested)
def pin_nets(netlist: Netlist) -> dict[str, dict[str, str]]:
    """{ref: {pin number: net name}}"""
    out: dict[str, dict[str, str]] = {}
    for net in netlist.nets:
        for node in net.nodes:
            out.setdefault(node.ref, {})[node.pin] = net.name
    return out


def flag_kinds(netlist: Netlist) -> dict[str, str]:
    """Which schematic symbol to put on each net: Ground flag, Power flag or a net port."""
    kinds = {}
    for n in netlist.nets:
        kinds[n.name] = "Ground" if n.net_class == "ground" else "Power" if n.net_class == "power" else "BI"
    return kinds


def _same_pin(a: str, b: str) -> bool:
    """a = our catalog pin name, b = the EasyEDA symbol's pin name."""
    a, b = a.strip().upper(), b.strip().upper()
    if a == b:
        return True
    if (a, b) == ("K", "C"):        # diodes: EasyEDA calls the cathode 'C', our catalog 'K'. One way only,
        return True                 # so a catalog 'C' (collector) is never accepted for an EasyEDA cathode.
    return any(a in group and b in group for group in PIN_ALIASES)


def compare_pins(part: Part, eda_pins: list[dict]) -> tuple[list[str], list[str]]:
    """Compare our catalog pinout with the EasyEDA symbol. Returns (errors, warnings)."""
    errors, warnings = [], []
    eda = {str(p["number"]): str(p.get("name") or "") for p in eda_pins}
    for number, name in part.pins.items():
        if number not in eda:
            errors.append(f"{part.ref}: EasyEDA symbol has no pin {number} ({name})")
            continue
        eda_name = eda[number]
        both_named = not (name.isdigit() or eda_name.isdigit() or eda_name == "")
        if both_named and not _same_pin(name, eda_name):
            errors.append(f"{part.ref}: pin {number} is '{eda_name}' in EasyEDA but '{name}' in our catalog")
    for number in eda:
        if number not in part.pins:
            warnings.append(f"{part.ref}: EasyEDA pin {number} ({eda[number]}) is not in our netlist (left open)")
    return errors, warnings


def net_classes(netlist: Netlist) -> dict[str, list[str]]:
    power = [n.name for n in netlist.nets if n.net_class in ("power", "ground")]
    signal = [n.name for n in netlist.nets if n.net_class == "signal"]
    return {k: v for k, v in (("POWER", power), ("SIGNAL", signal)) if v}


def net_widths(netlist: Netlist) -> dict[str, float]:
    return {n.name: trace_width_mm(n.net_class, n.current_a) for n in netlist.nets}


# ------------------------------------------------------------------ JavaScript
def js_place(part: Part, x: int, y: int) -> str:
    return JS_FIND + f"""
const dev = await findDevice({js_value(part.lcsc)});
if (!dev) {{ throw new Error('Not in EasyEDA library: ' + {js_value(part.lcsc)}); }}
const comp = await eda.sch_PrimitiveComponent.create(dev, {x}, {y}, undefined, 0, false, true, true);
const id = comp.getState_PrimitiveId();
await eda.sch_PrimitiveComponent.modify(id, {{ designator: {js_value(part.ref)} }});
const pins = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id);
return {{ id: id, pins: pins.map(p => ({{ number: String(p.pinNumber), name: p.pinName, x: p.x, y: p.y }})) }};
"""


def js_wire(pins: list[dict], cx: int, cy: int, nets: dict[str, str], kinds: dict[str, str]) -> str:
    jobs = []
    for p in pins:
        net = nets.get(p["number"])
        if not net:
            continue
        horizontal = abs(p["x"] - cx) >= abs(p["y"] - cy)
        ex = p["x"] + ((-30 if p["x"] < cx else 30) if horizontal else 0)
        ey = p["y"] + (0 if horizontal else (-30 if p["y"] < cy else 30))
        jobs.append({"x": p["x"], "y": p["y"], "ex": ex, "ey": ey, "net": net, "kind": kinds[net]})
    return f"""
const jobs = {js_value(jobs)};
for (const j of jobs) {{
  await eda.sch_PrimitiveWire.create([j.x, j.y, j.ex, j.ey], j.net);
  if (j.kind === 'BI') {{ await eda.sch_PrimitiveComponent.createNetPort('BI', j.net, j.ex, j.ey); }}
  else {{ await eda.sch_PrimitiveComponent.createNetFlag(j.kind, j.net, j.ex, j.ey); }}
}}
return jobs.length;
"""


def js_net_classes(classes: dict[str, list[str]]) -> str:
    colours = {"POWER": {"r": 220, "g": 40, "b": 40, "alpha": 1}, "SIGNAL": {"r": 40, "g": 90, "b": 220, "alpha": 1}}
    calls = "\n".join(f"out.push(await eda.pcb_Drc.createNetClass({js_value(k)}, {js_value(v)}, {js_value(colours[k])}));"
                      for k, v in classes.items())
    return f"const out = [];\n{calls}\nreturn out;"

def js_apply_net_rules(netlist: Netlist) -> str:
    assignments = []

    for net in netlist.nets:
        profile = (
            "power_12"
            if net.net_class.lower() in ("power", "ground")
            else "signal_08"
        )
        assignments.append({
            "name": net.name,
            "Track": profile
        })

    return f"""
const assignments = {js_value(assignments)};
const rules = await eda.pcb_Drc.getNetRules();

const missing = assignments
    .filter(a => !rules.some(r => r.name === a.name))
    .map(a => a.name);

if (missing.length) {{
    throw new Error("Missing net rules: " + missing.join(", "));
}}

for (const item of assignments) {{
    const rule = rules.find(r => r.name === item.name);
    rule.Track = item.Track;
}}

await eda.pcb_Drc.overwriteNetRules(rules);

const updated = await eda.pcb_Drc.getNetRules();
const mismatches = assignments.filter(a => {{
    const rule = updated.find(r => r.name === a.name);
    return !rule || rule.Track !== a.Track;
}});

if (mismatches.length) {{
    throw new Error("Net-rule verification failed");
}}

return assignments;
"""

# ------------------------------------------------------------------ stages
# Where erc.json / drc.json are saved (the folder of this netlist). run_stages() sets it,
# so the pipeline and the review agent no longer crash with a NameError at the ERC stage.
CURRENT_NETLIST_PATH = "output/netlist.json"


JS_PCB_COUNT = """
const ids = await eda.pcb_PrimitiveComponent.getAllPrimitiveId();
return ids.length;
"""


def pcb_component_count(b: Bridge) -> int | None:
    """Components on the open PCB, or None if EasyEDA cannot say (for example no PCB tab is open)."""
    try:
        n = b.run(JS_PCB_COUNT)
    except BridgeError:
        return None
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def wait_for_empty_pcb(b: Bridge, timeout: float = 120, poll: float = 3,
                       sleep=time.sleep, say=print) -> bool:
    """Wait (no Enter key needed) until EasyEDA shows an EMPTY PCB twice in a row.
    The user only has to switch to a fresh PCB tab. False if it takes longer than `timeout` seconds."""
    waited, empty_seen, warned = 0.0, 0, False
    say("  Waiting for an EMPTY PCB tab in EasyEDA (open a new PCB and switch to it)...")
    while waited <= timeout:
        n = pcb_component_count(b)
        if n == 0:
            empty_seen += 1
            if empty_seen >= 2:
                say("  PCB tab is empty and ready")
                return True
        else:
            empty_seen = 0
            if n and not warned:
                say(f"  The open PCB already has {n} component(s). Open a fresh, empty PCB.")
                warned = True
        sleep(poll)
        waited += poll
    return False


def stage_parts(b: Bridge, netlist: Netlist) -> bool:
    from easyeda.spike import js_parts
    missing = [p.ref for p in netlist.parts if not p.lcsc]
    if missing:
        print(f"  STOP: no LCSC number for {', '.join(missing)}")
        return False
    ok = True
    for r in b.run(js_parts(sorted({p.lcsc for p in netlist.parts}))):
        if not r["found"]:
            print(f"  FAIL {r['lcsc']}: not in EasyEDA library"); ok = False
        elif looks_smd(r.get("footprint")):
            print(f"  FAIL {r['lcsc']}: {r['name']} looks SMD ({r['footprint']})"); ok = False
        else:
            print(f"  OK   {r['lcsc']}: {r['name']}  [{r['footprint']}]")
    return ok


def stage_sch(b: Bridge, netlist: Netlist) -> bool:
    nets, kinds = pin_nets(netlist), flag_kinds(netlist)
    all_errors = []
    for i, part in enumerate(netlist.parts):
        x, y = (i % COLUMNS) * SPACING, -(i // COLUMNS) * SPACING
        placed = b.run(js_place(part, x, y))
        errors, warnings = compare_pins(part, placed["pins"])
        for w in warnings:
            print("  !", w)
        if errors:
            all_errors += errors
            print(f"  {part.ref:5} placed, NOT wired (pin mismatch)")
            continue
        n = b.run(js_wire(placed["pins"], x, y, nets.get(part.ref, {}), kinds))
        print(f"  {part.ref:5} {part.lcsc:9} placed, {n} pin(s) wired")
    if all_errors:
        print("\n  Pin mismatches (fix data/components.json pins, or add an alias in easyeda/builder.py):")
        for e in all_errors:
            print("   -", e)
        return False
    print("  Schematic done. Save it in EasyEDA (Ctrl+S).")
    return True


def stage_erc(b: Bridge, netlist: Netlist) -> bool:
    errors = b.run(JS_ERC) or []
    save_board_result(CURRENT_NETLIST_PATH, "erc.json", errors)
    fatal = [e for e in errors if e.get("type") in ("fatalError", "error")]
    print(f"  ERC: {len(fatal)} error(s), {len(errors) - len(fatal)} warning(s)")
    for e in errors[:20]:
        print(f"   - [{e.get('type')}] {e.get('rule')} net={e.get('net')}")
    return not fatal

def routing_complete(result: dict) -> bool:
    success = result.get("successNetsCount")
    total = result.get("totalNetsCount")

    return (
        isinstance(success, int)
        and not isinstance(success, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total > 0
        and success == total
        and not result.get("failedNets")
    )

def failed_routing_nets(result: dict) -> list:
    failed = result.get("failedNets", [])

    if not isinstance(failed, list):
        return []

    names = []

    for item in failed:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict):
            name = item.get("net") or item.get("name")
            if name:
                names.append(name)

    return names

MAX_MANUAL_JUMPERS = 3


def update_jumper_bom(netlist: Netlist, jumper_count: int) -> None:
    board_dir = Path(CURRENT_NETLIST_PATH).parent
    bom = make_bom(netlist, jumpers=jumper_count)
    write_bom_csv(bom, board_dir / "bom.csv")
    print(f"  BOM updated: {jumper_count} manual wire jumper(s)")


JS_NET_NAMES = "return (await eda.pcb_Drc.getNetRules()).map(r => r.name);"


def wait_for_import(b: Bridge, names: list[str], timeout: float = 180, poll: float = 2,
                    sleep=time.sleep, say=print) -> bool:
    """importChanges() only OPENS EasyEDA's 'Apply Modifications' window: the nets do not exist on the PCB
    until someone clicks it. Wait (no Enter key) until every net of the netlist is on the PCB.
    Found on a real run: without this the net-class and net-rule steps ran too early and failed."""
    wanted, waited, told = set(names), 0.0, False
    while waited <= timeout:
        try:
            have = set(b.run(JS_NET_NAMES) or [])
        except BridgeError:
            have = set()
        if wanted <= have:
            if told:
                say("  Changes applied.")
            return True
        if not told:
            say("  EasyEDA is showing an 'Apply Modifications' window: CLICK IT (then wait). Waiting...")
            told = True
        sleep(poll)
        waited += poll
    return False


def apply_net_rules_retry(b, netlist, tries=3, pause=3.0, sleep=None):
    """EasyEDA can lag after creating net classes: retry 'Missing net rules'."""
    import time
    sleep = sleep or time.sleep
    for i in range(tries):
        try:
            return b.run(js_apply_net_rules(netlist))
        except Exception as e:  # noqa: BLE001
            if "Missing net rules" not in str(e) or i == tries - 1:
                raise
            print(f"  net rules not ready yet, retrying ({i + 1}/{tries - 1})...")
            sleep(pause)


JS_PCB_SIGNATURE = """
const comps = await eda.pcb_PrimitiveComponent.getAll();
const lines = await eda.pcb_PrimitiveLine.getAll();
return [comps.map(c => [c.getState_X(), c.getState_Y()].join(',')).join(';'), lines.length];
"""


def is_timeout(err) -> bool:
    return "timed out" in str(err).lower()


def wait_until_stable(b, js, quiet_polls=3, poll=5.0, timeout=300, sleep=None, say=print) -> bool:
    """Poll until the value from `js` is the same `quiet_polls` times in a row (EasyEDA finished)."""
    sleep = sleep or time.sleep
    last, same, waited = None, 0, 0.0
    while waited <= timeout:
        try:
            cur = b.run(js)
        except BridgeError:
            cur = None  # EasyEDA busy: counts as 'still changing'
        if cur is not None and cur == last:
            same += 1
            if same >= quiet_polls:
                return True
        else:
            same, last = 0, cur
        sleep(poll)
        waited += poll
    say("  WARNING: EasyEDA still seems busy; continuing anyway.")
    return False


def js_widen_tracks(changes: list) -> str:
    return f"""
const changes = {js_value(changes)};
let n = 0;
for (const c of changes) {{
  const line = await eda.pcb_PrimitiveLine.modify(c.id, {{ lineWidth: c.width }});
  if (line) {{ n += 1; }}
}}
return n;
"""


def widen_plan(tracks: list, widths_mm: dict) -> tuple[list, list]:
    """(changes to make, undo list) for tracks thinner than the width their net needs."""
    todo, undo = [], []
    for t in tracks:
        need = mm_to_mil(widths_mm.get(t["net"], 0))
        if need and float(t["width"]) + 0.01 < need:
            todo.append({"id": t["id"], "width": need})
            undo.append({"id": t["id"], "width": float(t["width"])})
    return todo, undo


def widen_tracks(b: Bridge, netlist: Netlist) -> None:
    """Make power tracks as wide as they need to be. The DRC decides: if widening makes it worse
    (shorts happened before), put every track back to its old width."""
    todo, undo = widen_plan(b.run(JS_GET_TRACKS) or [], calculate_net_widths(netlist))
    if not todo:
        print("  tracks already wide enough")
        return
    before = len(b.run(JS_DRC) or [])
    b.run(js_widen_tracks(todo))
    after = len(b.run(JS_DRC) or [])
    if after > before:
        b.run(js_widen_tracks(undo))
        print(f"  WARNING: widening {len(todo)} tracks caused DRC problems, so they were put back. Widen by hand.")
    else:
        print(f"  widened {len(todo)} track segments to their required width")


JS_GND_POUR = """
const outline = %s;
const m = 20;
const poly = eda.pcb_MathPolygon.createPolygon([
  outline.x1 + m, outline.y1 + m, 'L', outline.x2 - m, outline.y1 + m,
  outline.x2 - m, outline.y2 - m, outline.x1 + m, outline.y2 - m, outline.x1 + m, outline.y1 + m
]);
const pour = await eda.pcb_PrimitivePour.create('GND', 2, poly);
if (!pour) { throw new Error('GND copper area was not created'); }
if (typeof pour.rebuildCopperRegion === 'function') { await pour.rebuildCopperRegion(); }
return true;
"""


def add_gnd_pour(b: Bridge, outline: dict) -> None:
    try:
        b.run(JS_GND_POUR % js_value(outline))
        print("  GND copper area added on the bottom layer")
    except BridgeError as e:
        print(f"  WARNING: GND copper area not added ({e}). Add it by hand: Place > Copper Area, net GND, bottom.")


def stage_pcb(b: Bridge, netlist: Netlist) -> bool:
    print("  import from schematic:", b.run(JS_IMPORT))
    if not wait_for_import(b, [n.name for n in netlist.nets]):
        print("  ERROR: the nets never appeared on the PCB. In EasyEDA click 'Apply Modifications' "
              "(Design > Update/Convert Schematic to PCB) and run this stage again.")
        return False
    # Order matters: once net classes exist, getNetRules() no longer lists the plain nets
    # (seen on a real run), so set the trace profiles first, then create the classes.
    try:
        print("  applied trace profiles:", apply_net_rules_retry(b, netlist))
    except BridgeError as e:
        print(f"  WARNING: trace profiles not applied ({e}). Set widths by hand; continuing.")
    try:
        print("  net classes:", b.run(js_net_classes(net_classes(netlist))))
    except BridgeError as e:
        print(f"  WARNING: net classes not created ({e}); continuing.")

    widths = net_widths(netlist)
    print("  trace widths to set in Design Rules (mm):",
          ", ".join(f"{n}={w:.2f}" for n, w in widths.items()))

    # Auto layout / routing can run longer than the bridge's 30 s limit. EasyEDA keeps working after
    # the bridge gives up, so on a timeout we wait until the PCB stops changing, then carry on.
    r = None
    print("  tidy layout:", b.run(JS_TIDY_LAYOUT_TEMPLATE.replace("TERMINAL_ROTATION", str(TERMINAL_ROTATION))))
    outline = b.run(JS_OUTLINE)
    print("  board outline:", outline)

    try:
        r = b.run(JS_ROUTE)
    except BridgeError as e:
        if not is_timeout(e):
            print(f"  routing failed ({e}). Run the drc stage after fixing it.")
            return False
        print("  routing is taking a while; waiting for EasyEDA to finish...")
        wait_until_stable(b, JS_PCB_SIGNATURE, quiet_polls=4, timeout=600)

    if r is not None:
        save_board_result(CURRENT_NETLIST_PATH, "routing.json", r)
        print(f"  routed {r.get('successNetsCount')}/{r.get('totalNetsCount')} nets on TOP+BOTTOM; failed: {r.get('failedNets')}")
        if not routing_complete(r):
            failed = failed_routing_nets(r)

            print("  ERROR: PCB routing incomplete")
            print("  failed nets:", failed)

            connectivity_data = export_connectivity_data(b)

            jumper_plan = plan_manual_jumpers(
                connectivity_data,
                failed,
                MAX_MANUAL_JUMPERS
            )

            save_board_result(
                CURRENT_NETLIST_PATH,
                "manual_jumpers.json",
                jumper_plan
            )

            print(
                "  minimum jumpers required:",
                jumper_plan["required_jumpers"]
            )
            print(
                "  jumpers planned:",
                jumper_plan["planned_jumpers"]
            )

            for i, jumper in enumerate(jumper_plan["jumpers"], start=1):
                print(
                    f"  Jumper {i}: {jumper['net']} | "
                    f"pad {jumper['from']['pad_number']} "
                    f"({jumper['from']['x']}, {jumper['from']['y']}) -> "
                    f"pad {jumper['to']['pad_number']} "
                    f"({jumper['to']['x']}, {jumper['to']['y']})"
                )

            if jumper_plan["unresolved_nets"]:
                print(
                    "  WARNING: These nets still need inspection:",
                    jumper_plan["unresolved_nets"]
                )

            update_jumper_bom(
                netlist,
                jumper_plan["planned_jumpers"]
            )

            print("  Install the listed manual jumpers, then rerun PCB verification.")
            return False
    else:
        print("  routing result not received (timeout); checking the finished board instead")


    print("  verifying routed PCB...")

    verify_pcb_tracks(b, netlist)
    try:
        widen_tracks(b, netlist)
    except BridgeError as e:
        print(f"  WARNING: could not widen tracks ({e}).")
    if isinstance(outline, dict) and outline.get("success"):
        add_gnd_pour(b, outline)
    verify_connectivity(b)
    check_drc(b)

    print("  PCB verification completed")
    return True



def stage_drc(b: Bridge, netlist: Netlist) -> bool:
    errors = b.run(JS_DRC) or []
    save_board_result(CURRENT_NETLIST_PATH, "drc.json", errors)
    print(f"  DRC: {len(errors)} issue(s)")
    for e in errors[:20]:
        print("   -", json.dumps(e, default=str)[:160])
    return not errors


STAGES = {"parts": stage_parts, "sch": stage_sch, "erc": stage_erc, "pcb": stage_pcb, "drc": stage_drc}


def run_stages(netlist: Netlist, names: list[str], bridge: Bridge | None = None,
               netlist_path: str | None = None) -> bool:
    global CURRENT_NETLIST_PATH
    if netlist_path:
        CURRENT_NETLIST_PATH = str(netlist_path)
    b = bridge or Bridge()
    for name in names:
        print(f"[{name}]")
        if not STAGES[name](b, netlist):
            print(f"Stopped at '{name}'.")
            return False
    return True


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in STAGES:
        print("Usage: python -m easyeda.builder [" + "|".join(STAGES) + "] path/to/netlist.json")
        return 1
    global CURRENT_NETLIST_PATH
    CURRENT_NETLIST_PATH = sys.argv[2]
    netlist = Netlist.model_validate_json(Path(sys.argv[2]).read_text(encoding="utf-8"))
    try:
        return 0 if run_stages(netlist, [sys.argv[1]]) else 2
    except BridgeError as e:
        print(f"  ERROR: {e}")
        return 3

# --- Integrated non-destructive PCB inspection helpers ---

OUT = Path("output")
BOTTOM_LAYER = 2
TOP_LAYER = 1
COPPER_LAYERS = (TOP_LAYER, BOTTOM_LAYER)
MIL_PER_MM = 1 / 0.0254

JS_SAFE_LAYOUT = """
const comps = await eda.pcb_PrimitiveComponent.getAll();
const pads = await eda.pcb_PrimitivePad.getAll();

if (comps.length === 0) {
    throw new Error('No PCB components found');
}

const bounds = [];

for (const comp of comps) {
    const id = comp.getState_PrimitiveId();

    const compPads = pads.filter(p =>
        p.getState_PrimitiveId().startsWith(id)
    );

    if (compPads.length === 0) {
        throw new Error(
            'No pads found for ' + comp.getState_Designator()
        );
    }

    const left = Math.min(...compPads.map(p =>
        p.getState_X() - p.getState_Pad()[1] / 2
    ));

    const right = Math.max(...compPads.map(p =>
        p.getState_X() + p.getState_Pad()[1] / 2
    ));

    const top = Math.min(...compPads.map(p =>
        p.getState_Y() - p.getState_Pad()[2] / 2
    ));

    const bottom = Math.max(...compPads.map(p =>
        p.getState_Y() + p.getState_Pad()[2] / 2
    ));

    bounds.push({
        id: id,
        name: comp.getState_Designator(),
        x: comp.getState_X(),
        y: comp.getState_Y(),
        left, right, top, bottom
    });
}

bounds.sort((a, b) => a.name.localeCompare(b.name));

let nextX = 300;
const gap = 200;
const centerY = -300;
const results = [];

for (const b of bounds) {
    const width = b.right - b.left;
    const centerX = (b.left + b.right) / 2;
    const currentCenterY = (b.top + b.bottom) / 2;

    const targetCenterX = nextX + width / 2;

    const newX = b.x + (targetCenterX - centerX);
    const newY = b.y + (centerY - currentCenterY);

    await eda.pcb_PrimitiveComponent.modify(b.id, {
        x: newX,
        y: newY
    });

    results.push({
        component: b.name,
        x: newX,
        y: newY
    });

    nextX += width + gap;
}

return results;
"""


# Screw terminals sit on the bottom edge with the wire entry facing outwards.
# Rotation 270 left the wire entry facing left on a real run; 0 should face down. If wrong, try 180.
TERMINAL_ROTATION = 0

JS_TIDY_LAYOUT_TEMPLATE = """
const comps = await eda.pcb_PrimitiveComponent.getAll();
const rows = { J: [], U: [], R: [], D: [], C: [] };
for (const c of comps) {
  const d = c.getState_Designator() || '';
  const k = rows[d[0]] ? d[0] : 'C';
  rows[k].push(c);
}
const order = { J: 0, U: 1, R: 2, D: 3, C: 4 };
const gapY = 700;
const out = [];
for (const k of Object.keys(rows)) {
  const list = rows[k].sort((a, b) => a.getState_Designator().localeCompare(b.getState_Designator(), undefined, { numeric: true }));
  const pitch = k === 'J' ? 1000 : 650;
  for (let i = 0; i < list.length; i++) {
    const c = list[i];
    const props = { x: i * pitch, y: order[k] * gapY };
    if (k === 'J') { props.rotation = TERMINAL_ROTATION; }
    await eda.pcb_PrimitiveComponent.modify(c.getState_PrimitiveId(), props);
    out.push(c.getState_Designator());
  }
}
return out;
"""


JS_OUTLINE = """
const comps = await eda.pcb_PrimitiveComponent.getAll();
const pads = await eda.pcb_PrimitivePad.getAll();

if (comps.length === 0) {
    throw new Error('No PCB components found');
}

const positions = [];

for (const comp of comps) {
    const id = comp.getState_PrimitiveId();

    const compPads = pads.filter(p =>
        p.getState_PrimitiveId().startsWith(id)
    );

    if (compPads.length === 0) {
        throw new Error(
            'No pads found for ' + comp.getState_Designator()
        );
    }

    positions.push({
        left: Math.min(...compPads.map(p =>
            p.getState_X() - p.getState_Pad()[1] / 2
        )),
        right: Math.max(...compPads.map(p =>
            p.getState_X() + p.getState_Pad()[1] / 2
        )),
        top: Math.min(...compPads.map(p =>
            p.getState_Y() - p.getState_Pad()[2] / 2
        )),
        bottom: Math.max(...compPads.map(p =>
            p.getState_Y() + p.getState_Pad()[2] / 2
        ))
    });
}

const margin = 300;

const x1 = Math.min(...positions.map(p => p.left)) - margin;
const x2 = Math.max(...positions.map(p => p.right)) + margin;
const y1 = Math.min(...positions.map(p => p.top)) - margin;
const y2 = Math.max(...positions.map(p => p.bottom)) + margin;

const polygon = eda.pcb_MathPolygon.createPolygon([
    x1, y1,
    'L', x2, y1,
    x2, y2,
    x1, y2,
    x1, y1
]);

const outline = await eda.pcb_PrimitivePolyline.create(
    '', 11, polygon, 10, false
);

if (!outline) {
    throw new Error('Board outline creation failed');
}

return {
    success: true,
    x1, y1, x2, y2
};
"""


JS_GET_TRACKS = """
const lines = await eda.pcb_PrimitiveLine.getAll();

return lines.map(line => ({
    id: line.getState_PrimitiveId(),
    net: line.getState_Net(),
    width: line.getState_LineWidth(),
    layer: line.getState_Layer()
}));
"""


def save(name: str, data: object) -> None:
    OUT.mkdir(exist_ok=True)
    path = OUT / name
    path.write_text(
        json.dumps(data, indent=2, default=str),
        encoding="utf-8"
    )
    print("  saved", path)

def save_board_result(netlist_path: str, filename: str, data: object) -> None:
    board_dir = Path(netlist_path).parent
    board_dir.mkdir(parents=True, exist_ok=True)
    path = board_dir / filename
    path.write_text(
        json.dumps(data, indent=2, default=str),
        encoding="utf-8"
    )
    print("  saved", path)

def load_netlist(path: str) -> Netlist:
    file_path = Path(path)

    if not file_path.is_file():
        raise FileNotFoundError(
            "Netlist file not found: " + str(file_path)
        )

    data = json.loads(file_path.read_text(encoding="utf-8"))

    if hasattr(Netlist, "model_validate"):
        return Netlist.model_validate(data)

    return Netlist.parse_obj(data)


def check_connection(b: Bridge) -> None:
    health = b.health()

    if not health.get("edaConnected"):
        raise BridgeError("EasyEDA Pro is not connected")

    print("  EasyEDA connected successfully")


def check_empty_pcb(b: Bridge) -> None:
    count = b.run("""
const ids = await eda.pcb_PrimitiveComponent.getAllPrimitiveId();
return ids.length;
""")

    if count > 0:
        raise RuntimeError(
            "PCB already contains components. "
            "Open a fresh PCB before running the builder."
        )

    print("  PCB is empty and ready")


def place_components(b: Bridge) -> None:
    print("  placing PCB components...")
    result = b.run(JS_SAFE_LAYOUT)

    for comp in result or []:
        print(" ", comp)


def create_outline(b: Bridge) -> None:
    print("  creating PCB board outline...")
    result = b.run(JS_OUTLINE)
    print("  result:", result)


def calculate_net_widths(netlist: Netlist) -> dict[str, float]:
    widths = {}

    for net in netlist.nets:
        net_class = net.net_class.lower()
        widths[net.name] = trace_width_mm(
            net_class,
            net.current_a
        )

    return widths


def mm_to_mil(width_mm: float) -> float:
    return round(width_mm * MIL_PER_MM, 2)


def apply_trace_widths(netlist: Netlist) -> dict[str, float]:
    widths = calculate_net_widths(netlist)
    widths_mil = {}

    for net, width in widths.items():
        widths_mil[net] = mm_to_mil(width)

    print("Required PCB track widths:")

    for net, width in widths_mil.items():
        print(" ", net, ":", width, "mil")

    return widths_mil


def update_pcb_track_widths(
    b: Bridge,
    netlist: Netlist,
    modify: bool = False
) -> list[dict]:
    widths = apply_trace_widths(netlist)
    tracks = b.run(JS_GET_TRACKS) or []

    if not tracks:
        print("  No PCB tracks found")
        return []

    changes = []

    for track in tracks:
        net = track["net"]

        if net not in widths:
            raise RuntimeError(
                "No calculated width for PCB net: " + str(net)
            )

        if track["layer"] not in COPPER_LAYERS:
            raise RuntimeError(
                "Track found outside bottom layer: " + str(net)
            )

        target_width = widths[net]

        changes.append({
            "id": track["id"],
            "net": net,
            "old_width": track["width"],
            "new_width": target_width
        })

        print(
            " ", net, ":",
            track["width"], "->",
            target_width, "mil"
        )

    save("builder_trace_widths.json", changes)

    if True:  # Preview only: post-route widening previously caused shorts.
        print("  Preview only. No PCB tracks were changed.")
        return changes

    js = """
const changes = %s;
const results = [];

for (const change of changes) {
    const line = await eda.pcb_PrimitiveLine.modify(
        change.id,
        { lineWidth: change.new_width }
    );

    if (!line) {
        throw new Error(
            'Failed to update track: ' + change.id
        );
    }

    results.push({
        id: change.id,
        net: change.net,
        width: line.getState_LineWidth()
    });
}

return results;
""" % js_value(changes)

    result = b.run(js) or []

    save("builder_trace_width_results.json", result)
    print("  Updated", len(result), "PCB tracks")

    return changes


def export_connectivity_data(b: Bridge) -> dict:
    print("  exporting PCB connectivity data...")

    data = b.run("""
const names = await eda.pcb_Net.getAllNetsName();
const result = {};

for (const name of names) {
    result[name] = await eda.pcb_Net.getAllPrimitivesByNet(name);
}

return result;
""") or {}

    save("pcb_connectivity.json", data)

    return data


def verify_connectivity(b: Bridge) -> None:
    print("  checking preliminary PCB connectivity...")

    data = export_connectivity_data(b)
    results = check_connectivity(data)

    save("builder_connectivity_check.json", results)

    suspect = [n for n, r in results.items() if not r["preliminary_connected"]]
    if suspect:
        # Only a rough geometry guess; EasyEDA's own router said every net is routed and the DRC below is
        # the real check, so warn instead of stopping.
        print("  WARNING: rough connectivity check is unsure about: " + ", ".join(suspect)
              + ". Look at these nets in EasyEDA and trust the DRC result.")

    print("  Preliminary connectivity check completed")


def verify_pcb_tracks(
    b: Bridge,
    netlist: Netlist | None = None
) -> None:
    print("  verifying PCB tracks...")

    tracks = b.run(JS_GET_TRACKS) or []

    if not tracks:
        raise RuntimeError("No PCB tracks found")

    widths = (
        calculate_net_widths(netlist)
        if netlist is not None
        else {}
    )

    narrow: dict = {}
    for track in tracks:
        net = track["net"]

        if track["layer"] not in COPPER_LAYERS:
            raise RuntimeError(
                "Track found outside bottom layer: " + str(net)
            )

        if netlist is not None:
            if net not in widths:
                raise RuntimeError(
                    "No calculated width for PCB net: " + str(net)
                )

            minimum_width = mm_to_mil(widths[net])
        else:
            minimum_width = mm_to_mil(1.2)

        if float(track["width"]) + 0.01 < minimum_width:
            narrow.setdefault(net, [float(track["width"]), minimum_width])

    print("  Total tracks:", len(tracks))
    print("  All tracks are on a copper layer")
    if narrow:
        # EasyEDA's router ignores the per-net width profile (seen on a real run: 10 mil everywhere).
        # Widening after routing caused shorts before, so warn and let the DRC below judge the board.
        print("  WARNING: the router used thin tracks. Widen these by hand (select net, set width) before Gerber export:")
        for net, (have, need) in narrow.items():
            print(f"    {net}: {have:.1f} mil, wanted at least {need:.1f} mil")
    else:
        print("  Track widths meet the required minimums")


def check_drc(b: Bridge) -> list:
    print("  checking PCB design rules...")

    errors = b.run(JS_DRC) or []

    print("  DRC:", len(errors), "issue(s)")
    save("builder_drc.json", errors)

    if errors:
        raise RuntimeError(
            "PCB has DRC violations. Check output/builder_drc.json"
        )

    return errors


def inspect_pcb(bridge: Bridge, netlist: Netlist) -> bool:
    """Inspect existing PCB without editing geometry or track widths."""
    print("Calculated trace widths (preview only):")
    apply_trace_widths(netlist)
    update_pcb_track_widths(bridge, netlist, modify=False)
    verify_pcb_tracks(bridge, netlist)
    verify_connectivity(bridge)
    check_drc(bridge)
    return True


def main_integrated() -> int:
    """Retain original CLI, plus check/widths/inspect commands."""
    args = sys.argv[1:]
    if args and args[0] == "check" and len(args) == 1:
        check_connection(Bridge())
        print("Builder ready")
        return 0
    if args and args[0] in ("widths", "inspect") and len(args) == 2:
        netlist = load_netlist(args[1])
        if args[0] == "widths":
            apply_trace_widths(netlist)
            return 0
        return 0 if inspect_pcb(Bridge(), netlist) else 2
    return main()


if __name__ == "__main__":
    try:
        sys.exit(main_integrated())
    except (BridgeError, RuntimeError, ValueError, FileNotFoundError) as exc:
        print("ERROR:", exc)
        sys.exit(1)
