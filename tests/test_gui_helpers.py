import os

import pytest

tk = pytest.importorskip("tkinter")


def test_wizard_module_imports_and_declares_steps():
    from src.gui import wizard

    assert wizard.WizardApp is not None
    assert len(wizard.STEP_NAMES) == 7
    assert wizard.STEP_NAMES[0] == "Welcome"


def test_wizard_instantiates_and_shows_welcome():
    if not os.environ.get("DISPLAY"):
        pytest.skip("no display (run under xvfb-run)")
    from src.gui.wizard import WizardApp

    app = WizardApp()
    try:
        app.update_idletasks()
        assert app.step == 0
        assert set(app.frames) == set(range(7))
        assert len(app._password_entries()) == 2  # password + confirm fields tracked
    finally:
        app.destroy()
