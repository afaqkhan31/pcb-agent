"""Review Agent: read ERC/DRC results, explain every issue, apply only allowed fixes.

The agent loop (one round = check, explain, fix):
  1. Run ERC and DRC and collect the issues.
  2. Gemini explains each issue in plain English and picks ONE action per issue,
     only from ALLOWED_ACTIONS below. The LLM never invents commands, values or coordinates.
  3. Deterministic code checks the choice. Anything not on the list becomes 'needs_human'.
     The allowed fixes are run, then the checks run again.
It stops after MAX_ROUNDS rounds, or earlier if the board is clean or nothing can be fixed
automatically, and reports what is left.

If Gemini is unavailable, every issue is still reported with the raw EasyEDA text and marked
'needs_human'. Fixes are never guessed.

Run on a saved netlist (EasyEDA must be open with the bridge running):
    python -m agents.review_agent output/<board>/netlist.json
Owner: Afaq.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol

from pydantic import BaseModel, Field

MAX_ROUNDS = 3
RAW_LIMIT = 300                      # characters of raw EasyEDA text sent to Gemini per issue
BLOCKING_ERC_TYPES = ("fatalError", "error")   # same rule as easyeda.builder.stage_erc


# ------------------------------------------------------------- allowed actions
class ReviewAction(str, Enum):
    recheck = "recheck"                    # run ERC and DRC again, change nothing
    reroute_pcb = "reroute_pcb"            # import changes, apply trace rules, auto layout, auto route
    needs_human = "needs_human"            # explain it, do not touch the board


# What the code may run for each action. Add a new action here AND in the enum, nowhere else.
ALLOWED_ACTIONS: dict[ReviewAction, str] = {
    ReviewAction.recheck: "Run ERC and DRC again. Use for a message that looks temporary.",
    ReviewAction.reroute_pcb: ("Redo PCB layout and bottom-layer routing from the current netlist. "
                               "Use for unrouted or too-close tracks and connection errors."),
    ReviewAction.needs_human: ("Change nothing. Use when the fix needs a design change, a wiring "
                               "decision or a new part, or when you are not sure."),
}
AUTO_FIXES = (ReviewAction.reroute_pcb,)      # actions that change the board


# ---------------------------------------------------------------- LLM contract
class IssueReview(BaseModel):
    issue_id: int = Field(description="The id of the issue, exactly as given")
    explanation: str = Field(description="One or two plain-English sentences for a hobbyist: "
                                         "what is wrong and why it matters")
    action: ReviewAction = Field(description="One allowed action for this issue")


class ReviewPlan(BaseModel):
    reviews: list[IssueReview] = Field(description="One entry per issue")


SYSTEM_PROMPT = f"""You review electrical (ERC) and design-rule (DRC) results for a simple
single-layer through-hole PCB that a hobbyist will etch at home.

For EVERY issue, give:
- a short plain-English explanation (one or two sentences, no jargon without a few words of
  meaning), and
- exactly one action from this list. You may not invent any other action.

{chr(10).join(f"- {a.value}: {d}" for a, d in ALLOWED_ACTIONS.items())}

