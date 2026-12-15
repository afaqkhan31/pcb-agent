from easyeda import builder
from easyeda.bridge import BridgeError


def test_widen_plan_only_thin_tracks():
    tracks = [{"id": "a", "net": "5V", "width": 10.0}, {"id": "b", "net": "5V", "width": 80.0},
              {"id": "c", "net": "X", "width": 10.0}]
    todo, undo = builder.widen_plan(tracks, {"5V": 1.2})
    assert [t["id"] for t in todo] == ["a"] and todo[0]["width"] == 47.24
    assert undo == [{"id": "a", "width": 10.0}]


class B:
    def __init__(self, drc_after):
        self.drc = [[], drc_after]
        self.calls = []

    def run(self, js):
        if "drc.check" in js.lower() or "Drc.check" in js:
            return self.drc.pop(0) if self.drc else []
        if "getAll()" in js and "getState_LineWidth" in js:
            return [{"id": "a", "net": "5V", "width": 10.0, "layer": 2}]
        self.calls.append(js)
        return 1


class NL:
    pass


def test_widen_reverts_on_new_drc_errors(monkeypatch, capsys):
    monkeypatch.setattr(builder, "calculate_net_widths", lambda n: {"5V": 1.2})
    b = B(["bad"])
    builder.widen_tracks(b, NL())
    assert len(b.calls) == 2  # widen, then undo
    assert "put back" in capsys.readouterr().out


def test_widen_keeps_when_drc_ok(monkeypatch, capsys):
    monkeypatch.setattr(builder, "calculate_net_widths", lambda n: {"5V": 1.2})
    b = B([])
    builder.widen_tracks(b, NL())
    assert len(b.calls) == 1


def test_pour_failure_is_only_a_warning(capsys):
    class Bad:
        def run(self, js):
            raise BridgeError("no api")
    builder.add_gnd_pour(Bad(), {"x1": 0, "y1": 0, "x2": 10, "y2": 10})
    assert "WARNING" in capsys.readouterr().out
