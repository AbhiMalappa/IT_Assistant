"""
Privacy helpers for data sent to Splunk Agent Observability.

Incident records carry person fields (caller, opened_by, assigned_to) that
must never leave the machine. redact() strips those by key name, and also
parses/redacts any embedded JSON strings — Anthropic tool_result blocks
carry prior tool output as a JSON-encoded string inside message content, so
a plain key-based walk would miss it.
"""
import json
import re

SENSITIVE_KEYS = {"caller", "opened_by", "assigned_to"}
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MAX_LEN = 2000


def _scrub_string(value: str) -> str:
    stripped = value.strip()
    if stripped[:1] in "{[":
        try:
            parsed = json.loads(value)
            return json.dumps(redact(parsed), default=str)
        except (ValueError, TypeError):
            pass
    return EMAIL_RE.sub("[redacted-email]", value)


def redact(obj):
    """Recursively strip sensitive person fields and scrub emails."""
    if isinstance(obj, dict):
        return {
            k: ("[redacted]" if k in SENSITIVE_KEYS else redact(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    if isinstance(obj, str):
        return _scrub_string(obj)
    return obj


def truncate(text: str, max_len: int = MAX_LEN) -> str:
    if text is None:
        return text
    return text if len(text) <= max_len else text[:max_len] + "...[truncated]"


def redact_json(data, max_len: int = MAX_LEN) -> str:
    """Redact sensitive fields, then serialize to a length-capped JSON string."""
    try:
        text = json.dumps(redact(data), default=str)
    except Exception:
        text = str(data)
    return truncate(text, max_len)
