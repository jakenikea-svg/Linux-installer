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


def test_wizard_rejects_locked_windows_disk_even_if_tree_selection_is_forced(monkeypatch):
    from types import SimpleNamespace

    from src.core.disk_manager import DiskDevice
    from src.gui import wizard as wizard_module
    from src.gui.wizard import WizardApp

    monkeypatch.setattr(wizard_module.sys, "platform", "win32")
    disk = DiskDevice(
        index=1,
        device_id=r"\\.\PhysicalDrive1",
        drive_letter="E:",
        label="",
        size_bytes=32 * 1024**3,
        model="USB disk",
        vendor="",
        media_type="USB Flash",
        bus_type="USB",
        filesystem="",
        partition_style="GPT",
        is_removable=True,
        system_detection_unknown=True,
    )
    removed = []
    labels = []
    fake_app = SimpleNamespace(
        disk_tree=SimpleNamespace(selection=lambda: ("0",), selection_remove=removed.append),
        disks=[disk],
        selected_disk=disk,
        disk_label=SimpleNamespace(configure=lambda **kwargs: labels.append(kwargs)),
    )

    WizardApp._on_disk_select(fake_app)

    assert fake_app.selected_disk is None
    assert removed == ["0"]
    assert labels and "temporarily disabled" in labels[0]["text"].lower()


def test_windows_gui_explains_stopgap_when_every_disk_is_locked(monkeypatch):
    from types import SimpleNamespace

    from src.core.disk_manager import DiskDevice
    from src.gui import wizard as wizard_module
    from src.gui.wizard import WizardApp

    monkeypatch.setattr(wizard_module.sys, "platform", "win32")
    disk = DiskDevice(
        index=1,
        device_id=r"\\.\PhysicalDrive1",
        drive_letter="E:",
        label="",
        size_bytes=32 * 1024**3,
        model="USB disk",
        vendor="",
        media_type="USB Flash",
        bus_type="USB",
        filesystem="",
        partition_style="GPT",
        is_removable=True,
        system_detection_unknown=True,
    )
    messages = []
    fake_app = SimpleNamespace(
        disk_tree=SimpleNamespace(get_children=lambda: (), insert=lambda *a, **kw: None),
        disk_label=SimpleNamespace(configure=lambda **kwargs: messages.append(kwargs)),
        disks=[],
        selected_disk=None,
        _disks_seq=1,
    )

    WizardApp._handle_disks_result(fake_app, (1, [disk], None))

    assert messages
    assert "temporarily disabled" in messages[-1]["text"].lower()
    assert "connect a usb" not in messages[-1]["text"].lower()
    assert fake_app.disks == [disk]
    assert fake_app.selected_disk is None
