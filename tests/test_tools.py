from src.core import tools


def test_win_path_to_wsl():
    assert tools.win_path_to_wsl(r"C:\Users\a b\stage dir") == "/mnt/c/Users/a b/stage dir"
    assert tools.win_path_to_wsl("D:\\images\\root.img") == "/mnt/d/images/root.img"
    assert tools.win_path_to_wsl("c:/tmp/x") == "/mnt/c/tmp/x"


def test_win_path_to_wsl_rejects_relative_and_unc():
    for bad in [r"relative\path", r"\\server\share\x", ""]:
        try:
            tools.win_path_to_wsl(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_find_executable_extra_path(tmp_path):
    fake = tmp_path / "7z.exe"
    fake.write_text("fake")
    found = tools.find_executable(["definitely-not-a-real-tool-xyz"], extra_paths=[str(fake)])
    assert found == str(fake)


def test_find_executable_missing_returns_none():
    assert tools.find_executable(["definitely-not-a-real-tool-xyz"]) is None


def test_tool_status_shape():
    status = tools.tool_status()
    assert set(status) == {"7z", "mkfs.ext4", "wsl", "grub-mkimage"}
    for value in status.values():
        assert value is None or isinstance(value, str)


def test_find_mkfs_ext4_either_native_or_none():
    found = tools.find_mkfs_ext4()
    assert found is None or found.endswith("mkfs.ext4")


def test_wsl_mkfs_probe_requires_command_inside_distro(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(tools, "wsl_available", lambda: "wsl.exe")
    monkeypatch.setattr(
        tools.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="/usr/sbin/mkfs.ext4\n", stderr=""),
    )
    assert tools.wsl_mkfs_available() == "wsl.exe"

    monkeypatch.setattr(
        tools.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    assert tools.wsl_mkfs_available() is None


def test_seven_zip_version_parsing(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        tools.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="7-Zip 25.01 (x64) : Copyright\n", stderr=""),
    )
    assert tools.seven_zip_version("7z") == (25, 1)
    monkeypatch.setattr(
        tools.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="no version here", stderr=""),
    )
    assert tools.seven_zip_version("7z") is None
