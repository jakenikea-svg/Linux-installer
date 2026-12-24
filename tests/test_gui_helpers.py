import pytest

tk = pytest.importorskip("tkinter")


def test_wizard_module_imports_and_declares_steps():
    from src.gui import wizard

    assert wizard.WizardApp is not None
    assert len(wizard.STEP_NAMES) == 7
    assert wizard.STEP_NAMES[0] == "Welcome"
