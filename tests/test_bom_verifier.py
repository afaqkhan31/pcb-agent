import json
from pathlib import Path

from agents import bom_verifier as bv
from core.schemas import Netlist, Part


def _part(ref, key, value, lcsc, pins=None):
    return Part(ref=ref, value=value, description=key, catalog_key=key, lcsc=lcsc, package=None,
                pins=pins or {"1": "1", "2": "2"}, pinout_verified=True)


def _netlist(*parts):
    return Netlist(blocks=[], parts=list(parts), nets=[])


def _info(name, desc, fp, found=True):
    return {"found": found, "name": name, "description": desc, "footprint": fp, "pins": None, "pin_error": None}


RES_OK = _info("MFR0W4F2701A50", "2.7kΩ ±1% 250mW Metal Film Resistor", "RES-TH_BD2.2-L6.5-P10.30-D0.5")


def test_a_correct_resistor_is_ok():
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C58615")), lambda ids: {"C58615": RES_OK})
    assert rep.ok and rep.lines[0].status == "OK"


def test_a_smd_resistor_with_the_right_value_is_rejected():
    smd = _info("0805W8F2701T5E", "Thick Film Resistor 2.7kΩ ±1% 125mW", "R0805")
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C17530")), lambda ids: {"C17530": smd})
    assert not rep.ok and "surface-mount" in rep.lines[0].problems[0]


def test_a_resistor_with_the_wrong_value_is_rejected():
    wrong = _info("MFR0W4F2400A50", "240Ω ±1% 250mW Metal Film Resistor", "RES-TH_BD2.2")
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C58132")), lambda ids: {"C58132": wrong})
    assert not rep.ok and any("2.7k" in p for p in rep.lines[0].problems)


def test_a_number_missing_from_easyeda_fails():
    rep = bv.verify_netlist(_netlist(_part("U1", "LM317T", "LM317T", "C361026")), lambda ids: {"C361026": _info(None, None, None, False)})
    assert not rep.ok and "not found" in rep.lines[0].problems[0]


def test_a_part_without_a_number_fails():
    rep = bv.verify_netlist(_netlist(_part("R9", "RES-0.25W", "33k", None)), lambda ids: {})
    assert not rep.ok and "no LCSC number" in rep.lines[0].problems[0]


def test_an_ic_with_no_description_is_a_warning_not_a_failure():
    rep = bv.verify_netlist(_netlist(_part("U1", "L7805CV", "L7805CV", "C111887")),
                            lambda ids: {"C111887": _info("L7805CV", None, "TO-220-3_L10.0-W4.5-P2.54")})
    assert rep.ok and rep.lines[0].status == "OK"


def test_an_ic_whose_text_does_not_mention_the_mpn_is_a_warning():
    rep = bv.verify_netlist(_netlist(_part("U1", "LM317T", "LM317T", "C361026")),
                            lambda ids: {"C361026": _info("LM7805", "5V regulator", "TO-220-3")})
    assert rep.ok and rep.lines[0].status == "WARN" and "LM317T" in rep.lines[0].notes[0]


def test_same_number_on_several_refs_is_checked_once():
    calls = []
    def fake(ids):
        calls.append(ids)
        return {"C58615": RES_OK}
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C58615"),
                                     _part("R2", "RES-0.25W", "2.7k", "C58615")), fake)
    assert calls == [["C58615"]] and len(rep.lines) == 1 and rep.lines[0].refs == ["R1", "R2"]


def test_report_text_and_dict():
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C58615")), lambda ids: {"C58615": RES_OK})
    assert "1 part number(s): 1 ok" in rep.text()
    assert json.loads(json.dumps(rep.to_dict()))["lines"][0]["status"] == "OK"


def test_js_parts_falls_back_to_the_other_property_text():
    """getByLcscIds has no name/description: the facts live in otherProperty (this made every resistor fail)."""
    from easyeda.spike import js_parts
    js = js_parts(["C58132"])
    assert "otherProperty" in js and "Manufacturer Part" in js and "propText" in js


def test_format_probe_shows_found_and_missing_parts():
    rows = [{"lcsc": "C1", "found": False},
            {"lcsc": "C2", "found": True, "name": "3296W-1-502", "footprint": "POT-TH_3296W", "description": "Value: 5kΩ"},
            {"lcsc": "C3", "found": True, "name": "X", "footprint": "R0603", "description": None}]
    text = bv.format_probe(rows)
    assert "NOT IN EASYEDA  C1" in text and "FOUND  C2" in text and "5kΩ" in text and "looks SMD" in text


def test_probe_asks_the_bridge_for_upper_case_numbers():
    class B:
        def run(self, code, timeout=35):
            self.code = code
            return [{"lcsc": "C118907", "found": True}]
    b = B()
    assert bv.probe(["c118907"], b)[0]["found"] and "C118907" in b.code


def test_resistor_identity_is_read_from_other_property_text():
    """Text as built from EasyEDA's otherProperty (no name, no description in the record)."""
    text = ("LCSC Part Name: 金属膜电阻 2.7kΩ ±1%; Manufacturer Part: MFR0W4F2701A50; "
            "Type: Metal Film Resistor; Value: 2.7kΩ; Power(Watts): 250mW; Tolerance: ±1%")
    info = _info("MFR0W4F2701A50", text, "RES-TH_BD2.2-L6.5-P10.30-D0.5")
    rep = bv.verify_netlist(_netlist(_part("R1", "RES-0.25W", "2.7k", "C58615")), lambda ids: {"C58615": info})
    assert rep.ok and rep.lines[0].status == "OK"
