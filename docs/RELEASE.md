# Release process

## Current behavior

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) is a test-only workflow. It runs Ruff and the full pytest suite on Linux (under Xvfb) and the full pytest suite on Windows with destructive operations mocked. It has `permissions: contents: read` and no release or binary-build job.

Pushes to `main`, pull requests, and manual dispatches do not publish GitHub Releases. Pushing a `v*` tag does not publish a release with the current workflow.

The existing [`latest` release](https://github.com/jakenikea-svg/Linux-installer/releases/tag/latest) contains `LinuxOSInstaller.exe` built by a feature-branch CI run from commit `c185935da75dccd9d7c3ec063cc518a86eb09d74` on `arena/36a744fa-linux-installer`. It is a historical artifact, not a rolling build refreshed by current `main` CI.

## Where the version lives

`src/__init__.py`:

```python
__version__ = "2.1.0"
```

`pyproject.toml` (`version = { attr = "src.__version__" }`), `build.py` and the GUI all read it from there. Bump it in exactly one place. Changes are documented in [`CHANGELOG.md`](../CHANGELOG.md) — keep an entry per version.

## Building a Windows binary

1. On Linux, install the GRUB packages and generate the bundled assets:

   ```bash
   sudo apt install grub-efi-amd64-bin grub-pc-bin
   python scripts/setup_grub_assets.py
   ```

   Make the generated `assets/` directory available on the Windows build host.

2. On Windows, build the single-file executable:

   ```cmd
   pip install -e ".[build]"
   python build.py --onefile --require-grub-assets
   ```

   The output is `dist\LinuxOSInstaller.exe`.

3. Smoke-test the executable:

   ```cmd
   dist\LinuxOSInstaller.exe --version
   ```

   The printed version must match `src/__init__.py`. BIOS and Hybrid modes require the bundled GRUB assets; UEFI mode can fall back to each ISO's own GRUB binaries.

## Publishing a release

The current `main` workflow cannot upload release assets. Publish a binary with separate release automation or a manual GitHub Release, and record the source commit and verification in the release notes. Do not describe pushes to `main` or `v*` tags as automatically releasing binaries unless a release workflow is added.
