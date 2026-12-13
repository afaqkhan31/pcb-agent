import pytest
from easyeda import builder


class FakeBridge:
    def __init__(self, fails):
        self.fails = fails
        self.calls = 0

    def run(self, js):
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError("Missing net rules: GND")
        return "ok"


def _patch(monkeypatch):
    monkeypatch.setattr(builder, "js_apply_net_rules", lambda n: "js")


def test_retries_then_succeeds(monkeypatch):
    _patch(monkeypatch)
    b = FakeBridge(2)
    assert builder.apply_net_rules_retry(b, None, sleep=lambda s: None) == "ok"
    assert b.calls == 3


def test_gives_up(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(RuntimeError):
        builder.apply_net_rules_retry(FakeBridge(9), None, sleep=lambda s: None)


def test_other_errors_not_retried(monkeypatch):
    _patch(monkeypatch)
    class B:
        calls = 0
        def run(self, js):
            B.calls += 1
            raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        builder.apply_net_rules_retry(B(), None, sleep=lambda s: None)
    assert B.calls == 1
