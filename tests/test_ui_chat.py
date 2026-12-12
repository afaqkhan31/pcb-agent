"""Tests for the Streamlit interface logic (ui/chat.py) and a smoke test of the page (ui/app.py).

No Gemini and no EasyEDA: the Spec Agent call is replaced by a fake.
"""
import json
from pathlib import Path

import pytest

import pipeline
from core.schemas import Spec
from templates import DesignError
from ui import chat as ui

ROOT = Path(__file__).resolve().parent.parent


def spec(questions=(), missing=(), warnings=()):
    data = json.loads((ROOT / "examples" / "dual_rail.json").read_text(encoding="utf-8"))["spec"]
    data.update(clarifying_questions=list(questions), missing_fields=list(missing), warnings=list(warnings))
    return Spec.model_validate(data)


def fake_parse(*specs):
    """Returns the given Specs one by one and remembers what it was asked."""
    answers, seen = list(specs), []

    def parse(conversation):
        seen.append(conversation)
        return answers.pop(0)
    parse.seen = seen
    return parse


# ------------------------------------------------------------------ the conversation
def test_complete_request_is_ready_without_questions():
    chat = ui.ChatSession(parse=fake_parse(spec()))
    msgs = chat.start("12 V to 5 V supply")
    assert chat.state == "ready" and msgs[0].startswith("Got it")


def test_empty_request_shows_the_intro_and_does_not_call_gemini():
    parse = fake_parse()
    chat = ui.ChatSession(parse=parse)
    assert chat.start("   ") == [ui.INTRO] and parse.seen == [] and chat.state == "new"


def test_questions_are_asked_one_at_a_time_then_the_spec_is_parsed_again():
    parse = fake_parse(spec(questions=["Input voltage?", "Board size?"], missing=["input", "board"]), spec())
    chat = ui.ChatSession(parse=parse)
    assert chat.start("a supply")[-1] == "Input voltage?" and chat.state == "asking"
    assert chat.answer("12 V DC") == ["Board size?"] and len(parse.seen) == 1
    assert chat.answer("5 x 5 cm")[0].startswith("Got it") and chat.state == "ready"
    assert "Q: Input voltage?\nA: 12 V DC" in parse.seen[-1] and "Q: Board size?\nA: 5 x 5 cm" in parse.seen[-1]


def test_gives_up_after_three_rounds_and_says_what_is_missing():
    asking = spec(questions=["Board size?"], missing=["board size"])
    chat = ui.ChatSession(parse=fake_parse(asking, asking, asking, asking))
    chat.start("a supply")
    for _ in range(ui.MAX_ROUNDS - 1):
        chat.answer("dunno")
    msgs = chat.answer("dunno")
    assert chat.state == "blocked" and "board size" in msgs[0] and "can't design" in msgs[0]


def test_warnings_are_shown_to_the_user():
    chat = ui.ChatSession(parse=fake_parse(spec(warnings=["LM317 cannot go below 1.25 V"])))
    assert any("1.25 V" in m for m in chat.start("0.5 V supply"))


def test_a_new_request_forgets_the_old_design():
    chat = ui.ChatSession(parse=fake_parse(spec(), spec()))
    chat.start("first")
    chat.start("second")
    assert chat.request == "second" and chat.conversation == "User request: second"


def test_an_answer_with_no_question_pending_starts_a_new_request():
    chat = ui.ChatSession(parse=fake_parse(spec(), spec()))
    chat.start("first")
    assert chat.state == "ready"
    chat.answer("another board")
    assert chat.request == "another board"


# ------------------------------------------------------------------ building the design
@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """Outputs go to a temporary folder; the examples are read from the project."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, "EXAMPLES", ROOT / "examples")
    return tmp_path


def test_example_names_lists_the_offline_examples(workdir):
    names = ui.example_names()
    assert "dual_rail" in names and names["dual_rail"]


def test_offline_example_gives_report_and_bom(workdir):
    r = ui.build_example("dual_rail")
    assert r.ok and r.error == "" and r.report.startswith("# Design report")
    rows = ui.bom_rows(r.bom_csv)
    assert rows and "Value" in rows[0] and (workdir / "output" / "dual_rail" / "bom.csv").exists()
    assert "Saved to" in r.log                      # what the pipeline printed is kept for the log box


def test_design_from_a_spec_with_the_rule_based_designer(workdir):
    r = ui.build_design(spec(), "User request: 12 V to 5 V and 1-12 V supply", use_llm=False)
    assert r.ok and "## Bill of materials" in r.report


def test_impossible_design_is_a_clear_message_not_a_traceback(workdir, monkeypatch):
    def boom(*a, **k):
        raise DesignError("0.5 V is below the 1.25 V minimum of the LM317")
    monkeypatch.setattr(pipeline, "run", boom)
    r = ui.build_design(spec(), "x", use_llm=False)
    assert not r.ok and r.error == "This board cannot be designed: 0.5 V is below the 1.25 V minimum of the LM317"


def test_a_pipeline_that_reports_failure_is_not_shown_as_success(workdir, monkeypatch):
    monkeypatch.setattr(pipeline, "run", lambda *a, **k: 1)
    r = ui.build_design(spec(), "x", use_llm=False)
    assert not r.ok and "did not finish" in r.error


def test_error_messages():
    from easyeda.bridge import BridgeError

    class Busy(Exception):
        code = 429
    assert "Open EasyEDA Pro" in ui.friendly_error(BridgeError("no bridge"))
    assert "GEMINI_API_KEY" in ui.friendly_error(RuntimeError("GEMINI_API_KEY missing"))
    assert ui.friendly_error(Busy()) == "Gemini is busy: wait a minute and retry."
    assert "Unexpected error (ValueError)" in ui.friendly_error(ValueError("x"))


def test_bom_rows_of_nothing_is_an_empty_list():
    assert ui.bom_rows("") == []


def test_chat_module_needs_no_api_key_or_streamlit():
    import subprocess
    import sys
    code = "import sys; import ui.chat; assert 'streamlit' not in sys.modules; assert 'agents.llm' not in sys.modules"
    env = {k: v for k, v in __import__("os").environ.items() if k != "GEMINI_API_KEY"}
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ the page itself
def test_page_runs_an_offline_example_and_offers_the_bom_download(workdir):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / "ui" / "app.py"), default_timeout=60)
    at.run()
    assert not at.exception
    run_button = next(b for b in at.sidebar.button if b.label == "Run example")
    run_button.click().run()
    assert not at.exception
    assert any(m.value == "Design report" for m in at.subheader)
    assert any("Design report" in m.value for m in at.markdown)
