"""Review Agent loop. A fake 'Gemini' and a fake EasyEDA are used, so no API key and no bridge."""
from agents.review_agent import (ALLOWED_ACTIONS, MAX_ROUNDS, IssueReview, ReviewAction, ReviewPlan,
                                 collect_issues, review_board, review_issues)

ERC_WARN = {"type": "warning", "rule": "Net label not used", "net": "N1"}
DRC_CONN = {"type": "error", "rule": "Connection Error", "net": "VIN"}
DRC_CLEAR = {"rule": "Clearance", "net": "GND"}                 # no 'type' field at all


def plan(*items):
    return ReviewPlan(reviews=[IssueReview(issue_id=i, explanation=e, action=a) for i, e, a in items])


class FakeGemini:
    """Returns queued plans in order and records every prompt it was sent."""
    def __init__(self, *plans):
        self.plans, self.prompts = list(plans), []

    def __call__(self, contents, system):
        self.prompts.append(contents)
        item = self.plans.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeBoard:
    """check() returns the next queued (erc, drc); apply() records what was run."""
    def __init__(self, *states, apply_ok=True):
        self.states, self.applied, self.apply_ok = list(states), [], apply_ok

    def check(self):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def apply(self, action):
        self.applied.append(action)
        return self.apply_ok


# ------------------------------------------------------------------ issues
def test_issues_are_numbered_and_tolerate_missing_fields():
    issues = collect_issues([ERC_WARN], [DRC_CONN, DRC_CLEAR])
    assert [i.id for i in issues] == [1, 2, 3]
    assert [i.blocking for i in issues] == [False, True, True]      # ERC warning is not blocking
    assert issues[2].rule == "Clearance" and issues[2].net == "GND"


def test_erc_error_types_block_but_warnings_do_not():
    issues = collect_issues([{"type": "fatalError", "rule": "x"}, {"type": "error", "rule": "y"},
                             {"type": "warning", "rule": "z"}], [])
    assert [i.blocking for i in issues] == [True, True, False]


# ------------------------------------------------------------- review_issues
def test_explanations_come_back_in_issue_order():
    issues = collect_issues([], [DRC_CONN, DRC_CLEAR])
    fake = FakeGemini(plan((2, "Two tracks are too close.", ReviewAction.reroute_pcb),
                           (1, "A wire is not connected.", ReviewAction.reroute_pcb)))
    out = review_issues(issues, fake)
    assert [f.explanation for f in out] == ["A wire is not connected.", "Two tracks are too close."]


def test_missing_review_falls_back_to_a_human():
    issues = collect_issues([], [DRC_CONN, DRC_CLEAR])
    out = review_issues(issues, FakeGemini(plan((1, "Not connected.", ReviewAction.reroute_pcb))))
    assert out[1].action == ReviewAction.needs_human
    assert "Clearance" in out[1].explanation                      # raw EasyEDA text is still shown


def test_gemini_failure_never_guesses_a_fix():
    log = []
    out = review_issues(collect_issues([], [DRC_CONN]), FakeGemini(RuntimeError("429 RESOURCE_EXHAUSTED")), log=log)
    assert out[0].action == ReviewAction.needs_human and "Connection Error" in out[0].explanation
    assert "Gemini call failed" in log[0]


def test_warning_never_changes_the_board():
    out = review_issues(collect_issues([ERC_WARN], []),
                        FakeGemini(plan((1, "Harmless.", ReviewAction.reroute_pcb))))
    assert out[0].action == ReviewAction.needs_human


def test_every_action_is_on_the_allowed_list():
    assert set(ALLOWED_ACTIONS) == set(ReviewAction)


# --------------------------------------------------------------- review_board
def test_clean_board_needs_no_gemini_and_no_fix():
    board, fake = FakeBoard(([], [])), FakeGemini()
    r = review_board(board, fake)
    assert r.clean and board.applied == [] and fake.prompts == []


def test_warnings_only_counts_as_clean():
    r = review_board(FakeBoard(([ERC_WARN], [])), FakeGemini(plan((1, "Harmless.", ReviewAction.needs_human))))
    assert r.clean and len(r.remaining) == 1


def test_fix_runs_then_board_is_clean():
    board = FakeBoard(([], [DRC_CONN]), ([], []))                    # round 1 has a problem, then clean
    fake = FakeGemini(plan((1, "A wire is not connected.", ReviewAction.reroute_pcb)))
    r = review_board(board, fake)
    assert r.clean and board.applied == [ReviewAction.reroute_pcb]
    assert r.rounds[0].applied == ["reroute_pcb"]


def test_stops_after_three_rounds_and_reports_what_is_left():
    board = FakeBoard(([], [DRC_CONN]))                              # never gets fixed
    fake = FakeGemini(plan((1, "A wire is not connected.", ReviewAction.reroute_pcb)))
    r = review_board(board, fake)
    assert not r.clean and len(r.rounds) == MAX_ROUNDS
    assert board.applied == [ReviewAction.reroute_pcb] * MAX_ROUNDS
    assert r.remaining and "Stopped after 3 rounds" in r.log[-1]
    assert len(fake.prompts) == 1                                    # same issue again: no second Gemini call


def test_stops_early_when_nothing_on_the_list_can_fix_it():
    board = FakeBoard(([], [DRC_CONN]))
    r = review_board(board, FakeGemini(plan((1, "Needs a new wire in the design.", ReviewAction.needs_human))))
    assert not r.clean and board.applied == [] and len(r.rounds) == 1
    assert "Nothing on the allowed list" in r.log[-1]


def test_failed_fix_is_reported():
    board = FakeBoard(([], [DRC_CONN]), apply_ok=False)
    r = review_board(board, FakeGemini(plan((1, "Not connected.", ReviewAction.reroute_pcb))), max_rounds=1)
    assert r.rounds[0].applied == ["reroute_pcb (failed)"]


def test_report_text_lists_what_is_left():
    board = FakeBoard(([], [DRC_CONN]))
    r = review_board(board, FakeGemini(plan((1, "Needs a design change.", ReviewAction.needs_human))))
    text = r.text()
    assert "NOT CLEAN" in text and "Needs a design change." in text


# ------------------------------------------------------------ BuilderRunner
class FakeBridge:
    def __init__(self):
        self.calls = []

    def run(self, js):
        self.calls.append(js)
        return [{"type": "error", "rule": "Connection Error", "net": "VIN"}] if "sch_Drc" not in js else []


def test_builder_runner_checks_erc_then_drc():
    from agents.review_agent import BuilderRunner
    bridge = FakeBridge()
    erc, drc = BuilderRunner(netlist=None, bridge=bridge).check()
    assert erc == [] and drc[0]["net"] == "VIN" and len(bridge.calls) == 2


def test_builder_runner_reroute_survives_drc_failure_but_not_a_lost_bridge(monkeypatch):
    import easyeda.builder as builder
    from agents.review_agent import BuilderRunner
    from easyeda.bridge import BridgeError
    runner = BuilderRunner(netlist=None, bridge=FakeBridge())

    monkeypatch.setattr(builder, "run_stages", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("PCB has DRC violations")))
    assert runner.apply(ReviewAction.reroute_pcb) is True            # routing ran, DRC still unhappy

    monkeypatch.setattr(builder, "run_stages", lambda *a, **k: (_ for _ in ()).throw(BridgeError("not connected")))
    try:
        runner.apply(ReviewAction.reroute_pcb)
        raise AssertionError("BridgeError must not be swallowed")
    except BridgeError:
        pass

    assert runner.apply(ReviewAction.needs_human) is False
    assert runner.apply(ReviewAction.recheck) is True