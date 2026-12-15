"""Tests the Python side of the bridge with a fake bridge server.
No EasyEDA, no Node.js, no API key needed."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from easyeda.bridge import Bridge, BridgeError
from easyeda.spike import NETS, PARTS, js_schematic, looks_smd


class FakeBridge(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"service": "easyeda-bridge", "edaConnected": True})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "boom" in body["code"]:
            self._send(500, {"success": False, "error": "EasyEDA said no"})
        else:
            self._send(200, {"success": True, "result": {"echo": body["code"]}})

    def _send(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):        # keep test output quiet
        pass


@pytest.fixture
def bridge():
    server = HTTPServer(("127.0.0.1", 0), FakeBridge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Bridge(f"http://127.0.0.1:{server.server_port}")
    server.shutdown()


def test_health(bridge):
    assert bridge.health()["service"] == "easyeda-bridge"


def test_run_returns_result(bridge):
    assert bridge.run("return 1;") == {"echo": "return 1;"}


def test_error_becomes_bridge_error(bridge):
    with pytest.raises(BridgeError, match="EasyEDA said no"):
        bridge.run("boom")


def test_smd_guard():
    assert looks_smd("C0805")
    assert looks_smd("SOT-23-3_L2.9-W1.3-P1.90-LS2.4-BR")
    assert not looks_smd("TO-220-3_L10.0-W4.5-P2.54-L")


def test_every_net_pin_belongs_to_a_part():
    refs = {p["ref"] for p in PARTS}
    assert set(NETS) == refs


def test_schematic_js_contains_all_parts():
    js = js_schematic(PARTS, NETS)
    for p in PARTS:
        assert p["lcsc"] in js
    assert "//" not in js                 # no JS comments (EasyEDA may run it as one line)


def test_save_board_result(tmp_path):
    from easyeda.builder import save_board_result

    netlist_path = tmp_path / "dual_rail" / "netlist.json"
    errors = [{"type": "error", "rule": "Unconnected net"}]

    save_board_result(str(netlist_path), "erc.json", errors)

    result_path = tmp_path / "dual_rail" / "erc.json"

    assert result_path.exists()
    assert json.loads(result_path.read_text(encoding="utf-8")) == errors


def test_save_drc_result(tmp_path):
    from easyeda.builder import save_board_result

    netlist_path = tmp_path / "dual_rail" / "netlist.json"
    errors = [
        {"type": "error", "rule": "Clearance"},
        {"type": "error", "rule": "Unconnected"}
    ]

    save_board_result(str(netlist_path), "drc.json", errors)

    result_path = tmp_path / "dual_rail" / "drc.json"

    assert result_path.exists()
    assert json.loads(result_path.read_text(encoding="utf-8")) == errors

def test_incomplete_routing_rejected():
    from easyeda.builder import routing_complete

    assert routing_complete({
        "successNetsCount": 3,
        "totalNetsCount": 5,
        "failedNets": []
    }) is False

def test_successful_routing_accepted():
    from easyeda.builder import routing_complete

    assert routing_complete({
        "successNetsCount": 5,
        "totalNetsCount": 5,
        "failedNets": []
    }) is True

def test_failed_nets_rejected():
    from easyeda.builder import routing_complete

    assert routing_complete({
        "successNetsCount": 4,
        "totalNetsCount": 5,
        "failedNets": ["GND"]
    }) is False

def test_missing_routing_counts_rejected():
    from easyeda.builder import routing_complete

    assert routing_complete({
        "failedNets": []
    }) is False

def test_failed_routing_nets_extracted():
    from easyeda.builder import failed_routing_nets

    result = {
        "failedNets": ["GND", "VIN", "5V"]
    }

    assert failed_routing_nets(result) == ["GND", "VIN", "5V"]


def test_failed_routing_nets_empty():
    from easyeda.builder import failed_routing_nets

    assert failed_routing_nets({"failedNets": []}) == []


def test_manual_jumper_plan_connects_disconnected_pads():
    from easyeda.connectivity import plan_manual_jumpers

    nets = {
        "GND": [
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 0, "y": 0},
                "num": "1",
                "parentId": "A",
                "globalIndex": "pad1"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 10, "y": 0},
                "num": "2",
                "parentId": "B",
                "globalIndex": "pad2"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 20, "y": 0},
                "num": "3",
                "parentId": "C",
                "globalIndex": "pad3"
            }
        ]
    }

    result = plan_manual_jumpers(nets, ["GND"])

    assert result["required_jumpers"] == 2
    assert result["planned_jumpers"] == 2
    assert len(result["jumpers"]) == 2
    assert result["unresolved_nets"] == []


def test_manual_jumper_plan_respects_limit():
    from easyeda.connectivity import plan_manual_jumpers

    nets = {
        "GND": [
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 0, "y": 0},
                "num": "1",
                "parentId": "A"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 10, "y": 0},
                "num": "2",
                "parentId": "B"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 20, "y": 0},
                "num": "3",
                "parentId": "C"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 30, "y": 0},
                "num": "4",
                "parentId": "D"
            },
            {
                "pcbItemPrimitiveType": "Pad",
                "center": {"x": 40, "y": 0},
                "num": "5",
                "parentId": "E"
            }
        ]
    }

    result = plan_manual_jumpers(nets, ["GND"], max_jumpers=3)

    assert result["required_jumpers"] == 4
    assert result["planned_jumpers"] == 3
    assert len(result["jumpers"]) == 3
    assert result["unresolved_nets"] == ["GND"]


def test_manual_jumper_plan_reports_missing_net():
    from easyeda.connectivity import plan_manual_jumpers

    result = plan_manual_jumpers({}, ["UNKNOWN"])

    assert result["planned_jumpers"] == 0
    assert result["unresolved_nets"] == ["UNKNOWN"]


def test_run_stages_sets_the_save_folder_for_erc_and_drc(tmp_path, monkeypatch):
    """The pipeline used to crash at the ERC stage: CURRENT_NETLIST_PATH was never defined."""
    from easyeda import builder
    seen = {}
    monkeypatch.setitem(builder.STAGES, "erc", lambda b, n: seen.setdefault("path", builder.CURRENT_NETLIST_PATH) or True)
    assert builder.run_stages(object(), ["erc"], bridge=object(), netlist_path=tmp_path / "netlist.json")
    assert seen["path"] == str(tmp_path / "netlist.json")


def test_save_folder_has_a_default():
    from easyeda import builder
    assert builder.CURRENT_NETLIST_PATH


class _CountBridge:
    """Fake bridge: answers the component-count call from a list (an Exception = no PCB tab)."""
    def __init__(self, answers):
        self.answers = list(answers)

    def run(self, code, timeout=35):
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def test_wait_for_empty_pcb_needs_two_empty_answers_in_a_row():
    from easyeda import builder
    b = _CountBridge([BridgeError("no pcb"), 4, 0, 0])
    said = []
    assert builder.wait_for_empty_pcb(b, timeout=30, poll=1, sleep=lambda s: None, say=said.append)
    assert any("already has 4" in m for m in said)


def test_wait_for_empty_pcb_gives_up_after_the_timeout():
    from easyeda import builder
    assert not builder.wait_for_empty_pcb(_CountBridge([7]), timeout=5, poll=1, sleep=lambda s: None, say=lambda m: None)


def test_pcb_component_count_is_none_without_a_pcb_tab():
    from easyeda import builder
    assert builder.pcb_component_count(_CountBridge([BridgeError("x")])) is None


def test_diode_cathode_k_in_our_catalog_matches_c_in_easyeda():
    """Found on a real EasyEDA run: the 1N4007 symbol names pin 1 'C', our catalog 'K' (both = cathode)."""
    from easyeda.builder import _same_pin, compare_pins
    from core.schemas import Part
    d = Part(ref="D1", value="1N4007-TP", description="d", catalog_key="1N4007-TP", lcsc="C78736", package=None,
             pins={"1": "K", "2": "A"}, pinout_verified=True)
    errors, _ = compare_pins(d, [{"number": 1, "name": "C"}, {"number": 2, "name": "A"}])
    assert errors == []
    assert _same_pin("K", "C")
    assert not _same_pin("C", "K")          # a catalog collector is never taken for a cathode
    assert not _same_pin("A", "C")


class _NetBridge:
    """Fake bridge: each call to getNetRules returns the next answer (list of net names, or an Exception)."""
    def __init__(self, answers):
        self.answers = list(answers)

    def run(self, code, timeout=35):
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def test_wait_for_import_waits_until_every_net_is_on_the_pcb():
    from easyeda import builder
    said = []
    b = _NetBridge([[], ["GND"], ["GND", "5V", "VIN"]])
    assert builder.wait_for_import(b, ["GND", "5V", "VIN"], timeout=30, poll=1, sleep=lambda s: None, say=said.append)
    assert any("CLICK IT" in m for m in said) and said[-1] == "  Changes applied."


def test_wait_for_import_is_silent_when_the_nets_are_already_there():
    from easyeda import builder
    said = []
    assert builder.wait_for_import(_NetBridge([["GND"]]), ["GND"], sleep=lambda s: None, say=said.append)
    assert said == []


def test_wait_for_import_gives_up_after_the_timeout():
    from easyeda import builder
    assert not builder.wait_for_import(_NetBridge([[]]), ["GND"], timeout=5, poll=1, sleep=lambda s: None, say=lambda m: None)


def test_wait_for_import_survives_bridge_hiccups():
    from easyeda import builder
    b = _NetBridge([BridgeError("busy"), ["GND"]])
    assert builder.wait_for_import(b, ["GND"], timeout=10, poll=1, sleep=lambda s: None, say=lambda m: None)
