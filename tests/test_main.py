import sys

import pytest

import main
from src.core import tools
from src.core.disk_manager import DiskDevice

legacy_windows_install = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows installation is temporarily disabled by this stopgap",
)


def _iso(tmp_path):
    path = tmp_path / "ubuntu.iso"
    with open(path, "wb") as fh:
        fh.truncate(101 * 1024 * 1024)
        fh.seek(32768)
        fh.write(b"CD001")
    return str(path)


def _disk(index, **kw):
    base = dict(
        index=index, device_id=f"\\\\.\\PhysicalDrive{index}", drive_letter="E:",
        label="", size_bytes=32 * 1024**3, model="Stick", vendor="",
        media_type="USB Flash", bus_type="USB", filesystem="",
        partition_style="MBR", is_removable=True,
    )
    return DiskDevice(**{**base, **kw})


class FakeDetector:
    def __init__(self, disks):
        self._disks = disks

    def detect_all(self):
        return list(self._disks)


class FakeEngine:
    created = []

    def __init__(self, **kwargs):
        FakeEngine.created.append(kwargs)
        self.kwargs = kwargs

    def run(self):
        return True, "ok"


def _patch_cli(monkeypatch, tmp_path, disks=None):
    FakeEngine.created = []
    monkeypatch.setattr(main, "_is_admin", lambda: True)
    monkeypatch.setattr(main, "_make_disk_detector", lambda: FakeDetector(disks or [_disk(0, is_system=True), _disk(1)]))
    monkeypatch.setattr(main, "_make_engine", lambda **kw: FakeEngine(**kw))
    monkeypatch.setenv("INSTALLER_PW", "password123")


FULL_ARGS = ["--cli", "--boot-mode", "uefi", "--hostname", "box1", "--username", "alice",
             "--timezone", "UTC", "--password-env", "INSTALLER_PW", "--assume-yes"]


@legacy_windows_install
def test_check_exit_code_ok(monkeypatch):
    monkeypatch.setattr(tools, "tool_status", lambda: {"7z": "/usr/bin/7z", "mkfs.ext4": "/sbin/mkfs.ext4", "wsl": None, "grub-mkimage": None})
    assert main.main(["--check"]) == 0


@legacy_windows_install
def test_check_exit_code_missing_tools(monkeypatch):
    monkeypatch.setattr(tools, "tool_status", lambda: {"7z": None, "mkfs.ext4": None, "wsl": None, "grub-mkimage": None})
    assert main.main(["--check"]) == 1


@legacy_windows_install
def test_cli_noninteractive_happy(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "1"] + FULL_ARGS[1:])
    assert rc == 0
    assert len(FakeEngine.created) == 1
    kwargs = FakeEngine.created[0]
    assert kwargs["target_disk"].index == 1
    assert kwargs["boot_mode"] == "uefi"
    assert kwargs["install_config"].password == "password123"
    assert kwargs["install_config"].hostname == "box1"


@legacy_windows_install
def test_cli_refuses_system_disk(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "0"] + FULL_ARGS[1:])
    assert rc == 2
    assert FakeEngine.created == []


@legacy_windows_install
def test_cli_reprompts_on_bad_disk_input(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    answers = iter(["abc", "1", "yes"])
    monkeypatch.setattr(main, "_input", lambda prompt="": next(answers))
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--hostname", "box1", "--username", "alice",
                    "--timezone", "UTC", "--password-env", "INSTALLER_PW"])
    assert rc == 0
    assert FakeEngine.created and FakeEngine.created[0]["target_disk"].index == 1


@legacy_windows_install
def test_cli_dry_run_creates_no_engine(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "1", "--dry-run"] + FULL_ARGS[1:])
    assert rc == 0
    assert FakeEngine.created == []


@legacy_windows_install
def test_cli_missing_password_env(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    monkeypatch.delenv("INSTALLER_PW", raising=False)
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "1", "--boot-mode", "uefi",
                    "--hostname", "box1", "--username", "alice", "--timezone", "UTC",
                    "--password-env", "INSTALLER_PW", "--assume-yes"])
    assert rc == 2
    assert FakeEngine.created == []


@legacy_windows_install
def test_cli_validates_flag_hostname_even_on_dry_run(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "1", "--dry-run",
                    "--boot-mode", "uefi", "--hostname", "bad host", "--username", "alice",
                    "--timezone", "UTC", "--password-env", "INSTALLER_PW", "--assume-yes"])
    assert rc == 2
    assert FakeEngine.created == []


def test_cli_flags_without_cli_flag_are_refused_not_gui():
    assert main.main(["--iso", "x.iso", "--disk", "1"]) == 2


@legacy_windows_install
def test_cli_eof_is_exit_2_not_traceback(tmp_path, monkeypatch):
    _patch_cli(monkeypatch, tmp_path)

    def raise_eof(prompt=""):
        raise EOFError

    monkeypatch.setattr(main, "_input", raise_eof)
    rc = main.main([
        "--cli", "--iso", _iso(tmp_path), "--hostname", "box1",
        "--username", "alice", "--timezone", "UTC",
        "--password-env", "INSTALLER_PW", "--assume-yes",
    ])
    assert rc == 2
    assert FakeEngine.created == []


@legacy_windows_install
def test_cli_refuses_system_unknown_disk(tmp_path, monkeypatch):
    _patch_cli(
        monkeypatch, tmp_path,
        disks=[_disk(0, is_system=True), _disk(1, system_detection_unknown=True)],
    )
    rc = main.main(["--cli", "--iso", _iso(tmp_path), "--disk", "1"] + FULL_ARGS[1:])
    assert rc == 2
    assert FakeEngine.created == []


@legacy_windows_install
def test_check_passes_with_mkfs_probed_inside_wsl(monkeypatch):
    monkeypatch.setattr(tools, "tool_status", lambda: {
        "7z": "/usr/bin/7z", "mkfs.ext4": None, "wsl": "wsl.exe", "grub-mkimage": None,
    })
    monkeypatch.setattr(tools, "seven_zip_version", lambda exe=None: (25, 1))
    monkeypatch.setattr(tools, "wsl_mkfs_available", lambda: "wsl.exe")
    assert main.main(["--check"]) == 0


def test_configure_logging_is_idempotent():
    import logging

    first_path = main.configure_logging()
    count = len(logging.getLogger().handlers)
    assert main.configure_logging() == first_path
    assert len(logging.getLogger().handlers) == count
    assert first_path.name == "installer.log"


def test_windows_cli_exits_before_admin_prompt_or_any_install_setup(monkeypatch, capsys):
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(main, "_is_admin", lambda: (_ for _ in ()).throw(AssertionError("admin probe")))
    monkeypatch.setattr(main, "_make_iso_handler", lambda: (_ for _ in ()).throw(AssertionError("ISO probe")))
    monkeypatch.setattr(main, "_make_disk_detector", lambda: (_ for _ in ()).throw(AssertionError("disk scan")))
    monkeypatch.setattr(main, "_make_engine", lambda **kwargs: (_ for _ in ()).throw(AssertionError("engine")))

    assert main.main(["--cli"]) == 1
    output = capsys.readouterr().out.lower()
    assert "temporarily disabled" in output
    assert "no disk was modified" in output


def test_windows_check_reports_unavailable_not_ready(monkeypatch, capsys):
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(
        tools,
        "tool_status",
        lambda: (_ for _ in ()).throw(AssertionError("dependency readiness must not be reported")),
    )

    assert main.main(["--check"]) == 1
    output = capsys.readouterr().out.lower()
    assert "windows installation is temporarily unavailable" in output
    assert "no install can start" in output
