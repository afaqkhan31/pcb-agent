from easyeda import builder
from easyeda.bridge import BridgeError


class Seq:
    def __init__(self, vals):
        self.vals = list(vals)

    def run(self, js):
        v = self.vals.pop(0) if len(self.vals) > 1 else self.vals[0]
        if isinstance(v, Exception):
            raise v
        return v


def test_timeout_detected():
    assert builder.is_timeout(BridgeError("Request x timed out after 30000ms"))
    assert not builder.is_timeout(BridgeError("boom"))


def test_waits_until_stable():
    b = Seq([1, 2, 3, 3, 3, 3])
    assert builder.wait_until_stable(b, "js", sleep=lambda s: None)


def test_busy_errors_do_not_count_as_stable():
    b = Seq([BridgeError("busy"), BridgeError("busy"), 5, 5, 5, 5])
    assert builder.wait_until_stable(b, "js", sleep=lambda s: None)


def test_gives_up_when_always_changing():
    class Inc:
        n = 0
        def run(self, js):
            Inc.n += 1
            return Inc.n
    assert not builder.wait_until_stable(Inc(), "js", timeout=20, sleep=lambda s: None, say=lambda m: None)
