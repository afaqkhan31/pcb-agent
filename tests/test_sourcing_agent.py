"""Sourcing Agent. A fake 'Gemini' and a fake 'EasyEDA' are used: no API key, no EasyEDA."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agents import sourcing_agent as sa
from agents.sourcing_agent import (apply_result, build_prompt, check_candidate, extract_lcsc,
                                   find_needs, js_probe_pins, netlist_for_part, save_result,
                                   source_parts, value_notes)
from core.bom import make_bom, missing_lcsc
from easyeda.bridge import BridgeError

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ fakes
def fake_search(*answers):
    """Returns the queued answers in order; an Exception in the queue is raised."""
    queue, prompts = list(answers), []

    def search(contents, system):
        prompts.append(contents)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
    search.prompts = prompts
    return search


def eda(found=True, footprint="Axial P10.16mm", pins=None, name="Resistor 2.7kΩ 250mW", description=""):
    """What EasyEDA reports for one LCSC number."""
    return {"found": found, "name": name, "footprint": footprint, "description": description,
            "pins": pins if pins is not None else [{"number": "1", "name": "1"}, {"number": "2", "name": "2"}],
            "pin_error": None}


def fake_verify(**by_id):
    """{'C100001': eda(...)} -> verifier. Unknown ids come back as 'not found'."""
    calls = []

    def verify(ids):
        calls.append(list(ids))
        return {i: by_id.get(i, eda(found=False)) for i in ids}
    verify.calls = calls
    return verify


def part(lcsc, name="Resistor 2.7kΩ 250mW", footprint="Axial P10.16mm", description=""):
    """One real part as the EasyEDA library search reports it."""
    return {"lcsc": lcsc, "name": name, "footprint": footprint, "description": description}


def fake_retrieve(*parts):
    def retrieve(need):
        return list(parts)
    return retrieve


class FakeBridge:
    """Stands in for the EasyEDA bridge: returns one canned answer per run() call."""
    def __init__(self, *answers):
        self.answers, self.code = list(answers), []

    def run(self, js):
        self.code.append(js)
        item = self.answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def one_part_netlist(key="RES-0.25W", value="2.7k"):
    return netlist_for_part(key, value)


GOOD_ANSWER = "C100001 | UNI-ROYAL 2.7k axial | through-hole carbon film"


# ------------------------------------------------------------------ pure helpers
def test_find_needs_groups_identical_parts_and_skips_parts_with_a_number():
    n = one_part_netlist()
    twin = n.parts[0].model_copy(update={"ref": "R2"})
    done = n.parts[0].model_copy(update={"ref": "R3", "value": "1k", "lcsc": "C713997"})
    needs = find_needs(n.model_copy(update={"parts": n.parts + [twin, done]}))
    assert len(needs) == 1
    assert needs[0].refs == ["X1", "R2"] and needs[0].label == "RES-0.25W 2.7k"


def test_extract_lcsc_reads_numbers_in_order_without_duplicates():
    text = "C474881 | KF301 | ok\nC2460 | 1N5408 | ok\nsee C474881 again, refs C1 and C10 are not LCSC numbers"
    assert extract_lcsc(text) == ["C474881", "C2460"]
    assert extract_lcsc("NONE") == []


def test_prompt_names_the_part_and_its_pins():
    need = find_needs(one_part_netlist())[0]
    p = build_prompt(need)
    assert "2.7k" in p and "RES-0.25W" in p and "'1': '1'" in p


def test_value_notes_are_soft_warnings():
    assert value_notes("2.7k", "Resistor 2.7kΩ ±5%", "") == []
    assert value_notes("100uF 25V", "100µF 25V", "") == []
    assert "25V" in value_notes("100uF 25V", "100uF", "")[0]
    assert "no name" in value_notes("1k", None, None)[0]


def test_catalog_conflict_blocks_a_number_used_by_another_part():
    need = find_needs(one_part_netlist())[0]
    assert "NE555P" in sa.catalog_conflict(need, "C46749")          # a different catalog part
    assert "RES-0.25W 1k" in sa.catalog_conflict(need, "C713997")   # same family, other value
    assert sa.catalog_conflict(need, "C999999") is None


# ------------------------------------------------------------------ check_candidate
def test_good_candidate_has_no_problems():
    need = find_needs(one_part_netlist())[0]
    assert check_candidate(need, "C100001", eda()) == ([], [])


def test_not_in_easyeda_is_rejected():
    need = find_needs(one_part_netlist())[0]
    problems, _ = check_candidate(need, "C100001", eda(found=False))
    assert "not found in the EasyEDA library" in problems[0]
    assert check_candidate(need, "C100001", None)[0]


def test_smd_is_rejected():
    need = find_needs(one_part_netlist())[0]
    problems, _ = check_candidate(need, "C100001", eda(footprint="R0603"))
    assert "surface-mount" in problems[0]


def test_pin_name_mismatch_is_rejected():
    need = find_needs(netlist_for_part("L7805CV", "L7805CV"))[0]
    wrong = [{"number": "1", "name": "OUT"}, {"number": "2", "name": "GND"}, {"number": "3", "name": "IN"}]
    problems, _ = check_candidate(need, "C100001", eda(footprint="TO-220-3", pins=wrong))
    assert any("pin 1 is 'OUT' in EasyEDA but 'IN'" in p for p in problems)


def test_unreadable_pins_are_rejected_unless_the_check_is_off():
    need = find_needs(one_part_netlist())[0]
    info = eda()
    info["pins"], info["pin_error"] = None, "no schematic page open"
    assert "pin names could not be read" in check_candidate(need, "C100001", info)[0][0]
    problems, notes = check_candidate(need, "C100001", info, check_pins=False)
    assert problems == [] and "pin names were NOT checked" in notes


# ------------------------------------------------------------------ the agent loop
def test_first_valid_proposal_is_accepted():
    r = source_parts(one_part_netlist(), search=fake_search(GOOD_ANSWER),
                     verify=fake_verify(C100001=eda()))
    assert [(a.value, a.lcsc) for a in r.accepted] == [("2.7k", "C100001")]
    assert r.rejected == [] and r.unresolved == []
    assert any("ACCEPTED C100001" in line for line in r.log)


def test_rejected_proposals_are_logged_with_the_reason_and_the_next_one_is_used():
    answer = "C100001 | smd one\nC100002 | not real\nC100003 | good one"
    verify = fake_verify(C100001=eda(footprint="R0805"), C100003=eda())
    r = source_parts(one_part_netlist(), search=fake_search(answer), verify=verify)
    assert r.accepted[0].lcsc == "C100003"
    reasons = {x.lcsc: x.reason for x in r.rejected}
    assert "surface-mount" in reasons["C100001"] and "not found" in reasons["C100002"]
    assert any("REJECTED C100001" in line for line in r.log)       # the log carries the reason too


def test_nothing_passes_means_unresolved_not_a_guess():
    r = source_parts(one_part_netlist(), search=fake_search("C100001 | x"), verify=fake_verify())
    assert r.accepted == [] and r.unresolved == ["RES-0.25W 2.7k"]


def test_a_number_that_belongs_to_the_catalog_never_reaches_easyeda():
    verify = fake_verify()
    r = source_parts(one_part_netlist(), search=fake_search("C46749 | NE555P"), verify=verify)
    assert verify.calls == []                                       # rejected before asking EasyEDA
    assert "already the catalog number for NE555P" in r.rejected[0].reason
    assert r.unresolved


def test_same_number_is_not_given_to_two_different_parts():
    n = one_part_netlist("RES-0.25W", "2.7k")
    other = netlist_for_part("RES-0.25W", "5.1k").parts[0].model_copy(update={"ref": "X2"})
    n = n.model_copy(update={"parts": n.parts + [other]})
    r = source_parts(n, search=fake_search("C100001 | a", "C100001 | b"),
                     verify=fake_verify(C100001=eda()))
    assert [a.value for a in r.accepted] == ["2.7k"]
    assert "already chosen for RES-0.25W 2.7k" in r.rejected[0].reason
    assert r.unresolved == ["RES-0.25W 5.1k"]


def test_search_failure_is_logged_and_does_not_crash():
    r = source_parts(one_part_netlist(), search=fake_search(RuntimeError("429 RESOURCE_EXHAUSTED")),
                     verify=fake_verify())
    assert r.unresolved and "search failed" in r.log[0]


def test_gemini_answer_without_numbers_is_unresolved():
    r = source_parts(one_part_netlist(), search=fake_search("NONE"), verify=fake_verify())
    assert r.unresolved == ["RES-0.25W 2.7k"] and "no LCSC number was proposed" in r.log[0]


def test_at_most_max_candidates_are_looked_at():
    verify = fake_verify()
    answer = "\n".join(f"C10000{i}" for i in range(1, 7))
    source_parts(one_part_netlist(), search=fake_search(answer), verify=verify, max_candidates=2)
    assert verify.calls == [["C100001", "C100002"]]


def test_easyeda_unreachable_is_not_swallowed():
    def down(ids):
        raise BridgeError("Bridge server not found")
    with pytest.raises(BridgeError):
        source_parts(one_part_netlist(), search=fake_search(GOOD_ANSWER), verify=down)


def test_nothing_to_do_when_every_part_has_a_number():
    n = one_part_netlist()
    n = n.model_copy(update={"parts": [n.parts[0].model_copy(update={"lcsc": "C713997"})]})
    r = source_parts(n, search=fake_search(), verify=fake_verify())
    assert r.accepted == [] and "already has an LCSC number" in r.log[0]


# ------------------------------------------------------------------ results go into the netlist and BOM
def test_apply_result_fills_the_bom():
    n = one_part_netlist()
    assert missing_lcsc(make_bom(n))
    r = source_parts(n, search=fake_search(GOOD_ANSWER), verify=fake_verify(C100001=eda()))
    sourced = apply_result(n, r)
    assert sourced.parts[0].lcsc == "C100001" and n.parts[0].lcsc is None      # original untouched
    assert missing_lcsc(make_bom(sourced)) == []


def test_log_file_lists_accepted_and_rejected(tmp_path):
    r = source_parts(one_part_netlist(), search=fake_search("C100001\nC100002"),
                     verify=fake_verify(C100001=eda(footprint="R0603"), C100002=eda()))
    data = json.loads(save_result(r, tmp_path).read_text(encoding="utf-8"))
    assert data["accepted"][0]["lcsc"] == "C100002"
    assert data["rejected"][0]["lcsc"] == "C100001" and "surface-mount" in data["rejected"][0]["reason"]


# ------------------------------------------------------------------ EasyEDA JavaScript
def test_probe_js_uses_the_number_and_has_no_line_comments():
    js = js_probe_pins("C100001")
    assert "C100001" in js and "getAllPinsByPrimitiveId" in js and "//" not in js


def test_module_loads_without_an_api_key():
    """Importing the agent must not need GEMINI_API_KEY (agents.llm is only imported when it searches)."""
    env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    env["PYTHONPATH"] = str(ROOT)
    done = subprocess.run([sys.executable, "-c", "import agents.sourcing_agent"], cwd=ROOT, env=env,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# ------------------------------------------------------------------ pipeline --source (fully offline)
def _drop_resistor_numbers(monkeypatch):
    """Pretend the catalog has no per-value LCSC numbers, so the example's 120 ohm resistors have none."""
    real = sa.find_part

    def find_part(key):
        part = real(key)
        if part and key.upper() == "RES-0.25W":
            part = {k: v for k, v in part.items() if k != "lcsc_by_value"}
        return part
    monkeypatch.setattr("templates.board.find_part", find_part)


