# Security Policy

Linux OS Installer erases disks and extracts untrusted ISO images while
running elevated. Treat both facts seriously.

## Reporting a vulnerability

Please report suspected vulnerabilities **privately** via GitHub's
"Report a vulnerability" (Security → Advisories) on this repository, or
by contacting the maintainer through their GitHub profile if private
advisories are disabled. Do not open a public issue for an unfixed
vulnerability — especially anything that might let an install erase the
wrong disk, or let a crafted ISO write outside the staging area on the
host.

Please include: version (`python main.py --version`), OS, steps to
reproduce, and the installer log if relevant. **Never attach a real
password or an unredacted first-boot script to a report.**

## Safety model (what the code tries to guarantee)

- The system disk is identified positively (boot partition / GPT system
  partition / `%SystemDrive%` association). If it cannot be identified on
  Windows, **all** drives are locked fail-closed.
- The selected target is re-matched by serial number immediately before
  partitioning; a swapped/changed drive aborts the install.
- Nothing destructive happens before preflight: tools (including a probe
  for `mkfs.ext4` *inside* WSL), ISO architecture and squashfs layout,
  free temp space, and — after assembly — the extracted size vs. the
  planned root partition.
- The rootfs is assembled and size-checked **before** partitioning, so
  unsupported or oversized images fail with the target untouched.
- Config generation never writes through symlinks planted in the staging
  tree (symlinked dirs/files are replaced, not followed).
- The new user's password is never baked into the image in plaintext:
  only a SHA-512-crypt hash in a `0600`, self-deleting first-boot script.
- Success is only reported after reading the target back (ext4
  superblock + UUID, MBR signature, `core.img` bytes, ESP contents).

## User guidance

- Only install ISOs from sources you trust: you are installing that
  system's code, and extraction runs elevated on the host.
- Keep 7-Zip at 25.01+ (older versions mishandle malicious symlink
  entries); use `--password-env`, not `--password`, in scripts.
- Double-check the target drive on the confirmation screen. The warning
  is real: `clean` is irreversible.
