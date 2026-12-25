"""
Linux OS Installer - wizard GUI (overhauled).

Design notes:
  * Layout: dark sidebar with step progress + main content area.
  * All background work (ISO analysis, disk enumeration, the install
    itself) runs on worker threads and talks to the UI exclusively via a
    queue polled with ``after()`` — no Tk calls from worker threads.
  * The system disk is listed but locked: it can never be selected.
  * Cancel during install calls ``InstallEngine.cancel()``; closing the
    window mid-install asks first.
  * The installation log is kept in memory and can be saved to a file.
"""

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox

try:
    import ttkbootstrap as ttk

    _HAS_BOOTSTRAP = True
except ImportError:  # pragma: no cover - exercised only without ttkbootstrap
    import tkinter.ttk as ttk

    _HAS_BOOTSTRAP = False

from src.core.disk_manager import DiskDetector, DiskDevice, DiskFormatter
from src.core.filesystem import InstallConfig
from src.core.install_engine import InstallEngine
from src.core.iso_handler import ISOHandler, ISOInfo
from src.core.validation import ValidationError, validate_settings

TITLE = "Linux OS Installer"
VERSION = "2.0.0"
STEP_NAMES = ["Welcome", "Select ISO", "Select Disk", "Settings", "Confirm", "Installing", "Done"]
WINDOW_W, WINDOW_H = 940, 640