Rules:
- Use the issue ids exactly as given. Cover every issue once.
- Never give coordinates, component values, part numbers or commands.
- If you are not sure a fix is safe, choose needs_human.
- A warning is not an error. Say so, and choose needs_human or recheck.
"""

AskFn = Callable[[str, str], ReviewPlan]


def _gemini_ask(contents: str, system: str) -> ReviewPlan:
    from agents.structured import ask_structured
    return ask_structured(contents, system, ReviewPlan, temperature=0.1)


# ---------------------------------------------------------------------- issues
@dataclass(frozen=True)
class Issue:
    id: int
    source: str                  # 'ERC' or 'DRC'
    kind: str                    # EasyEDA 'type', e.g. 'fatalError', 'error', 'warning'
    rule: str
    net: str
    raw: str                     # trimmed JSON of the EasyEDA entry
    blocking: bool

    @property
    def signature(self) -> str:
        """Same problem in a later round gets the same signature, so we do not ask Gemini twice."""
        return f"{self.source}|{self.kind}|{self.rule}|{self.net}"


def collect_issues(erc: list[dict], drc: list[dict]) -> list[Issue]:
    """Turn raw EasyEDA ERC/DRC entries into numbered issues. Tolerates missing fields."""
    issues: list[Issue] = []
    for source, entries in (("ERC", erc or []), ("DRC", drc or [])):
        for entry in entries:
            entry = entry if isinstance(entry, dict) else {"message": str(entry)}
            kind = str(entry.get("type") or entry.get("severity") or "error")
            rule = str(entry.get("rule") or entry.get("message") or entry.get("name") or "unknown")
            net = str(entry.get("net") or "")
            blocking = kind in BLOCKING_ERC_TYPES if source == "ERC" else True
            raw = json.dumps(entry, default=str)[:RAW_LIMIT]
            issues.append(Issue(len(issues) + 1, source, kind, rule, net, raw, blocking))
    return issues


@dataclass
class Finding:
    issue: Issue
    explanation: str
    action: ReviewAction


def _fallback(issue: Issue, why: str) -> Finding:
    text = f"EasyEDA reported {issue.source} {issue.kind}: {issue.rule}"
    if issue.net:
        text += f" on net {issue.net}"
    return Finding(issue, f"{text}. ({why})", ReviewAction.needs_human)


def _prompt(issues: list[Issue]) -> str:
    lines = [f'{i.id}. [{i.source} {i.kind}] rule="{i.rule}" net="{i.net}" raw={i.raw}' for i in issues]
    return "Issues:\n" + "\n".join(lines) + "\n\nReturn the ReviewPlan."


def review_issues(issues: list[Issue], ask: AskFn | None = None,
                  cache: dict[str, Finding] | None = None, log: list[str] | None = None) -> list[Finding]:
    """Explain each issue and choose an allowed action. The code, not the LLM, has the last word."""
    log = log if log is not None else []
    cache = cache if cache is not None else {}
    findings: dict[int, Finding] = {}

    todo = []
    for issue in issues:
        hit = cache.get(issue.signature)
        if hit:
            findings[issue.id] = Finding(issue, hit.explanation, hit.action)
        else:
            todo.append(issue)

    if todo:
        ask = ask or _gemini_ask
        try:
            plan = ask(_prompt(todo), SYSTEM_PROMPT)
        except Exception as e:                      # API down, no key, bad JSON...
            log.append(f"Gemini call failed ({type(e).__name__}: {e}); issues left for a human")
            plan = ReviewPlan(reviews=[])
        by_id = {r.issue_id: r for r in plan.reviews}
        for issue in todo:
            r = by_id.get(issue.id)
            if r is None:
                findings[issue.id] = _fallback(issue, "no explanation available")
                continue
            action = r.action if r.action in ALLOWED_ACTIONS else ReviewAction.needs_human
            if not issue.blocking and action in AUTO_FIXES:
                action = ReviewAction.needs_human      # never change the board for a warning
            findings[issue.id] = Finding(issue, r.explanation.strip() or "No explanation given.", action)
            cache[issue.signature] = findings[issue.id]

    return [findings[i.id] for i in issues]


# ---------------------------------------------------------------------- runner
class Runner(Protocol):
    def check(self) -> tuple[list[dict], list[dict]]: ...
    def apply(self, action: ReviewAction) -> bool: ...


@dataclass
class Round:
    number: int
    findings: list[Finding]
    applied: list[str]


@dataclass
class ReviewReport:
    clean: bool
    rounds: list[Round] = field(default_factory=list)
    remaining: list[Finding] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    def text(self) -> str:
        out = [f"Review result: {'CLEAN' if self.clean else 'NOT CLEAN'} after {len(self.rounds)} round(s)"]
        for r in self.rounds:
            out.append(f"Round {r.number}: {len(r.findings)} issue(s), applied: {', '.join(r.applied) or 'nothing'}")
        if self.remaining:
            out.append("Left to fix:")
            for f in self.remaining:
                out.append(f" - [{f.issue.source} {f.issue.kind}] {f.explanation} (action: {f.action.value})")
        out += [f"Note: {line}" for line in self.log]
        return "\n".join(out)


def review_board(runner: Runner, ask: AskFn | None = None, max_rounds: int = MAX_ROUNDS) -> ReviewReport:
    """Check, explain, fix. At most max_rounds fix rounds, then one last check to report what is left."""
    report = ReviewReport(clean=False)
    cache: dict[str, Finding] = {}

    for number in range(1, max_rounds + 1):
        issues = collect_issues(*runner.check())
        if not any(i.blocking for i in issues):
            report.clean = True
            report.remaining = review_issues(issues, ask, cache, report.log) if issues else []
            return report

        findings = review_issues(issues, ask, cache, report.log)
        actions = []
        for f in findings:
            if f.issue.blocking and f.action in AUTO_FIXES and f.action not in actions:
                actions.append(f.action)

        applied = []
        for action in actions:
            ok = runner.apply(action)
            applied.append(action.value if ok else f"{action.value} (failed)")
        report.rounds.append(Round(number, findings, applied))

        if not actions:
            report.remaining = [f for f in findings]
            report.log.append("Nothing on the allowed list can fix the remaining issues. Stopping.")
            return report

    issues = collect_issues(*runner.check())           # final check after the last fix
    report.clean = not any(i.blocking for i in issues)
    report.remaining = review_issues(issues, ask, cache, report.log) if issues else []
    if not report.clean:
        report.log.append(f"Stopped after {max_rounds} rounds.")
    return report


# ------------------------------------------------------ real EasyEDA connection
class BuilderRunner:
    """Connects the agent to the EasyEDA bridge using the existing builder code."""

    def __init__(self, netlist, bridge=None):
        from easyeda.bridge import Bridge
        self.netlist = netlist
        self.bridge = bridge or Bridge()

    def check(self) -> tuple[list[dict], list[dict]]:
        from easyeda.spike import JS_DRC, JS_ERC
        from easyeda.bridge import BridgeError
        try:
            erc = self.bridge.run(JS_ERC) or []
        except BridgeError as e:
            # Seen on a real run: with the PCB tab open the schematic ERC cannot run.
            # The ERC already passed at the schematic stage, so skip it here.
            if "not support check sch drc" not in str(e):
                raise
            erc = []
        return erc, (self.bridge.run(JS_DRC) or [])

    def apply(self, action: ReviewAction) -> bool:
        if action not in AUTO_FIXES:
            return action == ReviewAction.recheck
        from easyeda.bridge import BridgeError
        from easyeda.builder import run_stages
        try:
            return bool(run_stages(self.netlist, ["pcb"], self.bridge))
        except BridgeError:                            # EasyEDA is gone: stop, do not loop
            raise
        except RuntimeError as e:                      # stage_pcb raises when DRC still fails
            print(f"  (reroute finished with DRC problems: {e})")
            return True


def report_to_dict(report: ReviewReport) -> dict:
    return {
        "clean": report.clean,
        "rounds": [{"number": r.number, "applied": r.applied,
                    "issues": [{"id": f.issue.id, "source": f.issue.source, "rule": f.issue.rule,
                                "net": f.issue.net, "explanation": f.explanation, "action": f.action.value}
                               for f in r.findings]} for r in report.rounds],
        "remaining": [{"rule": f.issue.rule, "net": f.issue.net, "explanation": f.explanation}
                      for f in report.remaining],
        "log": report.log}


def save_report(report: ReviewReport, folder: Path) -> Path:
    """Write review.json next to the netlist (used by the CLI and by the pipeline)."""
    out = Path(folder) / "review.json"
    out.write_text(json.dumps(report_to_dict(report), indent=2), encoding="utf-8")
    return out


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python -m agents.review_agent path/to/netlist.json")
        return 1
    from easyeda import builder
    from easyeda.bridge import BridgeError
    from easyeda.builder import load_netlist
    builder.CURRENT_NETLIST_PATH = sys.argv[1]
    netlist = load_netlist(sys.argv[1])
    try:
        report = review_board(BuilderRunner(netlist))
    except BridgeError as e:
        print(f"  ERROR: {e}")
        return 3
    print(report.text())
    print("  saved", save_report(report, Path(sys.argv[1]).parent))
    return 0 if report.clean else 2


if __name__ == "__main__":
    sys.exit(main())