def _run_pipeline(monkeypatch, *flags):
    import pipeline
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(sys, "argv", ["pipeline", "--example", "led_panel", *flags])
    return pipeline.main()


def test_pipeline_source_fills_the_bom_and_writes_the_log(monkeypatch):
    _drop_resistor_numbers(monkeypatch)
    monkeypatch.setattr(sa, "bridge_retrieve", lambda **kw: fake_retrieve(part("C100001", name="Resistor 120Ω 250mW")))
    monkeypatch.setattr(sa, "_gemini_rank", fake_search("C100001 | UNI-ROYAL 120R | axial"))
    monkeypatch.setattr(sa, "bridge_verifier", lambda **kw: fake_verify(C100001=eda(name="Resistor 120Ω 250mW")))
    assert _run_pipeline(monkeypatch, "--source", "--no-pin-check") == 0

    out = ROOT / "output" / "led_panel"
    assert "C100001" in (out / "bom.csv").read_text(encoding="utf-8")
    assert json.loads((out / "sourcing_log.json").read_text(encoding="utf-8"))["accepted"][0]["lcsc"] == "C100001"
    assert "ACCEPTED C100001" in (out / "design_report.md").read_text(encoding="utf-8")
    log = json.loads((out / "agent_log.json").read_text(encoding="utf-8"))
    assert {s["stage"]: s["status"] for s in log["stages"]}["sourcing"] == "ok"


