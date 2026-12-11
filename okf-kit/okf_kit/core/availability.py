"""Bundle-root availability: a registered member must be a readable directory at use time."""

from __future__ import annotations

import os
from pathlib import Path


class BundleUnavailableError(ValueError):
    """A bundle root is missing, not a directory, or unreadable."""


def unavailable_reason(root: Path) -> str | None:
    """Return why ``root`` cannot serve reads, or ``None`` when it is usable."""
    if not root.exists():
        return "path does not exist"
    if not root.is_dir():
        return "not a directory"
    if not os.access(root, os.R_OK | os.X_OK):
        return "not readable"
    return None


def require_available(name: str, root: Path) -> None:
    """Raise :class:`BundleUnavailableError` if ``root`` cannot serve reads."""
    reason = unavailable_reason(root)
    if reason is not None:
        raise BundleUnavailableError(f"bundle {name!r} is unavailable: {reason}")
