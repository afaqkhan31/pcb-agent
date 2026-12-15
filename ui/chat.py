"""Logic behind the Streamlit interface (story 19). No Streamlit import here, so it can be tested.

The Spec Agent's interview() asks its questions with input(), which a web page cannot do. This
module runs the same loop one message at a time:

    chat = ChatSession()
    chat.start("5V 1A supply from 12V DC, 5x5 cm")   # -> messages to show (maybe a question)
    chat.answer("12 V DC wall adapter")              # -> next question, or "ready"

until chat.state is "ready" (the Spec is complete) or "blocked" (it cannot be designed yet).
Then build_design() runs the same pipeline.run() as the command line and returns what the page shows.
Owner: Hamna.
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from core.schemas import DesignPlan, Spec
from core.spec_checks import add_missing_warnings

MAX_ROUNDS = 3                                   # same limit as agents.spec_agent.interview()
ParseFn = Callable[[str], Spec]                  # conversation text -> Spec (one Gemini call)

INTRO = ("Describe the board you need in plain English, for example: "
         "a 5 V 1 A power supply from 12 V DC, 5 x 5 cm.")


def _gemini_parse(conversation: str) -> Spec:
    from agents.spec_agent import parse_spec       # lazy: needs GEMINI_API_KEY only when used
    return parse_spec(conversation)


# ------------------------------------------------------------------ the conversation
@dataclass
class ChatSession:
    """State of one design conversation. state: new, asking, ready or blocked."""
    parse: ParseFn | None = None
    state: str = "new"
    request: str = ""
    conversation: str = ""
    spec: Spec | None = None
    rounds: int = 0
    pending: list[str] = field(default_factory=list)
    asked: str | None = None

    def _parse(self) -> Spec:
        return (self.parse or _gemini_parse)(self.conversation)

    def start(self, request: str) -> list[str]:
        """First message from the user. Returns the assistant messages to show."""
        request = (request or "").strip()
        if not request:
            return [INTRO]
        self.__init__(parse=self.parse)             # forget any earlier design
        self.request = request
        self.conversation = "User request: " + request
        return self._review(self._parse())

    def answer(self, text: str) -> list[str]:
        """The user's answer to the question that was just asked."""
        if self.state != "asking":
            return self.start(text)
        self.conversation += f"\nQ: {self.asked}\nA: {(text or '').strip()}"
        if self.pending:
            self.asked = self.pending.pop(0)
            return [self.asked]
        return self._review(self._parse())

    def _review(self, spec: Spec) -> list[str]:
        self.spec = spec
        if spec.clarifying_questions and self.rounds < MAX_ROUNDS:
            self.rounds += 1
            self.pending = list(spec.clarifying_questions)
            self.asked = self.pending.pop(0)
            self.state = "asking"
            return ["I need a bit more information before I can design this board.", self.asked]

        self.spec = spec = add_missing_warnings(spec)
        if spec.missing_fields:
            self.state = "blocked"
            lines = ["I can't design this yet. Still missing: " + ", ".join(spec.missing_fields) + "."]
            lines += [f"Warning: {w}" for w in spec.warnings]
            lines.append("Start a new design and include these details in your first message.")
            return lines

        self.state = "ready"
        return [f"Got it: {spec.summary}"] + [f"Warning: {w}" for w in spec.warnings]


# ------------------------------------------------------------------ building the design
@dataclass
class DesignResult:
    ok: bool
    name: str = ""
    folder: Path | None = None
    report: str = ""                             # design_report.md text
    bom_csv: str = ""                            # bom.csv text
    error: str = ""                              # one clear sentence when ok is False
    log: str = ""                                # what the pipeline printed


def friendly_error(e: Exception) -> str:
    """One clear sentence for the page (no traceback)."""
    from easyeda.bridge import BridgeError
    from templates import DesignError
    if isinstance(e, DesignError):
        return f"This board cannot be designed: {e}"
    if isinstance(e, BridgeError):
        return f"EasyEDA is not reachable: {e}. Open EasyEDA Pro, start the bridge and try again."
    if "GEMINI_API_KEY" in str(e):
        return "The Gemini key is missing: add GEMINI_API_KEY to your .env file and restart the page."
    import pipeline
    return pipeline._explain_error(e)


def _execute(name: str, call: Callable[[], int]) -> DesignResult:
    folder = Path("output") / name
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = call()
    except Exception as e:                       # shown as a clear message, never a traceback
        return DesignResult(False, name, folder, error=friendly_error(e), log=buf.getvalue())

    def read(file: str) -> str:
        path = folder / file
        return path.read_text(encoding="utf-8") if path.exists() else ""

    report, bom = read("design_report.md"), read("bom.csv")
    if code != 0 or not report:
        return DesignResult(False, name, folder, report, bom,
                            "The design did not finish. See the technical log.", buf.getvalue())
    return DesignResult(True, name, folder, report, bom, "", buf.getvalue())


def build_design(spec: Spec, conversation: str, use_llm: bool = True,
                 source_lcsc: bool = False) -> DesignResult:
    """Spec -> circuit -> BOM and report, the same as `python -m pipeline`. EasyEDA is not touched."""
    import pipeline
    name = pipeline._slug(spec.summary)
    log = pipeline.AgentLog(conversation, name)
    return _execute(name, lambda: pipeline.run(name, conversation, spec, None, use_llm, False, log,
                                               source_lcsc, False))


def example_names() -> dict[str, str]:
    """Offline examples: name -> the request they were made from."""
    import pipeline
    return {f.stem: json.loads(f.read_text(encoding="utf-8"))["request"]
            for f in sorted(pipeline.EXAMPLES.glob("*.json"))}


def build_example(example: str) -> DesignResult:
    """An offline example from examples/ (no API key, no EasyEDA)."""
    import pipeline
    data = json.loads((pipeline.EXAMPLES / f"{example}.json").read_text(encoding="utf-8"))
    spec, plan = Spec.model_validate(data["spec"]), DesignPlan.model_validate(data["plan"])
    log = pipeline.AgentLog(data["request"], example)
    return _execute(example, lambda: pipeline.run(example, data["request"], spec, plan, False, False, log))


def bom_rows(bom_csv: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(bom_csv))) if bom_csv.strip() else []


def board_command(name: str, verify: bool = True, review: bool = True) -> list[str]:
    """The command that builds a finished design in EasyEDA: the same one-command pipeline as the terminal.
    No LCSC sourcing here: the BOM from the design page already has its part numbers."""
    import sys
    cmd = [sys.executable, "-u", "-m", "pipeline", "--folder", str(Path("output") / name),
           "--easyeda", "--yes"]
    if verify:
        cmd.append("--verify")
    if review:
        cmd.append("--review")
    return cmd


BOARD_HINTS = (
    ("EMPTY PCB", "In EasyEDA, open a new empty PCB tab and keep it in front."),
    ("Apply Modifications", "In EasyEDA click the Apply Modifications button, then wait."),
)


def board_hint(line: str) -> str:
    """A plain instruction for the person when the pipeline output needs a click in EasyEDA."""
    for key, text in BOARD_HINTS:
        if key.lower() in line.lower():
            return text
    return ""
