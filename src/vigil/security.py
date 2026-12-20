"""Webhook signature checks and secret redaction.

Redaction matters because tool output (logs, config files) is sent to an external LLM. Anything that
looks like a credential is masked before it leaves the process.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)(\"?(?:password|passwd|secret|api[_-]?key|token)\"?\s*[:=]\s*)\"?[^\s\",]{6,}\"?"), r"\1[REDACTED]"),
    (re.compile(r"(://[^:/\s]+:)[^@/\s]{3,}(@)"), r"\1[REDACTED]\2"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def verify_hmac_sha256(secret: str, body: bytes, signature: str | None, prefix: str = "") -> bool:
    """Constant-time check of a hex HMAC-SHA256 signature, optionally prefixed (e.g. 'sha256=')."""
    if not signature:
        return False
    if prefix and signature.startswith(prefix):
        signature = signature[len(prefix):]
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def verify_slack_signature(
    signing_secret: str, timestamp: str | None, body: bytes, signature: str | None, max_age: int = 300
) -> bool:
    """Slack signs 'v0:{timestamp}:{body}'. Old timestamps are rejected to stop replay attacks."""
    if not timestamp or not signature:
        return False
    try:
        if abs(time.time() - int(timestamp)) > max_age:
            return False
    except ValueError:
        return False
    base = f"v0:{timestamp}:".encode() + body
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def token_matches(expected: str | None, provided: str | None) -> bool:
    if not expected:
        return True  # no token configured: open (fine for local demos, not for production)
    return bool(provided) and hmac.compare_digest(expected, provided)