class WizardApp(ttk.Window if _HAS_BOOTSTRAP else tk.Tk):
    def __init__(self):
        if _HAS_BOOTSTRAP:
            super().__init__(themename="darkly")
        else:
            super().__init__()
            self.configure(bg="#1a1a2e")

        self.title(f"{TITLE} {VERSION}")
        self.geometry(f"{WINDOW_W}x{WINDOW_H}")
        self.minsize(WINDOW_W, WINDOW_H)

        self.step = 0
        self.iso_path = ""
        self.iso_info: ISOInfo | None = None
        self._iso_pending = False
        self.selected_disk: DiskDevice | None = None
        self.boot_mode = "hybrid"
        self.install_config = InstallConfig()
        self.disks = []
        self.install_success = False
        self.install_message = ""
        self._installing = False
        self._engine: InstallEngine | None = None
        self._install_thread: threading.Thread | None = None
        self._log_lines = []
        self._ui_queue: queue.Queue = queue.Queue()

        self.frames = {}
        self._build_layout()
        self._show_step(0)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, self._poll_queue)

    # -- layout skeleton ----------------------------------------------------

    def _build_layout(self):
        sidebar = tk.Frame(self, bg="#191924", width=228)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        tk.Label(
            sidebar, text=TITLE, bg="#191924", fg="#ffffff",
            font=("Segoe UI", 15, "bold"), anchor="w",
        ).pack(padx=18, pady=(22, 2), anchor="w")
        tk.Label(
            sidebar, text="Install Linux directly\nonto a drive", bg="#191924", fg="#9a9ab0",
            font=("Segoe UI", 9), anchor="w", justify="left",
        ).pack(padx=18, pady=(0, 18), anchor="w")

        self._step_labels = []
        for i, name in enumerate(STEP_NAMES):
            lbl = tk.Label(
                sidebar, text=f"  {i + 1}.  {name}", bg="#191924", fg="#6a6a80",
                font=("Segoe UI", 10), anchor="w",
            )
            lbl.pack(fill="x", padx=12, pady=3)
            self._step_labels.append(lbl)

        tk.Label(
            sidebar,
            text="⚠  Your system disk is locked\nin erase mode. Dual-boot\nmode unlocks it to install\nalongside Windows.",
            bg="#23232f", fg="#c9a227", font=("Segoe UI", 8, "bold"),
            justify="left", anchor="w",
        ).pack(side="bottom", fill="x", padx=14, pady=14, ipadx=8, ipady=8)

        main_frame = ttk.Frame(self)
        main_frame.pack(side="right", fill="both", expand=True)

        self._heading = ttk.Label(main_frame, text="", font=("Segoe UI", 17, "bold"))
        self._heading.pack(anchor="w", padx=28, pady=(20, 0))
        self._subheading = ttk.Label(main_frame, text="", font=("Segoe UI", 9))
        self._subheading.pack(anchor="w", padx=28, pady=(2, 6))

        self.content = ttk.Frame(main_frame)
        self.content.pack(fill="both", expand=True, padx=28, pady=8)

        nav = ttk.Frame(main_frame)
        nav.pack(fill="x", padx=28, pady=(0, 16))
        self.btn_back = ttk.Button(nav, text="< Back", command=self._back, width=14)
        self.btn_back.pack(side="left")
        self.btn_next = ttk.Button(nav, text="Next >", command=self._next, width=16)
        self.btn_next.pack(side="right")

        self._build_welcome()
        self._build_iso()
        self._build_disk()
        self._build_settings()
        self._build_confirm()
        self._build_installing()
        self._build_complete()

    # -- queue polling (main thread only) ------------------------------------

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                handler = getattr(self, f"_handle_{kind}", None)
                if handler:
                    handler(payload)
        except queue.Empty:
            pass
        self.after(120, self._poll_queue)

    def _handle_iso_result(self, payload):
        self._iso_pending = False
        ok, msg, info = payload
        if ok and info is not None:
            self.iso_info = info
            self.iso_labels["distro"].configure(text=info.distro_name or "Unknown")
            self.iso_labels["ver"].configure(text=info.distro_version or "-")
            self.iso_labels["arch"].configure(text=info.arch or "-")
            self.iso_labels["size"].configure(text=f"{info.size_gb:.2f} GB")
            self.iso_labels["type"].configure(text=info.distro_type)
            self.iso_labels["efi"].configure(text="Yes" if info.has_efi else "Not detected")
            self.iso_labels["bios"].configure(text="Yes" if info.has_bios else "Not detected")
            self.iso_status.configure(text="Valid ISO selected.", foreground="green")
        else:
            self.iso_info = None
            self.iso_status.configure(text=f"Invalid ISO: {msg}", foreground="#e5534b")

    def _handle_disks_result(self, disks):
        self.disks = disks
        for item in self.disk_tree.get_children():
            self.disk_tree.delete(item)
        for i, disk in enumerate(disks):
            tags = ("system",) if disk.is_system else ()
            self.disk_tree.insert(
                "", "end", iid=str(i), tags=tags,
                values=(
                    disk.media_type,
                    disk.drive_letter or "-",
                    disk.label or "-",
                    f"{disk.size_gb:.1f} GB",
                    disk.model or "-",
                    "⚠ SYSTEM" if disk.is_system else ("" if disk.is_selectable else "index ?"),
                ),
            )
        if self.install_mode_var.get() == "dualboot":
            if any(d.is_system and d.index is not None for d in disks):
                self.disk_label.configure(
                    text="Select the ⚠ SYSTEM disk — Linux installs alongside Windows.",
                    foreground="green",
                )
            else:
                self.disk_label.configure(
                    text="No usable system disk found for dual-boot (needs a known disk index).",
                    foreground="#e5534b",
                )
            return
        selectable = [d for d in disks if d.is_selectable]
        if selectable:
            self.disk_label.configure(
                text=f"{len(selectable)} selectable drive(s) — system disk excluded.",
                foreground="green",
            )
        else:
            self.disk_label.configure(
                text="No selectable drives. Connect a USB drive and click Refresh.",
                foreground="#e5534b",
            )

    def _handle_install_log(self, payload):
        phase, progress, msg = payload
        self.phase_label.configure(text=phase.value)
        self.progress["value"] = progress * 100
        self.pct_label.configure(text=f"{progress * 100:.0f}%")
        line = f"[{phase.value}] {msg}"
        self._log_lines.append(line)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _handle_install_done(self, payload):
        ok, msg = payload
        self.install_success = ok
        self.install_message = msg
        self._installing = False
        self.step = 6
        self._show_step(6)

    # -- step 1: welcome -------------------------------------------------------

    def _build_welcome(self):
        f = ttk.Frame(self.content)
        self.frames[0] = f
        ttk.Label(f, text="Install Linux on a drive — for real.", font=("Segoe UI", 14, "bold")).pack(anchor="w", pady=(14, 6))
        ttk.Label(
            f,
            text="This wizard extracts a Linux ISO, assembles a real ext4 system, "
                 "writes it to your target drive and installs GRUB so the drive "
                 "boots on its own — like a normal OS installation.",
            font=("Segoe UI", 9), wraplength=640, justify="left",
        ).pack(anchor="w", pady=(0, 12))

        for title, desc in [
            ("Partitioning", "EFI system partition + raw Linux root (no NTFS tricks)"),
            ("OS extraction", "Squashfs rootfs — Ubuntu/Debian-live/Arch/Fedora/openSUSE layouts"),
            ("GRUB bootloader", "Written after extraction; failures are reported, not hidden"),
            ("System config", "fstab with real UUIDs, hostname, timezone, first-boot user"),
            ("Safety first", "Erase mode locks the system disk; dual-boot shrinks Windows instead"),
        ]:
            row = ttk.Frame(f)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=f"  {title}:", font=("Segoe UI", 9, "bold"), width=20, anchor="w").pack(side="left")
            ttk.Label(row, text=desc, font=("Segoe UI", 9)).pack(side="left", anchor="w")

        card = ttk.LabelFrame(f, text="You will need", padding=10)
        card.pack(fill="x", pady=(16, 0))
        ttk.Label(
            card,
            text="• A Linux ISO (squashfs-based live image, x86_64)\n"
                 "• A target drive, 8 GB or larger (erase mode wipes it; dual-boot shrinks Windows)\n"
                 "• 7-Zip installed (https://7-zip.org)\n"
                 "• On Windows: WSL2 with e2fsprogs, or run from Linux\n"
                 "• Administrator privileges",
            font=("Segoe UI", 9), justify="left",
        ).pack(anchor="w")

    # -- step 2: ISO -------------------------------------------------------------

    def _build_iso(self):
        f = ttk.Frame(self.content)
        self.frames[1] = f
        pf = ttk.Frame(f)
        pf.pack(fill="x", pady=(10, 4))
        self.iso_path_var = tk.StringVar()
        ttk.Entry(pf, textvariable=self.iso_path_var, font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(pf, text="Browse...", command=self._browse_iso, width=12).pack(side="right")

        info_frame = ttk.LabelFrame(f, text="ISO information", padding=10)
        info_frame.pack(fill="x", pady=10)
        self.iso_labels = {}
        for label, key in [("Distribution", "distro"), ("Version", "ver"), ("Architecture", "arch"),
                           ("Size", "size"), ("Boot type", "type"), ("UEFI", "efi"), ("BIOS", "bios")]:
            row = ttk.Frame(info_frame)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=f"{label}:", font=("Segoe UI", 9, "bold"), width=16, anchor="w").pack(side="left")
            lbl = ttk.Label(row, text="-", font=("Segoe UI", 9), anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            self.iso_labels[key] = lbl

        self.iso_status = ttk.Label(f, text="Choose an ISO to continue.", font=("Segoe UI", 9))
        self.iso_status.pack(anchor="w")
        ttk.Label(
            f, text="Note: “Not detected” only means 7-Zip could not confirm it — "
                    "the installer re-checks contents during installation.",
            font=("Segoe UI", 8), wraplength=640,
        ).pack(anchor="w", pady=(8, 0))

    def _browse_iso(self):
        path = filedialog.askopenfilename(
            title="Select Linux ISO", filetypes=[("ISO images", "*.iso"), ("All files", "*.*")],
        )
        if path:
            self.iso_path_var.set(path)
            self._validate_iso_async()

    def _validate_iso_async(self):
        path = self.iso_path_var.get().strip()
        if not path or not os.path.isfile(path):
            self.iso_status.configure(text="Select a valid ISO file.", foreground="#e5534b")
            self.iso_info = None
            return
        self.iso_path = path
        self._iso_pending = True
        self.iso_status.configure(text="Analyzing ISO…", foreground="orange")

        def work():
            handler = ISOHandler()
            ok, msg = handler.validate_iso(path)
            info = handler.analyze_iso(path) if ok else None
            self._ui_queue.put(("iso_result", (ok, msg, info)))

        threading.Thread(target=work, daemon=True).start()

    # -- step 3: disk --------------------------------------------------------------

    def _build_disk(self):
        f = ttk.Frame(self.content)
        self.frames[2] = f

        mode_frame = ttk.LabelFrame(f, text="Install mode", padding=8)
        mode_frame.pack(fill="x", pady=(8, 8))
        self.install_mode_var = tk.StringVar(value="erase")
        ttk.Radiobutton(
            mode_frame, text="Erase whole disk (USB / external drive)",
            variable=self.install_mode_var, value="erase",
            command=self._sync_install_mode,
        ).pack(anchor="w")
        ttk.Radiobutton(
            mode_frame, text="Install alongside Windows (same disk, dual-boot — UEFI/GPT)",
            variable=self.install_mode_var, value="dualboot",
            command=self._sync_install_mode,
        ).pack(anchor="w")
        self.dualboot_gb_var = tk.StringVar(value="32")
        self._dualboot_size_row = ttk.Frame(mode_frame)
        ttk.Label(self._dualboot_size_row, text="Linux size (GB):",
                  font=("Segoe UI", 9, "bold")).pack(side="left")
        ttk.Entry(self._dualboot_size_row, textvariable=self.dualboot_gb_var,
                  font=("Segoe UI", 9), width=8).pack(side="left", padx=6)
        ttk.Label(self._dualboot_size_row,
                  text="taken from the Windows partition (Windows keeps ≥ 16 GB)",
                  font=("Segoe UI", 8)).pack(side="left")

        self._disk_warn = ttk.Label(
            f, text="ALL DATA on the selected drive will be permanently erased.\n"
                    "The system disk is shown locked and cannot be selected.",
            font=("Segoe UI", 9), foreground="#e5534b", justify="left",
        )
        self._disk_warn.pack(anchor="w", pady=(0, 8))

        cols = ("type", "drive", "label", "size", "model", "state")
        self.disk_tree = ttk.Treeview(f, columns=cols, show="headings", height=7, selectmode="browse")
        for col, heading, width in [("type", "Type", 110), ("drive", "Drive", 70), ("label", "Label", 90),
                                    ("size", "Size", 90), ("model", "Model", 230), ("state", "State", 110)]:
            self.disk_tree.heading(col, text=heading)
            self.disk_tree.column(col, width=width, anchor="center" if col in ("drive", "size", "state") else "w")
        self.disk_tree.tag_configure("system", foreground="#777788")
        self.disk_tree.pack(fill="both", expand=True)
        self.disk_tree.bind("<<TreeviewSelect>>", self._on_disk_select)

        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=8)
        ttk.Button(bottom, text="Refresh", command=self._refresh_disks, width=12).pack(side="left")
        self.disk_label = ttk.Label(bottom, text="", font=("Segoe UI", 9))
        self.disk_label.pack(side="left", padx=10)

    def _sync_install_mode(self):
        """React to the erase/dual-boot radio: warning text, size row,
        boot-mode availability, and disk-list semantics."""
        dual = self.install_mode_var.get() == "dualboot"
        if dual:
            self._dualboot_size_row.pack(fill="x", pady=(6, 0))
            self._disk_warn.configure(
                text="Windows stays intact: its partition shrinks by the Linux size "
                     "and both systems share the EFI partition.\n"
                     "Select the ⚠ SYSTEM disk below. Back up important files first."
            )
        else:
            self._dualboot_size_row.pack_forget()
            self._disk_warn.configure(
                text="ALL DATA on the selected drive will be permanently erased.\n"
                     "The system disk is shown locked and cannot be selected."
            )
        for radio in self._boot_radios.values():
            val = radio.cget("value")
            radio.configure(state="disabled" if dual and val != "uefi" else "normal")
        if dual:
            self.boot_mode_var.set("uefi")
            self._boot_note.configure(
                text="Dual-boot installs via UEFI on the shared EFI partition.")
        else:
            self._boot_note.configure(text="")
        self.selected_disk = None
        if getattr(self, "disks", None):
            self._handle_disks_result(self.disks)
        if self.step == 2:
            self._subheading.configure(text=(
                "Shrink Windows and install Linux alongside it on the system disk."
                if dual else
                "The system disk is locked and cannot be selected."
            ))

    def _refresh_disks(self):
        self.selected_disk = None

        def work():
            disks = DiskDetector().detect_all()
            self._ui_queue.put(("disks_result", disks))

        threading.Thread(target=work, daemon=True).start()

    def _on_disk_select(self, _event=None):
        sel = self.disk_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        disk = self.disks[idx]
        dual = self.install_mode_var.get() == "dualboot"
        usable = disk.is_selectable or (dual and disk.is_system and disk.index is not None)
        if not usable:
            self.disk_tree.selection_remove(sel[0])
            self.selected_disk = None
            if disk.is_system:
                text = "⛔ That is your system disk — locked in erase mode. Switch to dual-boot to use it."
            else:
                text = "⛔ This drive's disk index is unknown, so it cannot be partitioned safely."
            self.disk_label.configure(text=text, foreground="#e5534b")
            return
        if dual and not disk.is_system:
            self.disk_tree.selection_remove(sel[0])
            self.selected_disk = None
            self.disk_label.configure(
                text="⛔ Dual-boot installs alongside Windows on the SYSTEM disk. "
                     "Pick the ⚠ SYSTEM drive, or use erase mode for this drive.",
                foreground="#e5534b",
            )
            return
        self.selected_disk = disk
        if dual:
            self.disk_label.configure(
                text=f"Selected: {disk.display_name} — Linux installs ALONGSIDE Windows.",
                foreground="green",
            )
        else:
            self.disk_label.configure(text=f"Selected: {disk.display_name}", foreground="green")

    # -- step 4: settings ------------------------------------------------------------

    def _build_settings(self):
        f = ttk.Frame(self.content)
        self.frames[3] = f

        ttk.Label(f, text="Boot mode:", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(10, 4))
        self.boot_mode_var = tk.StringVar(value="hybrid")
        self._boot_radios = {}
        for val, text, desc in [
            ("hybrid", "Hybrid (UEFI + BIOS)", "Works on almost any machine. Recommended."),
            ("uefi", "UEFI only", "Modern machines (2012+)."),
            ("bios", "BIOS only", "Legacy machines. Requires bundled BIOS GRUB assets."),
        ]:
            row = ttk.Frame(f)
            row.pack(fill="x", padx=6, pady=1)
            radio = ttk.Radiobutton(row, text=text, variable=self.boot_mode_var, value=val)
            radio.pack(anchor="w")
            self._boot_radios[val] = radio
            ttk.Label(row, text=f" — {desc}", font=("Segoe UI", 8)).pack(anchor="w", padx=24)
        self._boot_note = ttk.Label(f, text="", font=("Segoe UI", 8), foreground="#c9a227")
        self._boot_note.pack(anchor="w", padx=6)

        settings = ttk.LabelFrame(f, text="System settings", padding=10)
        settings.pack(fill="x", pady=(14, 0))

        self.hostname_var = tk.StringVar(value="linux")
        self.username_var = tk.StringVar(value="user")
        self.password_var = tk.StringVar()
        self.password2_var = tk.StringVar()
        self.tz_var = tk.StringVar(value="UTC")

        fields = [
            ("Hostname:", self.hostname_var, False),
            ("Username:", self.username_var, False),
            ("Password:", self.password_var, True),
            ("Confirm:", self.password2_var, True),
            ("Timezone:", self.tz_var, False),
        ]
        self._field_errors = {}
        self._pw_entries = []
        for label, var, secret in fields:
            row = ttk.Frame(settings)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label, font=("Segoe UI", 9, "bold"), width=12, anchor="w").pack(side="left")
            entry = ttk.Entry(row, textvariable=var, font=("Segoe UI", 9), width=28, show="*" if secret else "")
            entry.pack(side="left", padx=5)
            if secret:
                self._pw_entries.append(entry)
            err = ttk.Label(row, text="", font=("Segoe UI", 8), foreground="#e5534b")
            err.pack(side="left", padx=6)
            self._field_errors[label] = err
            entry.bind("<FocusOut>", lambda _e: self._validate_settings_fields())

        show_row = ttk.Frame(settings)
        show_row.pack(fill="x", pady=(4, 0))
        self._show_pw = tk.BooleanVar(value=False)
        ttk.Checkbutton(show_row, text="Show passwords", variable=self._show_pw,
                        command=self._toggle_password_visibility).pack(anchor="w")

    def _toggle_password_visibility(self):
        show = "" if self._show_pw.get() else "*"
        for entry in self._password_entries():
            entry.configure(show=show)

    def _password_entries(self):
        return list(getattr(self, "_pw_entries", []))

    def _validate_settings_fields(self) -> bool:
        try:
            values = validate_settings(
                self.hostname_var.get(), self.username_var.get(),
                self.password_var.get(), self.password2_var.get(), self.tz_var.get(),
            )
        except ValidationError:
            return False
        self.install_config.hostname = values["hostname"]
        self.install_config.username = values["username"]
        self.install_config.password = values["password"]
        self.install_config.timezone = values["timezone"]
        self.boot_mode = self.boot_mode_var.get()
        return True

    # -- step 5: confirm ---------------------------------------------------------------

    def _build_confirm(self):
        f = ttk.Frame(self.content)
        self.frames[4] = f
        frame = ttk.LabelFrame(f, text="Installation summary", padding=12)
        frame.pack(fill="x", pady=(10, 6))
        self.confirm_labels = {}
        for label, key in [("ISO file", "iso"), ("Distribution", "distro"), ("Target drive", "disk"),
                           ("Disk size", "disk_size"), ("Disk index", "disk_index"),
                           ("Install mode", "mode"), ("Linux size", "linsize"),
                           ("Boot mode", "bootmode"), ("Hostname", "hostname"),
                           ("Username", "username"), ("Timezone", "tz")]:
            row = ttk.Frame(frame)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=f"{label}:", font=("Segoe UI", 9, "bold"), width=16, anchor="w").pack(side="left")
            lbl = ttk.Label(row, text="-", font=("Segoe UI", 9), anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            self.confirm_labels[key] = lbl

        self._confirm_warn = ttk.Label(
            f, text="⚠  ALL DATA on the target drive will be erased permanently. This cannot be undone.",
            font=("Segoe UI", 10, "bold"), foreground="#e5534b",
        )
        self._confirm_warn.pack(anchor="w", pady=(10, 6))

        self.erase_var = tk.BooleanVar(value=False)
        self._erase_check = ttk.Checkbutton(
            f, text="I understand — erase the target drive and install Linux",
            variable=self.erase_var, command=self._update_confirm_next,
        )
        self._erase_check.pack(anchor="w")

    def _update_confirm_next(self):
        self.btn_next.configure(state="normal" if self.erase_var.get() else "disabled",
                                text="Install" if self.erase_var.get() else "Check the box to install")

    def _update_confirm(self):
        if self.iso_info:
            self.confirm_labels["iso"].configure(text=os.path.basename(self.iso_path))
            self.confirm_labels["distro"].configure(text=self.iso_info.display_name)
        if self.selected_disk:
            self.confirm_labels["disk"].configure(text=self.selected_disk.display_name)
            self.confirm_labels["disk_size"].configure(text=f"{self.selected_disk.size_gb:.1f} GB")
            self.confirm_labels["disk_index"].configure(text=str(self.selected_disk.index))
        dual = self.install_mode_var.get() == "dualboot"
        self.confirm_labels["mode"].configure(
            text="Install alongside Windows (dual-boot)" if dual else "Erase whole disk")
        self.confirm_labels["linsize"].configure(
            text=f"{self.dualboot_gb_var.get()} GB (from the Windows partition)" if dual else "—")
        if dual:
            self._confirm_warn.configure(
                text=f"⚠  The Windows partition will shrink by {self.dualboot_gb_var.get()} GB. "
                     "Windows files are not erased — but back up anything important first.")
            self._erase_check.configure(
                text="I understand — shrink Windows and install Linux alongside it")
        else:
            self._confirm_warn.configure(
                text="⚠  ALL DATA on the target drive will be erased permanently. This cannot be undone.")
            self._erase_check.configure(
                text="I understand — erase the target drive and install Linux")
        self.confirm_labels["bootmode"].configure(text=self.boot_mode)
        self.confirm_labels["hostname"].configure(text=self.install_config.hostname)
        self.confirm_labels["username"].configure(text=self.install_config.username)
        self.confirm_labels["tz"].configure(text=self.install_config.timezone)

    # -- step 6: installing -------------------------------------------------------------

    def _build_installing(self):
        f = ttk.Frame(self.content)
        self.frames[5] = f
        self.phase_label = ttk.Label(f, text="Preparing…", font=("Segoe UI", 11, "bold"))
        self.phase_label.pack(anchor="w", pady=(12, 6))
        self.progress = ttk.Progressbar(f, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(0, 3))
        self.pct_label = ttk.Label(f, text="0%", font=("Segoe UI", 9))
        self.pct_label.pack(anchor="w")

        log_frame = ttk.LabelFrame(f, text="Installation log", padding=6)
        log_frame.pack(fill="both", expand=True, pady=(10, 6))
        self.log_text = tk.Text(log_frame, height=10, font=("Consolas", 8), wrap="word",
                                state="disabled", bg="#14141d", fg="#9fd48a")
        self.log_text.pack(fill="both", expand=True)

        btn_row = ttk.Frame(f)
        btn_row.pack(fill="x")
        self.btn_save_log = ttk.Button(btn_row, text="Save log", command=self._save_log, width=14)
        self.btn_save_log.pack(side="left")
        self.btn_cancel_install = ttk.Button(btn_row, text="Cancel install", command=self._cancel_install, width=16)
        self.btn_cancel_install.pack(side="right")

    def _save_log(self):
        path = filedialog.asksaveasfilename(
            title="Save installation log", initialfile="linux-installer.log",
            defaultextension=".log", filetypes=[("Log files", "*.log"), ("All files", "*.*")],
        )
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(self._log_lines))
            messagebox.showinfo("Log saved", f"Saved to:\n{path}")

    def _cancel_install(self):
        if self._engine is not None:
            self._engine.cancel()
            self.phase_label.configure(text="Cancelling… (current step will stop safely)")
            self.btn_cancel_install.configure(state="disabled")

    def _start_install(self):
        self._installing = True
        self.install_success = False
        self._log_lines = []
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.btn_cancel_install.configure(state="normal")

        try:
            dualboot_mb = int(self.dualboot_gb_var.get()) * 1024
        except ValueError:
            dualboot_mb = 32 * 1024
        engine = InstallEngine(
            iso_path=self.iso_path,
            target_disk=self.selected_disk,
            boot_mode=self.boot_mode,
            install_mode=self.install_mode_var.get(),
            dualboot_size_mb=dualboot_mb,
            install_config=self.install_config,
            callback=lambda phase, progress, msg: self._ui_queue.put(
                ("install_log", (phase, progress, msg))
            ),
        )
        self._engine = engine

        def work():
            try:
                result = engine.run()
            except Exception as exc:  # engine guards itself; belt and braces for the UI
                result = (False, f"Unexpected error: {exc}")
            self._ui_queue.put(("install_done", result))

        self._install_thread = threading.Thread(target=work, daemon=True)
        self._install_thread.start()

    # -- step 7: complete -----------------------------------------------------------------

    def _build_complete(self):
        f = ttk.Frame(self.content)
        self.frames[6] = f
        self.done_title = ttk.Label(f, text="", font=("Segoe UI", 17, "bold"))
        self.done_title.pack(anchor="w", pady=(16, 8))
        self.done_msg = ttk.Label(f, text="", font=("Segoe UI", 10), wraplength=640, justify="left")
        self.done_msg.pack(anchor="w", pady=(0, 10))

        instr = ttk.LabelFrame(f, text="How to boot your installed Linux", padding=12)
        instr.pack(fill="x", pady=6)
        for txt in [
            "1. Keep the drive connected and restart the computer.",
            "2. Press the boot-menu key during startup (F12 / F8 / Esc).",
            "3. Select this drive — GRUB appears as “Linux (Installed)”.",
            "4. On first boot your user account is created automatically.",
            "5. Change your password right after the first login.",
        ]:
            ttk.Label(instr, text=txt, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=2)

        keys = ttk.LabelFrame(f, text="Common boot-menu keys", padding=10)
        keys.pack(fill="x", pady=6)
        ttk.Label(keys, text="Dell: F12   •   HP: F9   •   Lenovo: F12   •   ASUS: F8/Esc   •   Acer: F12",
                  font=("Segoe UI", 9)).pack(anchor="w")

    def _update_complete(self):
        if self.install_success:
            self.done_title.configure(text="✓ Installation complete!")
            self.done_msg.configure(text="Linux has been installed on your drive and verified.")
        else:
            self.done_title.configure(text="✗ Installation failed")
            self.done_msg.configure(
                text=f"{self.install_message}\n\nUse “Save log” on the previous screen "
                     "to keep the details for a bug report.",
            )

    # -- navigation ------------------------------------------------------------------------

    def _show_step(self, step):
        self.step = step
        for frame in self.frames.values():
            frame.pack_forget()
        if step in self.frames:
            self.frames[step].pack(fill="both", expand=True)

        headings = {
            0: ("Welcome", "Install Linux directly onto a USB drive, HDD or SD card."),
            1: ("Select ISO", "Choose the Linux ISO you downloaded."),
            2: ("Select target drive", "Erase a drive, or install alongside Windows."),
            3: ("Settings", "Boot mode, hostname, user and password."),
            4: ("Review & confirm", "Check everything before installing."),
            5: ("Installing…", "Do not unplug the drive while this runs."),
            6: ("Done", ""),
        }
        title, sub = headings.get(step, ("", ""))
        self._heading.configure(text=title)
        self._subheading.configure(text=sub)

        for i, lbl in enumerate(self._step_labels):
            if i < step:
                lbl.configure(fg="#7fd47f", text=f"  ✓ {i + 1}.  {STEP_NAMES[i]}")
            elif i == step:
                lbl.configure(fg="#ffffff", text=f"  ▶ {i + 1}.  {STEP_NAMES[i]}")
            else:
                lbl.configure(fg="#6a6a80", text=f"  {i + 1}.  {STEP_NAMES[i]}")

        self.btn_back.configure(state="disabled" if step in (0, 5, 6) else "normal")
        if step == 4:
            self.btn_next.configure(text="Install" if self.erase_var.get() else "Check the box to install")
            self.btn_next.configure(state="normal" if self.erase_var.get() else "disabled")
            self._update_confirm()
        elif step == 5:
            self.btn_next.configure(state="disabled", text="Installing…")
        elif step == 6:
            self.btn_next.configure(state="normal", text="Finish")
            self._update_complete()
        else:
            self.btn_next.configure(state="normal", text="Next >")

        if step == 2:
            self._refresh_disks()

    def _next(self):
        if self.step == 1:
            path_now = self.iso_path_var.get().strip()
            if path_now != self.iso_path:
                self._validate_iso_async()
                messagebox.showwarning("ISO", "Analyzing the ISO — please check the result, then click Next again.")
                return
            if getattr(self, "_iso_pending", False):
                messagebox.showwarning("ISO", "Still analyzing the ISO — give it a second, then click Next.")
                return
            if not self.iso_info:
                messagebox.showwarning("No ISO", "Select a valid Linux ISO first.")
                return
        elif self.step == 2:
            if self.selected_disk is None:
                messagebox.showwarning("No drive", "Select a target drive first.")
                return
            if self.install_mode_var.get() == "dualboot":
                if not self.selected_disk.is_system:
                    messagebox.showwarning(
                        "Dual-boot", "Dual-boot installs alongside Windows on the SYSTEM disk.")
                    return
                try:
                    gb = int(self.dualboot_gb_var.get())
                except ValueError:
                    messagebox.showwarning("Linux size", "Enter a whole number of GB for the Linux partition.")
                    return
                if gb < 8:
                    messagebox.showwarning("Linux size", "Linux needs at least 8 GB.")
                    return
                self._dualboot_gb = gb
            elif not self.selected_disk.is_selectable:
                messagebox.showwarning("Drive locked", "That drive cannot be safely partitioned.")
                return
        elif self.step == 3:
            try:
                values = validate_settings(
                    self.hostname_var.get(), self.username_var.get(),
                    self.password_var.get(), self.password2_var.get(), self.tz_var.get(),
                )
            except ValidationError as exc:
                messagebox.showwarning("Check the settings", str(exc))
                return
            self.install_config.hostname = values["hostname"]
            self.install_config.username = values["username"]
            self.install_config.password = values["password"]
            self.install_config.timezone = values["timezone"]
            self.boot_mode = "uefi" if self.install_mode_var.get() == "dualboot" else self.boot_mode_var.get()
        elif self.step == 4:
            if self.install_mode_var.get() == "dualboot":
                prompt = (
                    f"Windows on {self.selected_disk.display_name} will shrink by "
                    f"{self.dualboot_gb_var.get()} GB and Linux will be installed "
                    "alongside it.\n\nProceed?"
                )
            else:
                prompt = f"All data on {self.selected_disk.display_name} will be ERASED.\n\nProceed?"
            if not messagebox.askyesno("Final confirmation", prompt):
                return
            self.step = 5
            self._show_step(5)
            self._start_install()
            return
        elif self.step == 6:
            self.destroy()
            return
        self._show_step(self.step + 1)

    def _back(self):
        if self.step == 5:
            return
        self._show_step(max(0, self.step - 1))

    def _on_close(self):
        if self._installing:
            if messagebox.askyesno(
                "Cancel installation?",
                "An installation is running. Cancelling now may leave the target "
                "drive incomplete.\n\nCancel the install and exit?",
            ):
                self._cancel_install()
                self.destroy()
            return
        self.destroy()


def main():
    if sys.platform == "win32" and not DiskFormatter.is_admin():
        root = tk.Tk()
        root.withdraw()
        wants_elevation = messagebox.askyesno(
            "Administrator required",
            "This app needs administrator privileges to partition disks.\nRestart elevated?",
        )
        root.destroy()
        if wants_elevation and DiskFormatter.relaunch_as_admin():
            return
        if wants_elevation:
            print("Elevation was declined or failed; exiting.")
        sys.exit(1)

    app = WizardApp()
    app.mainloop()


if __name__ == "__main__":
    main()