def test_pipeline_source_not_found_is_partial_and_the_bom_says_so(monkeypatch, capsys):
    _drop_resistor_numbers(monkeypatch)
    monkeypatch.setattr(sa, "bridge_retrieve", lambda **kw: fake_retrieve())
    monkeypatch.setattr(sa, "bridge_verifier", lambda **kw: fake_verify())
    assert _run_pipeline(monkeypatch, "--source", "--no-pin-check") == 0
    assert "still need an LCSC number" in capsys.readouterr().out
    log = json.loads((ROOT / "output" / "led_panel" / "agent_log.json").read_text(encoding="utf-8"))
    assert {s["stage"]: s["status"] for s in log["stages"]}["sourcing"] == "partial"


def test_pipeline_without_source_flag_never_calls_the_agent(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("Sourcing Agent must not run without --source")
    monkeypatch.setattr(sa, "source_parts", boom)
    assert _run_pipeline(monkeypatch) == 0


# ------------------------------------------------------------------ library search (no Google Search)
def test_search_queries_use_the_value_and_have_no_duplicates():
    need = find_needs(one_part_netlist("RES-0.25W", "2.7k"))[0]
    qs = sa.search_queries(need)
    assert qs and len(qs) == len(set(qs))
    assert qs[0] == "MFR0W4F2701A50"                     # exact MPN first: no SMD noise
    assert all("2.7k" in q for q in qs[1:])


def test_uniroyal_mpn_matches_the_catalog_series():
    # real numbers from the catalog report: 240 C58132, 1.8k C58672, 68k C58630, 2.7k C58615
    assert sa.uniroyal_mpn("240") == "MFR0W4F2400A50"
    assert sa.uniroyal_mpn("1.8k") == "MFR0W4F1801A50"
    assert sa.uniroyal_mpn("68k") == "MFR0W4F6802A50"
    assert sa.uniroyal_mpn("2.7k") == "MFR0W4F2701A50"
    assert sa.uniroyal_mpn("47") == "MFR0W4F47R0A50"
    assert sa.uniroyal_mpn("2.7") == "MFR0W4F2R70A50"
    assert sa.uniroyal_mpn("abc") is None and sa.uniroyal_mpn("0") is None


def test_only_quarter_watt_resistors_get_an_mpn_query():
    need = find_needs(one_part_netlist("RES-1W", "470"))[0]
    assert not any(q.startswith("MFR0W4F") for q in sa.search_queries(need))


def test_search_queries_start_with_the_mpn_for_a_catalog_ic():
    need = find_needs(one_part_netlist("LM317T", "LM317T"))[0]
    assert sa.search_queries(need)[0] == "LM317T"


def test_pseudo_numbers_are_recognised():
    assert sa.is_pseudo_number("C99012345") and sa.is_pseudo_number("C990123456")
    assert not sa.is_pseudo_number("C713997") and not sa.is_pseudo_number("C1523")


def test_js_library_search_uses_the_documented_search_call():
    js = sa.js_library_search('2.7k "axial"', 5)
    assert "eda.lib_Device.search(" in js and "supplierId" in js and "//" not in js
    assert '"2.7k \\"axial\\""' in js and ", 5, 1)" in js


def test_bridge_retrieve_filters_pseudo_smd_duplicates_and_bad_ids():
    items = [{"lcsc": "C100001", "name": "ok", "footprint": "Axial P10.16mm"},
             {"lcsc": "C99123456", "name": "community", "footprint": "Axial"},
             {"lcsc": "C100002", "name": "smd", "footprint": "R0603"},
             {"lcsc": "", "name": "no number"},
             {"lcsc": "ABC", "name": "junk"},
             {"lcsc": "C100001", "name": "dup", "footprint": "Axial"}]
    need = find_needs(one_part_netlist())[0]
    bridge = FakeBridge(items, [], [], [])
    got = sa.bridge_retrieve(bridge)(need)
    assert [g["lcsc"] for g in got] == ["C100001"]
    assert len(bridge.code) == len(sa.search_queries(need))


def test_bridge_retrieve_lets_bridge_errors_through():
    need = find_needs(one_part_netlist())[0]
    with pytest.raises(BridgeError):
        sa.bridge_retrieve(FakeBridge(BridgeError("no bridge")))(need)


def test_rank_drops_numbers_that_were_not_in_the_search_results():
    need = find_needs(one_part_netlist())[0]
    text = sa.rank_candidates(need, [part("C100001"), part("C100002")],
                              rank=lambda c, s: "C555555 | invented\nC100002 | real one")
    assert sa.extract_lcsc(text) == ["C100002"]


def test_rank_says_none_when_gemini_picks_nothing_real():
    need = find_needs(one_part_netlist())[0]
    assert sa.rank_candidates(need, [part("C100001")], rank=lambda c, s: "NONE") == "NONE"
    assert sa.rank_candidates(need, [part("C100001")], rank=lambda c, s: "C555555 | invented") == "NONE"


def test_rank_falls_back_to_the_first_results_when_gemini_fails():
    need = find_needs(one_part_netlist())[0]

    def boom(c, s):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    cands = [part(f"C10000{i}") for i in range(1, 6)]
    text = sa.rank_candidates(need, cands, rank=boom)
    assert sa.extract_lcsc(text) == ["C100001", "C100002", "C100003"] and "ranking unavailable" in text


def test_rank_prompt_lists_the_real_parts():
    need = find_needs(one_part_netlist())[0]
    prompt = sa.build_rank_prompt(need, [part("C100001", name="Res 2.7k")])
    assert "1. C100001 | Res 2.7k" in prompt


def test_default_path_searches_the_library_then_ranks_then_verifies():
    rank = fake_search("C100002 | UNI-ROYAL | axial")
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(part("C100001"), part("C100002")),
                     rank=rank, verify=fake_verify(C100002=eda()))
    assert [a.lcsc for a in r.accepted] == ["C100002"]
    assert "C100001" in rank.prompts[0] and "C100002" in rank.prompts[0]
    assert any("library search returned 2" in line for line in r.log)


