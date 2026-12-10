"""Credential and identity scrubbing for text that leaves a tool: what the model reads, the audit log, transcripts and reports.

One pure function, ``scrub``. It replaces secret shapes and the agent's own secret values
with ``[redacted]``, and hashes the name in sshd's "invalid user" lines, which anyone who
can reach a node's SSH port writes into its journal (prompt injection, or a password typed
at the username prompt).
"""

import hashlib
import re

from agent.config.settings import settings

REDACTED = "[redacted]"

# (pattern, replacement); applied in order, after the settings' own secret values.
_SHAPES = (
    # A truncated block (no END line) is removed up to the next quote, so JSON stays valid.
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[^\"']*)", re.DOTALL), REDACTED),
    (re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]+"), rf"\1{REDACTED}"),
    (re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+"), REDACTED),  # JWT
    (re.compile(r"\b[\w-]{23,28}\.[\w-]{6,7}\.[\w-]{27,}"), REDACTED),  # Discord bot token
    (re.compile(r"\bsk-[\w-]{16,}"), REDACTED),  # OpenAI-style key
    (re.compile(r"\bAIza[\w-]{35}"), REDACTED),  # Google API key
    # Not a systemd template unit such as user@1000.service or getty@tty1.service.
    (re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.(?!(?:service|socket|scope|timer|target|mount|slice|path|device|swap)\b)[A-Za-z]{2,}\b"), "[email]"),
)

# `password=`, `token: "..."`, `"secret": "..."`: a quoted value is redacted to its closing quote
# (the quotes kept, so JSON stays valid), an unquoted one to the next space or separator.
# The optional backslashes: the same pair inside a JSON string, its quotes escaped.
_PAIR = re.compile(
    r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key)\\?['\"]?\s*[=:]\s*)"
    r"(\\?\"(?:[^\"\\\n]|\\[^\"\n])*\\?\"|'[^'\n]*'|(?!(?:null|true|false)\b)[^\s'\",;&}\\]+)"
)


def _redact_pair(m: re.Match) -> str:
    quote = re.match(r"\\?[\"']", m[2])
    return m[1] + (quote[0] + REDACTED + quote[0] if quote else REDACTED)


# Text an SSH client chooses and sshd logs: a disconnect reason, a protocol banner. Hashed to the end of the line.
_CLIENT_TEXT = re.compile(
    r"(?m)(Received disconnect from [0-9A-Fa-f.:]+ port \d+:\d+: |client sent invalid protocol identifier "
    r"|Bad protocol version identification )(?!unknown#[0-9a-f]{6}\b)(.*?)( \[preauth\])?$"
)
# A username sshd calls invalid (PAM: illegal). It runs to the last " <addr> port <n>" on its
# line, so a name that fakes an address is still hashed whole, and never past the line's end.
# A name already hashed is left alone.
_INVALID_USER = re.compile(
    r"(?im)(\b(?:invalid|illegal) user )(?!unknown#[0-9a-f]{6}\b)(.*)( (?:from )?[0-9A-Fa-f.:]+ port \d+| from [0-9A-Fa-f.:]+$)"
)

_SECRET_SUFFIXES = ("token", "key", "password", "secret")


def hash_user(name: str) -> str:
    """A stable stand-in for a name nobody should read: ``unknown#<6 hex of sha256>``."""
    return "unknown#" + hashlib.sha256(name.encode()).hexdigest()[:6]


def _own_secrets() -> list[str]:
    # NODE_SSH_KEY ends in "key" but holds a file path, not a secret.
    names = (f for f in type(settings).model_fields if f.endswith(_SECRET_SUFFIXES) and f != "node_ssh_key")
    values = (getattr(settings, f) for f in names)
    # ponytail: under 8 characters is not worth hiding, and would blank common words.
    return sorted({v for v in values if isinstance(v, str) and len(v) >= 8}, key=len, reverse=True)


def _hash_invalid(m: re.Match) -> str:
    name, tail = m[2], m[3]
    if name.endswith(" from") and not tail.startswith(" from"):  # "user bob from 1.2.3.4": the name is bob
        name, tail = name[:-5], " from" + tail
    return m[1] + hash_user(name) + tail


def scrub(value):
    """``value`` with secrets and invalid SSH usernames replaced; dicts and lists are scrubbed item by item."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if not isinstance(value, str):
        return value
    for secret in _own_secrets():
        value = value.replace(secret, REDACTED)
    for pattern, replacement in _SHAPES:
        value = pattern.sub(replacement, value)
    value = _PAIR.sub(_redact_pair, value)  # after the shapes: `token: Bearer x` loses both words
    value = _CLIENT_TEXT.sub(lambda m: m[1] + hash_user(m[2]) + (m[3] or ""), value)
    return _INVALID_USER.sub(_hash_invalid, value)
