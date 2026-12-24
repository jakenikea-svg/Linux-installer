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
    assert set(status) == {"7z", "mkfs.ext4", "wsl", "grub-mkimage", "debugfs"}
    for value in status.values():
        assert value is None or isinstance(value, str)


def test_find_mkfs_ext4_either_native_or_none():
    found = tools.find_mkfs_ext4()
    assert found is None or found.endswith("mkfs.ext4")
