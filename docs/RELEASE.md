# Release process

Versioning and publishing are automated by [`.github/workflows/ci.yml`](../.github/workflows/ci.yml).

## Where the version lives

`src/__init__.py`:

```python
__version__ = "2.1.0"
```

`pyproject.toml` (`version = { attr = "src.__version__" }`), `build.py` and the GUI all read it from there. Bump it in exactly one place. Changes are documented in [`CHANGELOG.md`](../CHANGELOG.md) — keep an entry per version.

## What CI publishes

The `release` job runs only on **pushes to `main`** (after lint + tests on Linux, tests on Windows, and GRUB-asset generation all pass) and on **`v*` tag pushes**. It:

1. Builds `LinuxOSInstaller.exe` on a Windows runner with bundled GRUB assets (`build.py --onefile --require-grub-assets`) and smoke-tests it (`--version` must exit 0).
2. Creates a **versioned release** named `v<version>` (e.g. `v2.1.0`) when that version doesn't have a release yet, or refreshes its exe asset when it does. Every release automatically carries GitHub's **Source code (zip)** and **Source code (tar.gz)** archives, so sources ship alongside the exe.
3. Deletes and recreates the rolling **`latest`** release (tag included) so it always points at the newest green build of `main`.

Pull requests and feature-branch pushes skip the release job entirely.

## Cutting a release

1. Merge the version bump + `CHANGELOG.md` entry to `main` (a PR or a direct push both work).
2. Watch the [CI + Release](https://github.com/jakenikea-svg/Linux-installer/actions/workflows/ci.yml) run go green.
3. Confirm at [Releases](https://github.com/jakenikea-svg/Linux-installer/releases): the new `v<version>` release and the refreshed `latest` both list `LinuxOSInstaller.exe` plus the source archives.

Releasing a specific commit later is also possible without touching `main`: push a tag `v<version>` — the workflow builds and publishes that exact commit.

## Verifying a release locally (optional)

```bash
sha256sum LinuxOSInstaller.exe        # compare with the hash printed in the CI log
./LinuxOSInstaller.exe --version      # must print the released version
```
