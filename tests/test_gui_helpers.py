import os
import sys

import pytest

tk = pytest.importorskip("tkinter")


def test_wizard_module_imports_and_declares_steps():
    from src.gui import wizard

    assert wizard.WizardApp is not None
    assert len(wizard.STEP_NAMES) == 7
    assert wizard.STEP_NAMES[0] == "Welcome"


def test_wizard_instantiates_and_shows_welcome():
    if sys.platform != "win32" and not os.environ.get("DISPLAY"):
        pytest.skip("no display (run under xvfb-run)")
    from src.gui.wizard import WizardApp

    app = WizardApp()
    try:
        app.update_idletasks()
        assert app.step == 0
        assert set(app.frames) == set(range(7))
        assert len(app._password_entries()) == 2  # password + confirm fields tracked

        # Per-field errors are actually shown (not swallowed).
        app.hostname_var.set("-bad")
        assert app._validate_settings_fields() is False
        assert app._field_errors["Hostname:"].cget("text") != ""
        app.hostname_var.set("goodbox")
        app.username_var.set("alice")
        app.password_var.set("password123")
        app.password2_var.set("password123")
        app.tz_var.set("UTC")
        assert app._validate_settings_fields() is True
        assert app._field_errors["Hostname:"].cget("text") == ""

        # A handler exception must not kill queue polling.
        app._ui_queue.put(("iso_result", ("malformed-payload",)))
        app._poll_queue()
        app._ui_queue.put(("iso_result", (True, "ok", None, 999999, "/stale/path.iso")))
        app._poll_queue()
        assert app.iso_info is None  # stale-generation result ignored
    finally:
        app.destroy()
