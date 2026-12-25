#!/usr/bin/env python3
"""Render static PNG mockups of the wizard screens (2x, 1880x1280).

The interactive source of truth is index.html in this directory; these
PNGs are snapshots of the same layout/colors/copy for documentation.
Run: python3 render_mockups.py
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
W, H = 1880, 1280
SIDEBAR_W = 456
MAIN_X = SIDEBAR_W + 60
MAIN_R = W - 60

BG = (34, 36, 42)
SIDEBAR = (25, 25, 36)
CARD = (35, 35, 47)
PANEL = (39, 42, 49)
LINE = (58, 61, 71)
TEXT = (232, 232, 240)
MUTED = (154, 154, 176)
FAINT = (106, 106, 128)
GREEN = (127, 212, 127)
RED = (229, 83, 75)
AMBER = (232, 185, 62)
BLUE = (47, 111, 237)
BLUE_D = (36, 86, 196)
BTN = (51, 54, 63)
INPUT = (23, 24, 31)
SEL_ROW = (43, 58, 85)
STEP_BG = (35, 35, 47)

STEPS = ["Welcome", "Select ISO", "Select Disk", "Settings", "Confirm", "Installing", "Done"]


def font(size, bold=False, mono=False):
    name = "DejaVuSansMono" if mono else "DejaVuSans"
    if bold:
        name += "-Bold"
    return ImageFont.truetype(str(FONT_DIR / f"{name}.ttf"), size)


F_HEADING = font(46, bold=True)
F_TITLE = font(38, bold=True)
F_SUB = font(26)
F_BODY = font(27)
F_BODY_B = font(27, bold=True)
F_SMALL = font(24)
F_SMALL_B = font(24, bold=True)
F_MONO = font(24, mono=True)
F_STEP = font(27)
F_SAFETY = font(23, bold=True)


def rr(d, box, r, fill=None, outline=None, width=1):
    d.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def text(d, x, y, s, fnt, fill=TEXT, anchor="la"):
    d.text((x, y), s, font=fnt, fill=fill, anchor=anchor)


def wrap(d, s, fnt, max_w):
    words, lines, cur = s.split(), [], ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if d.textlength(trial, font=fnt) <= max_w:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def chrome(d, step, heading, sub, next_label="Next  ›", back_enabled=True):
    d.rectangle([0, 0, W, H], fill=BG)
    d.rectangle([0, 0, SIDEBAR_W, H], fill=SIDEBAR)
    text(d, 36, 44, "Linux OS Installer", F_TITLE)
    text(d, 36, 96, "Install Linux directly", F_SMALL, MUTED)
    text(d, 36, 126, "onto a drive", F_SMALL, MUTED)

    for i, name in enumerate(STEPS):
        y = 200 + i * 64
        cx, cy = 36 + 24, y + 22
        if i < step:
            d.ellipse([cx - 21, cy - 21, cx + 21, cy + 21], fill=(29, 43, 29))
            text(d, cx, cy, "✓", F_SMALL_B, GREEN, anchor="mm")
            text(d, 110, y + 6, name, F_STEP, GREEN)
        elif i == step:
            rr(d, [24, y - 6, SIDEBAR_W - 24, y + 52], 14, fill=STEP_BG)
            d.ellipse([cx - 21, cy - 21, cx + 21, cy + 21], fill=BLUE)
            text(d, cx, cy, str(i + 1), F_SMALL_B, (255, 255, 255), anchor="mm")
            text(d, 110, y + 6, name, F_STEP, TEXT)
        else:
            d.ellipse([cx - 21, cy - 21, cx + 21, cy + 21], fill=STEP_BG)
            text(d, cx, cy, str(i + 1), F_SMALL_B, FAINT, anchor="mm")
            text(d, 110, y + 6, name, F_STEP, FAINT)

    # safety card (sidebar bottom)
    box = [28, H - 176, SIDEBAR_W - 28, H - 28]
    rr(d, box, 18, fill=CARD, outline=(46, 46, 61))
    lines = wrap(d, "⚠  Your system disk is locked in erase mode. Dual-boot mode unlocks it to install alongside Windows.", F_SAFETY, box[2] - box[0] - 36)
    y = box[1] + 22
    for line in lines:
        text(d, box[0] + 18, y, line, F_SAFETY, AMBER)
        y += 34

    text(d, MAIN_X, 52, heading, F_HEADING)
    text(d, MAIN_X, 118, sub, F_SUB, MUTED)

    # nav buttons
    rr(d, [MAIN_X, H - 100, MAIN_X + 190, H - 36], 14, fill=BTN, outline=LINE)
    text(d, MAIN_X + 95, H - 68, "‹ Back", F_BODY, TEXT if back_enabled else FAINT, anchor="mm")
    rr(d, [MAIN_R - 210, H - 100, MAIN_R, H - 36], 14, fill=BLUE)
    text(d, MAIN_R - 105, H - 68, next_label, F_BODY_B, (255, 255, 255), anchor="mm")


def card(d, y, title, h=300):
    rr(d, [MAIN_X, y, MAIN_R, y + h], 20, fill=PANEL, outline=LINE)
    text(d, MAIN_X + 32, y + 24, title.upper(), F_SMALL_B, MUTED)
    return y + 84


def screen_welcome():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    chrome(d, 0, "Welcome", "Install Linux directly onto a USB drive, HDD or SD card.", back_enabled=False)
    y = 196
    for line in wrap(d, "This wizard extracts a Linux ISO, assembles a real ext4 system, writes it to your target drive and installs GRUB so the drive boots on its own — like a normal OS installation.", F_BODY, MAIN_R - MAIN_X):
        text(d, MAIN_X, y, line, F_BODY, (214, 214, 226))
        y += 40
    y += 16
    for title, desc in [
        ("Partitioning:", "EFI system partition + raw Linux root (no NTFS tricks)"),
        ("OS extraction:", "Squashfs rootfs from the ISO — Ubuntu/Debian-live/Arch style"),
        ("GRUB bootloader:", "Written after extraction; failures are reported, not hidden"),
        ("System config:", "fstab with real UUIDs, hostname, timezone, first-boot user"),
        ("Safety first:", "Your system disk is locked out of the target list"),
    ]:
        text(d, MAIN_X, y, title, F_BODY_B)
        text(d, MAIN_X + 310, y, desc, F_BODY, MUTED)
        y += 48
    y = card(d, y + 28, "You will need", h=312)
    for item in [
        "•  A Linux ISO (squashfs-based live image, x86_64)",
        "•  A target drive, 8 GB or larger (everything on it will be erased)",
        "•  7-Zip installed (https://7-zip.org)",
        "•  On Windows: WSL2 with e2fsprogs, or run from Linux",
        "•  Administrator privileges",
    ]:
        text(d, MAIN_X + 32, y, item, F_BODY, (214, 214, 226))
        y += 42
    return img


def screen_iso():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    chrome(d, 1, "Select ISO", "Choose the Linux ISO you downloaded.")
    rr(d, [MAIN_X, 200, MAIN_R - 240, 264], 14, fill=INPUT, outline=LINE)
    text(d, MAIN_X + 22, 218, r"C:\Users\alice\Downloads\ubuntu-24.04-desktop-amd64.iso", F_BODY)
    rr(d, [MAIN_R - 210, 200, MAIN_R, 264], 14, fill=BTN, outline=LINE)
    text(d, MAIN_R - 105, 232, "Browse…", F_BODY, anchor="mm")
    y = card(d, 310, "ISO information", h=420)
    for label, value in [
        ("Distribution:", "Ubuntu"), ("Version:", "24.04"), ("Architecture:", "x86_64"),
        ("Size:", "5.70 GB"), ("Boot type:", "casper"), ("UEFI:", "Yes"), ("BIOS:", "Yes"),
    ]:
        text(d, MAIN_X + 32, y, label, F_BODY_B)
        text(d, MAIN_X + 340, y, value, F_BODY, MUTED)
        y += 46
    text(d, MAIN_X, y + 18, "✓  Valid ISO selected.", F_BODY, GREEN)
    text(d, MAIN_X, y + 66, "“Not detected” only means 7-Zip could not confirm it — the installer", F_SMALL, FAINT)
    text(d, MAIN_X, y + 98, "re-checks contents during installation.", F_SMALL, FAINT)
    return img


def screen_disk():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    chrome(d, 2, "Select target drive", "Erase a drive, or install alongside Windows.")
    y = card(d, 182, "Install mode", h=176)
    for label, chosen in [
        ("Erase whole disk (USB / external drive)", True),
        ("Install alongside Windows (same disk, dual-boot \u2014 UEFI/GPT)", False),
    ]:
        d.ellipse([MAIN_X + 32, y, MAIN_X + 64, y + 32], outline=MUTED, width=3)
        if chosen:
            d.ellipse([MAIN_X + 41, y + 9, MAIN_X + 55, y + 23], fill=BLUE)
        text(d, MAIN_X + 84, y - 4, label, F_BODY)
        y += 52
    text(d, MAIN_X, 384, "ALL DATA on the selected drive will be permanently erased.", F_BODY_B, RED)
    text(d, MAIN_X, 426, "The system disk is shown locked and cannot be selected.", F_BODY, RED)
    cols = [(MAIN_X, "Type"), (MAIN_X + 250, "Drive"), (MAIN_X + 400, "Label"),
            (MAIN_X + 580, "Size"), (MAIN_X + 780, "Model"), (MAIN_X + 1160, "State")]
    y = 514
    for x, label in cols:
        text(d, x, y, label, F_SMALL_B, MUTED)
    d.line([MAIN_X, y + 36, MAIN_R, y + 36], fill=LINE, width=2)
    rows = [
        ("Internal", "C:", "Windows", "238.5 GB", "Samsung NVMe 970", True, False),
        ("USB Flash", "E:", "STICK", "29.8 GB", "SanDisk Ultra", False, True),
        ("USB HDD", "F:", "BACKUP", "931.5 GB", "WD Elements", False, False),
        ("SD Card", "G:", "—", "7.4 GB", "SDXC Card", False, False),
    ]
    states = ["⚠ SYSTEM", "Disk 1", "Disk 2", "Disk 3"]
    y += 52
    for (typ, drv, label, size, model, locked, selected), state in zip(rows, states, strict=True):
        if selected:
            rr(d, [MAIN_X - 12, y - 8, MAIN_R + 12, y + 46], 10, fill=SEL_ROW)
        color = (119, 119, 136) if locked else ((255, 255, 255) if selected else (214, 214, 226))
        for x, value in zip([c[0] for c in cols], [typ, drv, label, size, model], strict=False):
            text(d, x, y, value, F_BODY, color)
        sx = cols[-1][0]
        if locked:
            tag_w = d.textlength(state, font=F_SMALL_B) + 36
            rr(d, [sx, y - 2, sx + tag_w, y + 40], 20, fill=(58, 44, 20))
            text(d, sx + 18, y + 6, state, F_SMALL_B, AMBER)
        else:
            text(d, sx, y, state, F_BODY, color)
        y += 72
    rr(d, [MAIN_X, y + 16, MAIN_X + 210, y + 80], 14, fill=BTN, outline=LINE)
    text(d, MAIN_X + 105, y + 48, "Refresh", F_BODY, anchor="mm")
    text(d, MAIN_X + 250, y + 32, "Selected: [USB] E: (STICK) [29.8 GB] - SanDisk Ultra", F_BODY, GREEN)
    return img


def screen_settings():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    chrome(d, 3, "Settings", "Boot mode, hostname, user and password.")
    text(d, MAIN_X, 196, "Boot mode:", F_BODY_B)
    options = [
        ("Hybrid (UEFI + BIOS)", "Works on almost any machine. Recommended.", True),
        ("UEFI only", "Modern machines (2012+).", False),
        ("BIOS only", "Legacy machines. Requires bundled BIOS GRUB assets.", False),
    ]
    y = 252
    for label, desc, chosen in options:
        d.ellipse([MAIN_X, y, MAIN_X + 32, y + 32], outline=MUTED, width=3)
        if chosen:
            d.ellipse([MAIN_X + 9, y + 9, MAIN_X + 23, y + 23], fill=BLUE)
        text(d, MAIN_X + 52, y - 4, label, F_BODY)
        text(d, MAIN_X + 52 + d.textlength(label + "  ", font=F_BODY), y - 4, f"— {desc}", F_SMALL, MUTED)
        y += 58
    y = card(d, y + 30, "System settings", h=430)
    fields = [
        ("Hostname:", "linux", False),
        ("Username:", "alice", False),
        ("Password:", "password123", True),
        ("Confirm:", "password123", True),
        ("Timezone:", "Europe/London", False),
    ]
    for label, value, secret in fields:
        text(d, MAIN_X + 32, y + 10, label, F_BODY_B)
        rr(d, [MAIN_X + 220, y, MAIN_X + 820, y + 56], 12, fill=INPUT, outline=LINE)
        shown = "•" * len(value) if secret else value
        text(d, MAIN_X + 242, y + 12, shown, F_BODY)
        y += 72
    d.rectangle([MAIN_X + 32, y + 6, MAIN_X + 58, y + 32], outline=MUTED, width=3)
    text(d, MAIN_X + 76, y, "Show passwords", F_SMALL, MUTED)
    return img


def screen_installing():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    chrome(d, 5, "Installing…", "Do not unplug the drive while this runs.", next_label="Installing…", back_enabled=False)
    text(d, MAIN_X, 210, "Writing image to disk", F_TITLE)
    rr(d, [MAIN_X, 290, MAIN_R, 326], 18, fill=INPUT, outline=LINE)
    bar_w = int((MAIN_R - MAIN_X) * 0.68)
    rr(d, [MAIN_X, 290, MAIN_X + bar_w, 326], 18, fill=BLUE)
    text(d, MAIN_X, 344, "68%", F_BODY, MUTED)
    rr(d, [MAIN_X, 410, MAIN_R, 830], 18, fill=(20, 20, 29), outline=LINE)
    text(d, MAIN_X + 28, 432, "Installation log", F_SMALL_B, MUTED)
    lines = [
        "[Partitioning disk] Disk partitioned. EFI: S: | Root: E:",
        "[Extracting] Extracting root filesystem (filesystem.squashfs)...",
        "[Extracting] Installed kernel and initrd to /boot.",
        "[Configuring system] System configuration generated.",
        "[Creating ext4 image] ext4 image created (9f2c1a44-...).",
        "[Creating ext4 image] Image verified (fstab UUID, kernel, grub.cfg).",
        "[Writing image to disk] Writing: 4.1 / 6.0 GB (68%)",
    ]
    y = 486
    for line in lines:
        text(d, MAIN_X + 28, y, line, F_MONO, (159, 212, 138))
        y += 42
    rr(d, [MAIN_X, 880, MAIN_X + 240, 944], 14, fill=BTN, outline=LINE)
    text(d, MAIN_X + 120, 912, "Save log", F_BODY, anchor="mm")
    rr(d, [MAIN_R - 300, 880, MAIN_R, 944], 14, outline=(110, 43, 39))
    text(d, MAIN_R - 150, 912, "Cancel install", F_BODY, (255, 138, 128), anchor="mm")
    text(d, MAIN_X, 990, "Preflight passed · system disk excluded · image verified before writing", F_SMALL, FAINT)
    return img


SCREENS = {
    "mockup-welcome.png": screen_welcome,
    "mockup-iso.png": screen_iso,
    "mockup-disk.png": screen_disk,
    "mockup-settings.png": screen_settings,
    "mockup-installing.png": screen_installing,
}

def overview(images):
    """2-column contact sheet of every screen (overview.png)."""
    tw, th = 940, 640
    cols, rows = 2, (len(images) + 1) // 2
    sheet = Image.new("RGB", (cols * tw + 30, rows * th + (rows + 1) * 10), (16, 17, 22))
    for i, img in enumerate(images):
        x = 10 + (i % cols) * (tw + 10)
        y = 10 + (i // cols) * (th + 10)
        sheet.paste(img.resize((tw, th), Image.LANCZOS), (x, y))
    return sheet


if __name__ == "__main__":
    rendered = []
    for name, fn in SCREENS.items():
        path = HERE / name
        img = fn()
        img.save(path)
        rendered.append(img)
        print(f"wrote {path}")
    overview_path = HERE / "mockup-overview.png"
    overview(rendered).save(overview_path)
    print(f"wrote {overview_path}")
