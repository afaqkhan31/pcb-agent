"""BOM, report and the pipeline CLI. No API key needed."""
import json
import subprocess
import sys

import pytest

from templates import build_design
from core.bom import make_bom, missing_lcsc, write_bom_csv
from tests.test_templates import DUAL, spec


def test_bom_groups_and_flags(tmp_path):
    design = build_design(spec(18), DUAL)
    bom = make_bom(design.netlist)
    assert sum(l.qty for l in bom.lines) == len(design.netlist.parts)
    caps100 = next(l for l in bom.lines if l.mpn == "CAP-ELEC-100UF-25V")
    assert caps100.qty == 3 and caps100.lcsc == "C44601"
    assert all(l.lcsc is None for l in missing_lcsc(bom))
    write_bom_csv(bom, tmp_path / "bom.csv")
    assert (tmp_path / "bom.csv").read_text().startswith("Refs,Qty,Value")


@pytest.mark.parametrize("name", ["dual_rail", "led_panel", "flasher", "ac_9v"])
def test_pipeline_examples_run_offline(name):
    res = subprocess.run([sys.executable, "-m", "pipeline", "--example", name],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stdout + res.stderr
    netlist = json.loads(open(f"output/{name}/netlist.json").read())
    assert netlist["parts"]


def test_verify_stops_the_run_when_a_part_number_is_wrong(monkeypatch, tmp_path, capsys):
    """--verify: a number EasyEDA does not know stops the run before the BOM, with a clear message."""
    import pipeline
    from pathlib import Path
    monkeypatch.setattr("agents.bom_verifier.bridge_verifier",
                        lambda check_pins=False: (lambda ids: {i: {"found": False} for i in ids}))
    monkeypatch.setattr("sys.argv", ["pipeline", "--example", "dual_rail", "--verify"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, "EXAMPLES", Path(__file__).resolve().parents[1] / "examples")
    assert pipeline.main() == 1
    assert "Stopping" in capsys.readouterr().out


def test_review_stage_saves_review_json_and_reports_clean(monkeypatch, tmp_path):
    import pipeline
    from agents import review_agent as ra
    monkeypatch.setattr(ra, "BuilderRunner", lambda netlist: object())
    monkeypatch.setattr(ra, "review_board", lambda runner: ra.ReviewReport(clean=True))
    log = pipeline.AgentLog("x", "x")
    assert pipeline._review_stage(log, object(), tmp_path) is True
    assert (tmp_path / "review.json").exists()
    assert log.stages[-1]["status"] == "ok"


def test_review_stage_fails_when_the_board_is_not_clean(monkeypatch, tmp_path):
    import pipeline
    from agents import review_agent as ra
    monkeypatch.setattr(ra, "BuilderRunner", lambda netlist: object())
    monkeypatch.setattr(ra, "review_board", lambda runner: ra.ReviewReport(clean=False, log=["Stopped after 3 rounds."]))
    log = pipeline.AgentLog("x", "x")
    assert pipeline._review_stage(log, object(), tmp_path) is False
    assert log.stages[-1]["status"] == "failed"


def test_summary_lists_every_stage_and_the_result():
    import pipeline
    log = pipeline.AgentLog("x", "x")
    with log.stage("design") as st:
        st["detail"] = "example"
    try:
        with log.stage("verify_bom"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    log.exit_code = 1
    text = log.summary()
    assert "OK" in text and "FAIL" in text and "design" in text and "verify_bom" in text and "STOPPED" in text


def test_all_turns_on_every_step(monkeypatch, tmp_path, capsys):
    import pipeline
    from pathlib import Path
    seen = {}
    def fake_dispatch(args, log):
        seen.update(vars(args))
        return 0
    monkeypatch.setattr(pipeline, "_dispatch", fake_dispatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["pipeline", "--example", "dual_rail", "--all"])
    assert pipeline.main() == 0
    assert all(seen[k] for k in ("source", "verify", "easyeda", "yes", "review"))
    assert "Run summary" in capsys.readouterr().out
