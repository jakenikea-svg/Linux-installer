"""Input validation shared by the GUI, CLI and install engine.

Everything that ends up in a generated config file or shell script passes
through here first. Validators return the normalized value or raise
``ValidationError`` with a user-facing message.
"""

import re


class ValidationError(ValueError):
    """Raised when user-supplied installation settings are invalid."""


RESERVED_USERNAMES = {"root", "nobody", "daemon", "bin", "sys", "sync", "halt", "shutdown"}

_HOST_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
_USERNAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def validate_hostname(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValidationError("Hostname is required.")
    if len(name) > 253:
        raise ValidationError("Hostname is too long (max 253 characters).")
    for label in name.split("."):
        if not _HOST_LABEL.match(label):
            raise ValidationError(
                f"Invalid hostname {name!r}: use letters, digits and hyphens; "
                "labels may not start or end with a hyphen."
            )
    return name


def validate_username(name: str) -> str:
    name = (name or "").strip()
    if not _USERNAME.match(name):
        raise ValidationError(
            f"Invalid username {name!r}: lowercase letters, digits, '_' and '-', "
            "starting with a letter or underscore (max 32 characters)."
        )
    if name in RESERVED_USERNAMES:
        raise ValidationError(f"Username {name!r} is reserved by the system.")
    return name


def validate_password(password: str, confirm: str | None = None) -> str:
    if not password:
        raise ValidationError("Password is required (there is no default password).")
    if "\n" in password or "\r" in password or "\x00" in password:
        raise ValidationError("Password may not contain newlines.")
    if len(password) < 8:
        raise ValidationError("Password must be at least 8 characters long.")
    if confirm is not None and password != confirm:
        raise ValidationError("Passwords do not match.")
    return password


def validate_timezone(tz: str) -> str:
    tz = (tz or "").strip()
    if not tz:
        raise ValidationError("Timezone is required.")
    if tz in ("UTC", "GMT"):
        return tz
    parts = tz.split("/")
    if not (2 <= len(parts) <= 3):
        raise ValidationError(f"Invalid timezone {tz!r} (expected e.g. 'Europe/London').")
    for part in parts:
        if part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9_+\-]+", part):
            raise ValidationError(f"Invalid timezone {tz!r} (expected e.g. 'Europe/London').")
    if not parts[0][0].isalpha():
        raise ValidationError(f"Invalid timezone {tz!r} (expected e.g. 'Europe/London').")
    return tz


def validate_settings(
    hostname: str,
    username: str,
    password: str,
    confirm: str | None = None,
    timezone: str = "UTC",
) -> dict:
    """Validate the whole settings form; returns normalized values."""
    return {
        "hostname": validate_hostname(hostname),
        "username": validate_username(username),
        "password": validate_password(password, confirm),
        "timezone": validate_timezone(timezone),
    }
