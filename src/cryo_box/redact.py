"""Secret redaction for diagnostic text.

7z receives the passphrase through stdin, but older logs, shell snippets and
third-party tools may still put ``-p<secret>`` on a command line. Python's
``subprocess.TimeoutExpired`` stringifies that command line, so any exception
text that reaches state.db, JSONL logs or CI output must be scrubbed first.
"""

from __future__ import annotations

import re

_ARG_PATTERN = re.compile(r"""(?i)(['"])-p[^'"]*\1|-p\S+""")
_VALUE_PATTERN = re.compile(
    r"(?i)\b(passphrase|password|secret|token|access_key|secret_key)"
    r"(\s*[=:]\s*)(.+)$",
    re.MULTILINE,
)
_URL_USERINFO_PATTERN = re.compile(r"(?i)\b(https?://)([^/\s:@]+):([^@\s/]+)@")
_AUTHORIZATION_PATTERN = re.compile(
    r"(?i)\b(authorization|bearer)(\s*[:=]?\s*)(.+)$",
    re.MULTILINE,
)


def redact(text: str) -> str:
    """Return text with command-line and key/value secrets replaced by ``***``."""

    def _replace_argv(match: re.Match[str]) -> str:
        quote = match.group(1)
        if quote:
            return f"{quote}-p***{quote}"
        return "-p***"

    cleaned = _ARG_PATTERN.sub(_replace_argv, text)
    cleaned = _URL_USERINFO_PATTERN.sub(r"\1***:***@", cleaned)
    cleaned = _AUTHORIZATION_PATTERN.sub(r"\1\2***", cleaned)
    return _VALUE_PATTERN.sub(r"\1\2***", cleaned)
