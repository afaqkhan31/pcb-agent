from ui.chat import board_command, board_hint


def test_board_command_is_the_one_command_pipeline():
    cmd = board_command("dual_rail")
    assert cmd[cmd.index("--folder") + 1].replace("\\", "/") == "output/dual_rail"
    assert "--easyeda" in cmd
    assert "--verify" in cmd and "--review" in cmd and "--yes" in cmd


def test_options_can_be_switched_off():
    cmd = board_command("x", verify=False, review=False)
    assert "--verify" not in cmd and "--review" not in cmd


def test_hints_for_the_two_manual_clicks():
    assert "empty" in board_hint("Waiting for an EMPTY PCB tab in EasyEDA").lower()
    assert "Apply Modifications" in board_hint("EasyEDA is showing an 'Apply Modifications' window")
    assert board_hint("routed 6/6") == ""
