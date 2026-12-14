"""Secret-redacting logging utilities for Cadence (zero GTK/Adw imports)."""

from __future__ import annotations

import logging
import re
import threading

_SECRET_LOCK = threading.Lock()
_REGISTERED_SECRETS: set[str] = set()

_HEADER_PATTERNS = (
    re.compile(r"SAPISIDHASH\s+[^\s,;'\")\]>]+"),
    re.compile(r"(?i)(Cookie\s*:\s*)[^\r\n]+"),
    re.compile(r"(?i)(Authorization\s*:\s*)[^\r\n]+"),
    re.compile(r"(?i)\b(Token\s+)[^\s,;'\")\r\n]+"),
    re.compile(r"(?i)\b(Bearer\s+)[^\s,;'\")\r\n]+"),
)

_COOKIE_KV_PATTERN = re.compile(
    r"\b(SAPISID|__Secure-3PAPISID|__Secure-1PAPISID|__Secure-3PSID|__Secure-1PSID|SID|HSID|SSID|APISID|LOGIN_INFO)(=|%3D)([^;\s\r\n&\"']+)",
    re.IGNORECASE,
)


def register_secret_for_redaction(secret: str) -> None:
    """Register a runtime secret string (>= 6 chars) so it is masked in logs."""
    if not isinstance(secret, str):
        return
    cleaned = secret.strip()
    if len(cleaned) < 6:
        return
    with _SECRET_LOCK:
        _REGISTERED_SECRETS.add(cleaned)


def redact_secrets(text: str) -> str:
    """Mask authentication headers, cookies, tokens, and registered secrets."""
    if not text:
        return text

    redacted = text
    with _SECRET_LOCK:
        secrets_snapshot = sorted(_REGISTERED_SECRETS, key=len, reverse=True)

    for secret in secrets_snapshot:
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")

    redacted = _HEADER_PATTERNS[0].sub("SAPISIDHASH [REDACTED]", redacted)
    for pattern in _HEADER_PATTERNS[1:]:
        redacted = pattern.sub(r"\1[REDACTED]", redacted)
    redacted = _COOKIE_KV_PATTERN.sub(r"\1\2[REDACTED]", redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Logging filter that formats and redacts secrets before formatter runs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted_msg = record.getMessage()
        except Exception:
            formatted_msg = str(record.msg)
        record.msg = redact_secrets(formatted_msg)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure and return the root 'cadence' logger with secret redaction."""
    logger = logging.getLogger("cadence")
    logger.setLevel(level)

    if not any(isinstance(f, SecretRedactingFilter) for f in logger.filters):
        logger.addFilter(SecretRedactingFilter())

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        handler.addFilter(SecretRedactingFilter())
        logger.addHandler(handler)
    else:
        for handler in logger.handlers:
            if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
                handler.addFilter(SecretRedactingFilter())

    return logger
