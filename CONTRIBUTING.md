# Contributing

## Setup

```bash
pip install -e ".[dev]"   # pytest + ruff
ruff check .
python -m pytest -q       # GUI smoke needs a display (xvfb-run in CI)
```

The version string lives in exactly one place: `src/__init__.py`
(`__version__`). `pyproject.toml`, `build.py` and the GUI all read it
from there — never reintroduce a second copy.

## Rules for destructive code

This tool runs elevated and erases disks. Changes touching partitioning,
raw writes, GRUB installation or config generation must preserve these
invariants (they are covered by tests — keep them covered):

1. **Preflight before destruction.** Anything that can fail cheaply must
   be checked before `diskpart` runs: tools, ISO layout/architecture,
   temp space, extracted-size-vs-partition, BIOS assets.
2. **Fail closed.** Unknown disk index, unidentifiable system disk,
   unknown BIOS offset, missing bootloader → refuse. Never guess Disk 0,
   never swallow a failure into a warning that still reports success.
3. **No `shell=True`.** All subprocesses use argv lists. User input that
   reaches a shell script is `shlex.quote`d; user input that reaches a
   config file is validated by `src/core/validation.py`.
4. **Never follow staging symlinks.** A crafted squashfs can plant
   symlinks; writes into the staging tree must go through real
   directories (`_ensure_real_dir` / `_remove_link` in `filesystem.py`).
5. **No plaintext secrets in the image.** Passwords are stored only as
   hashes in `0600` first-boot files that delete themselves.
6. **Verify on the target, not staging.** New install stages must read
   back what they wrote (superblock, boot sectors, ESP) through the
   `RawReader` seams.
7. **Keep seams injectable.** Partitioner, writers/readers, grub factory
   and tool discovery are constructor-injected so tests use fakes; add
   tests at the seam rather than mocking internals.

## Tests

- Logic tests run on Linux *and* Windows in CI (fakes at every
  destructive seam). Windows-only code paths must have fake-driven tests.
- Real-hardware/VM boot testing is not in CI yet (top TODO: QEMU
  SeaBIOS + UEFI smoke of a produced image). If you change GRUB or
  partitioning behaviour, say so in the PR so it can be manually
  validated.

## Releases

The current CI workflow runs tests only; it does not generate GRUB assets, build
an exe, or publish releases. When preparing a release build, generate assets on
Linux with `python scripts/setup_grub_assets.py` and build on Windows with
`python build.py --onefile --require-grub-assets`. Keep the asset gate: BIOS and
Hybrid modes require bundled assets. See `docs/RELEASE.md` for the current
release process.
