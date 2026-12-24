"""Known secret values: removed from text sent to Sazed, and refused in a job's files."""

from .config import CLAUDE_TOKEN, WORKER_KEY

extra_secrets: set[str] = set()  # per-job values to scrub too (e.g. a clone token)


def _known() -> list[str]:
    return [s for s in (WORKER_KEY, CLAUDE_TOKEN, *extra_secrets) if len(s) >= 12]


def scrub(text: str) -> str:
    """Remove known secret values from anything leaving this process."""
    for secret in _known():
        text = text.replace(secret, "[redacted]")
    return text


def holds_secret(data: bytes) -> bool:
    """Whether a file's bytes contain a known secret, which base64 would hide from `scrub`."""
    return any(secret.encode() in data for secret in _known())
