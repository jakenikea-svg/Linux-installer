# Disk safety and known limitations

The installer erases the selected target disk. Back up important data before any installation. The automated tests use simulated disk operations and do not establish that physical disk writes are safe.

This branch rejects multiple simultaneous matches for a selected serial and rechecks the target immediately before partitioning. These checks reduce risk but do not make disk selection atomic with partitioning or subsequent writes.

Known limitations requiring further work:

- A disk may be disconnected or re-enumerated after the final check and before the destructive partition command selects its disk number.
- A single replacement device with the same serial, or a device matching the no-serial index, model and size fallback, may be mistaken for the selected disk.
- Later writes use device indices or volume letters and are not bound to a verified identity throughout the entire operation.

Until these limits are resolved and tested, avoid using the installer on a system with data you cannot afford to lose. Changes on this branch are not in the main branch until merged.
