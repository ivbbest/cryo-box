"""Redaction: passphrases with spaces must not leak into diagnostics."""

from __future__ import annotations

from cryo_box.redact import redact


def test_command_line_passphrase_with_spaces_is_fully_removed() -> None:
    line = "Command '['7zz', 'a', '-pcorrect horse battery 7', 'x.7z']' timed out"

    cleaned = redact(line)

    assert "correct" not in cleaned
    assert "horse" not in cleaned
    assert "battery" not in cleaned
    assert "-p***" in cleaned


def test_key_value_secret_is_removed_to_end_of_line() -> None:
    cleaned = redact("passphrase=correct horse battery 7\nnext line\n")

    assert "correct" not in cleaned
    assert "next line" in cleaned


def test_url_userinfo_is_redacted() -> None:
    cleaned = redact("rclone failed for https://user:pass@example.test/path")

    assert "user" not in cleaned
    assert "pass" not in cleaned
    assert "https://***:***@example.test/path" in cleaned


def test_authorization_header_is_redacted() -> None:
    cleaned = redact("Authorization: Bearer abc123")

    assert "abc123" not in cleaned
    assert "Authorization: ***" in cleaned
