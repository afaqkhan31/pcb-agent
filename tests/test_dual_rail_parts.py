"""Regression lock for the dual-rail board (5 V fixed + adjustable): every BOM line has the
LCSC number that was checked against its LCSC listing on 12 Dec 2026 (see docs/dual_rail_parts_check.md).
If someone changes a number in data/components.json, this fails and the change must be re-verified."""
import json
from pathlib import Path

from core.bom import make_bom, missing_lcsc
from core.schemas import DesignPlan, Spec
from templates import build_design

EXPECTED = {                      # (catalog key, value) -> LCSC
    ("CAP-ELEC-100UF-25V", "100uF 25V"): "C44601",
    ("CAP-CER-100NF-50V", "100nF"): "C254085",
    ("1N4007-TP", "1N4007-TP"): "C78736",
    ("KF301-5.0-2P", "Screw terminal 2P"): "C474881",
    ("RES-0.25W", "240 0.25W"): "C58132",
    ("RES-0.25W", "1.8k 0.25W"): "C58672",
    ("POT-5K-RV09", "5k"): "C42414342",
    ("L7805CV", "L7805CV"): "C111887",
    ("LM317T", "LM317T"): "C361026",
}


def _bom():
    data = json.loads((Path(__file__).resolve().parents[1] / "examples" / "dual_rail.json").read_text(encoding="utf-8"))
    design = build_design(Spec.model_validate(data["spec"]), DesignPlan.model_validate(data["plan"]))
    return make_bom(design.netlist)


def test_every_dual_rail_part_has_an_lcsc_number():
    assert missing_lcsc(_bom()) == []


def test_dual_rail_numbers_are_the_verified_ones():
    got = {(l.mpn, l.value): l.lcsc for l in _bom().lines}
    assert got == EXPECTED


def test_dual_rail_has_nine_lines_and_eighteen_parts():
    bom = _bom()
    assert len(bom.lines) == 9 and sum(l.qty for l in bom.lines) == 18
