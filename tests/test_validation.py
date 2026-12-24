import pytest

from src.core.validation import (
    ValidationError,
    validate_hostname,
    validate_password,
    validate_settings,
    validate_timezone,
    validate_username,
)


@pytest.mark.parametrize("name", ["linux", "my-pc", "host1.example", "a" * 63])
def test_valid_hostnames(name):
    assert validate_hostname(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "-bad", "bad-", "my_host", "has space", "a" * 64, "host..name", "semi;colon", "$(evil)"],
)
def test_invalid_hostnames(name):
    with pytest.raises(ValidationError):
        validate_hostname(name)


@pytest.mark.parametrize("name", ["user", "alice_1", "_svc", "bob-smith"])
def test_valid_usernames(name):
    assert validate_username(name) == name


@pytest.mark.parametrize("name", ["", "Root", "root", "9user", "a b", "user;rm", "x" * 33, "$(id)"])
def test_invalid_usernames(name):
    with pytest.raises(ValidationError):
        validate_username(name)


def test_password_rules():
    assert validate_password("correct horse") == "correct horse"
    with pytest.raises(ValidationError):
        validate_password("")
    with pytest.raises(ValidationError):
        validate_password("short")
    with pytest.raises(ValidationError):
        validate_password("longenough", confirm="different1")
    with pytest.raises(ValidationError):
        validate_password("has\nnewline1")


@pytest.mark.parametrize("tz", ["UTC", "Europe/London", "America/New_York", "Etc/UTC"])
def test_valid_timezones(tz):
    assert validate_timezone(tz) == tz


@pytest.mark.parametrize("tz", ["", "../etc/passwd", "Europe//London", "not a tz", "/UTC", "UTC/"])
def test_invalid_timezones(tz):
    with pytest.raises(ValidationError):
        validate_timezone(tz)


def test_validate_settings_normalizes():
    out = validate_settings("My-PC", "alice", "password123", "password123", "Europe/London")
    assert out == {
        "hostname": "My-PC",
        "username": "alice",
        "password": "password123",
        "timezone": "Europe/London",
    }


def test_validate_settings_rejects_first_error():
    with pytest.raises(ValidationError):
        validate_settings("bad host", "alice", "password123", "password123", "UTC")
