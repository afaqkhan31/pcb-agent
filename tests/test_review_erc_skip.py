from agents.review_agent import BuilderRunner
from easyeda.bridge import BridgeError


class B:
    def run(self, js):
        if "sch_Drc" in js:
            raise BridgeError("Error: SCH_DrcUtil: doctype(3) not support check sch drc")
        return []


def test_erc_skipped_when_pcb_tab_is_open():
    assert BuilderRunner(None, bridge=B()).check() == ([], [])