def test_default_path_without_candidates_is_unresolved_and_gemini_is_not_asked():
    rank = fake_search()
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(), rank=rank, verify=fake_verify())
    assert r.unresolved == ["RES-0.25W 2.7k"] and rank.prompts == []


def test_default_path_works_when_gemini_is_over_quota():
    def boom(c, s):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(part("C100001")), rank=boom,
                     verify=fake_verify(C100001=eda()))
    assert [a.lcsc for a in r.accepted] == ["C100001"]


def test_default_path_bridge_error_is_not_swallowed():
    def retrieve(need):
        raise BridgeError("bridge not found")
    with pytest.raises(BridgeError):
        source_parts(one_part_netlist(), retrieve=retrieve, rank=fake_search(), verify=fake_verify())


def test_verification_still_rejects_a_bad_search_result():
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(part("C100001")),
                     rank=fake_search("C100001 | x"), verify=fake_verify(C100001=eda(found=False)))
    assert r.accepted == [] and "not found in the EasyEDA library" in r.rejected[0].reason


def test_no_google_search_tool_is_used_anywhere():
    text = (ROOT / "agents" / "sourcing_agent.py").read_text(encoding="utf-8")
    assert "GoogleSearch" not in text and "google_search" not in text


# ------------------------------------------------------------------ the live failure (SCRUM-26 test by Shammas)
def _need(value="2.7k"):
    return find_needs(one_part_netlist("RES-0.25W", value))[0]


