from easyeda import builder


def test_tidy_layout_js_is_filled_in():
    js = builder.JS_TIDY_LAYOUT_TEMPLATE.replace("TERMINAL_ROTATION", str(builder.TERMINAL_ROTATION))
    assert "TERMINAL_ROTATION" not in js and "%(" not in js
    assert f"rotation = {builder.TERMINAL_ROTATION}" in js
