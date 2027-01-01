# Disk safety and known limitations

The installer erases the selected target disk. Back up important data before any installation. The automated tests use simulated disk operations and do not establish that physical disk writes are safe.

This prototype rejects multiple simultaneous matches for a reported serial and, on Windows, refuses targets without a usable serial instead of falling back to disk index + model + size. It rejects several common serial placeholders, canonicalizing punctuation and spacing, but this denylist is not complete and a reported serial is not proof of device authenticity. After partitioning it requires the matched disk index to remain the index passed to the partitioner, then checks that the EFI/root drive-letter mapping still belongs to the matched disk. Windows raw volume writes now abort if the volume cannot be locked; this can require closing programs that hold the volume open or retrying after a reboot. These checks reduce risk but do not make selection and writing atomic.

Windows system-disk detection now protects the union of disks associated with the Windows `SystemDrive` volume and disks exposing WMI boot/EFI system partitions, so Windows and boot files on different disks are both locked. If either side cannot be positively mapped, or a reported protected index is missing from disk enumeration, every candidate is locked. This can make the installer unavailable on systems whose WMI data is incomplete; that is intentional fail-closed behavior.

Known limitations requiring further work:

- A disk can be disconnected/re-enumerated between the final pre-partition check and DiskPart acting on its mutable disk number. A post-partition index mismatch is detected, but the partition/erase may already have affected the wrong disk.
- A single replacement device with a cloned, spoofed, or otherwise identical reported serial can still be mistaken for the selected device. The placeholder list is intentionally not claimed to be exhaustive.
- Drive-letter mapping checks and later physical-disk writes have check/use races. The code does not prove that the eventual raw writer handle is bound to the exact disk/partition whose serial and mapping were checked; opening a volume by letter and a disk by index does not establish that binding.
- Locking a volume reduces concurrent filesystem interference after the handle is opened, but does not itself authenticate which physical device that handle refers to or close the race before opening it.

Until these limits are resolved and tested, avoid using the installer on a system with data you cannot afford to lose. Changes on this branch are not in the main branch until merged.