def test_tantalum_case_footprints_are_surface_mount():
    assert sa.looks_surface_mount("CASE-B_3528") and sa.looks_surface_mount("CASE-A_3216")
    assert not sa.looks_surface_mount("Axial P10.16mm") and not sa.looks_surface_mount("RES-TH_BD2.4-P10.30")


def test_part_with_no_name_or_description_is_rejected_not_accepted():
    problems, _ = check_candidate(_need(), "C16133", eda(name=None, footprint="Axial P10.16mm"))
    assert any("identity cannot be verified" in p for p in problems)


def test_case_b_3528_part_is_rejected_as_surface_mount():
    problems, _ = check_candidate(_need(), "C16133", eda(name=None, footprint="CASE-B_3528"))
    assert any("surface-mount" in p for p in problems)


def test_a_capacitor_is_not_accepted_as_a_resistor():
    info = eda(name="Tantalum capacitor 2.7uF 16V", footprint="Axial P10.16mm")
    problems, _ = check_candidate(_need(), "C16133", info)
    assert any("not say this is a resistor" in p for p in problems)


def test_wrong_value_is_rejected_for_a_resistor():
    for name in ("Resistor 12.7kΩ 250mW", "Resistor 27kΩ 250mW", "Resistor 2.7MΩ 250mW"):
        problems, _ = check_candidate(_need(), "C1", eda(name=name))
        assert any("does not show the value" in p for p in problems), name


