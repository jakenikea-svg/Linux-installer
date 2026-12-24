GRUB Assets
===========

Required files (generated, not committed to git):
  grubx64.efi    - standalone UEFI boot loader
  x86_64-efi/    - UEFI modules
  i386-pc/       - BIOS modules (boot.img + core.img)
  unicode.pf2    - Font (optional)

Generate them on a Linux machine with GRUB installed:

  sudo apt install grub-efi-amd64-bin grub-pc-bin
  python setup_grub_assets.py

Without these assets the installer falls back to the GRUB binaries
shipped inside each ISO; BIOS-only boot mode requires these assets.