def test_wrong_power_is_rejected_for_a_resistor():
    for name in ("Resistor 2.7kΩ 1W", "Resistor 2.7kΩ 125mW", "Resistor 2.7kΩ 2.5W"):
        problems, _ = check_candidate(_need(), "C1", eda(name=name))
        assert any("power rating" in p for p in problems), name


def test_right_value_and_power_written_in_other_ways_are_accepted():
    for text in ("250mW Axial 2.7kΩ ±5% Through Hole Resistors", "Carbon film resistor 2k7 1/4W",
                 "Resistor 2.7 kOhm 0.25W", "2.7KΩ 1/4W ±5% resistor"):
        problems, _ = check_candidate(_need(), "C1", eda(name=text))
        assert problems == [], text


def test_search_text_fills_the_gap_when_the_direct_lookup_has_no_name():
    cands = [part("C100001", name="Resistor 2.7kΩ 250mW")]
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(*cands), rank=fake_search("C100001 | x"),
                     verify=fake_verify(C100001=eda(name=None, description=None)))
    assert [a.lcsc for a in r.accepted] == ["C100001"] and r.accepted[0].name == "Resistor 2.7kΩ 250mW"


def test_search_results_that_are_not_the_right_resistor_never_reach_gemini():
    junk = [part("C16133", name="Tantalum capacitor 2.7uF", footprint=None),
            part("C11264", name=None, footprint="Axial P10.16mm"),
            part("C11271", name="Resistor 10kΩ 250mW")]
    rank = fake_search()
    verify = fake_verify()
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(*junk), rank=rank, verify=verify)
    assert r.unresolved == ["RES-0.25W 2.7k"] and rank.prompts == [] and verify.calls == []
    assert any("0 look like the right part" in line for line in r.log)


def test_fallback_only_ever_uses_candidates_that_passed_the_filter():
    def boom(c, s):
        raise RuntimeError("429")
    cands = [part("C16133", name="Tantalum capacitor 2.7uF"), part("C100001"), part("C100002")]
    verify = fake_verify(C100001=eda(), C100002=eda())
    r = source_parts(one_part_netlist(), retrieve=fake_retrieve(*cands), rank=boom, verify=verify)
    assert verify.calls == [["C100001", "C100002"]] and [a.lcsc for a in r.accepted] == ["C100001"]


def test_js_inspect_asks_for_search_and_direct_lookup_without_comments():
    js = sa.js_inspect("2.7k resistor")
    assert "lib_Device.search(" in js and "getByLcscIds" in js and "//" not in js
