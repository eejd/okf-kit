"""Lifecycle currency of a concept, from its frontmatter.

Port of the reference evaluator ``evaluate``/``parse_time``/``Facets`` in
``eval/knowledge-store/probes/currency_rules.py`` of the spec-receipt tree
(KS-CURRENCY-001..008, see docs/knowledge/specs/knowledge-currency.md there).
The ecosystem probes are not imported; the rules are restated here so okf-kit
stays self-contained. ``now`` is always an explicit parameter so evaluation is
deterministic.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

UTC = dt.timezone.utc
DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STANDARD_STATUSES = frozenset({"draft", "stable", "deprecated"})


class TimeError(ValueError):
    """A lifecycle time value is malformed (KS-CURRENCY-001)."""


def utc_now() -> dt.datetime:
    return dt.datetime.now(UTC)


def parse_time(value: Any) -> dt.datetime:
    """KS-CURRENCY-001. Aware UTC datetime, or TimeError. Offsetless datetimes are rejected."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            raise TimeError("offsetless date-time")
        return value.astimezone(UTC)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str):
        if DATE_ONLY.match(value):
            try:
                d = dt.date.fromisoformat(value)
            except ValueError as exc:
                raise TimeError(str(exc)) from exc
            return dt.datetime(d.year, d.month, d.day, tzinfo=UTC)
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise TimeError(f"unparseable {value!r}") from exc
        if parsed.tzinfo is None:
            raise TimeError("offsetless date-time")
        return parsed.astimezone(UTC)
    raise TimeError(f"unsupported timestamp value {value!r}")


@dataclass(frozen=True)
class Facets:
    state: str  # current | in-progress | historical | superseded | withdrawn | expired | invalid
    reason: str | None
    expired: bool  # independent flag: a reached deadline, even when another state wins
    has_successor: bool  # independent flag: superseded_by present, even when another state wins
    deadline: dt.datetime | None = None  # earliest reached deadline, if any

    @property
    def is_current(self) -> bool:
        return self.state == "current"

    def as_currency(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "expired": self.expired,
            "has_successor": self.has_successor,
        }


def _applicability(meta: Mapping[str, Any]) -> set[str]:
    value = meta.get("x-hive-applicability")
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {str(v) for v in value}
    return set()


def evaluate(meta: Mapping[str, Any], now: dt.datetime) -> Facets:
    """Primary state plus independent flags (KS-CURRENCY-002/003/004).

    `expired` and `deadline` are independent of the primary state: a reached
    stale_after or valid_until is reported even when draft or historical wins.
    """
    try:
        valid_from = parse_time(meta["x-hive-valid-from"]) if "x-hive-valid-from" in meta else None
        valid_until = parse_time(meta["x-hive-valid-until"]) if "x-hive-valid-until" in meta else None
        stale_after = parse_time(meta["stale_after"]) if meta.get("stale_after") is not None else None
    except TimeError as exc:
        return Facets("invalid", f"malformed-time: {exc}", False, "superseded_by" in meta)
    has_successor = bool(meta.get("superseded_by"))
    reached = [d for d in (stale_after, valid_until) if d is not None and now >= d]
    deadline = min(reached) if reached else None
    expired = deadline is not None
    status = meta.get("status")
    applicability = _applicability(meta)

    if status is not None and (not isinstance(status, str) or status not in STANDARD_STATUSES):
        # A nonstandard primary status (e.g. a literal `withdrawn`) is not repaired.
        return Facets("invalid", f"nonstandard-status: {status!r}", expired, has_successor, deadline)
    if status == "draft":
        return Facets("in-progress", "draft", expired, has_successor, deadline)
    if valid_from is not None and now < valid_from:
        return Facets("in-progress", "not-yet-valid", expired, has_successor, deadline)
    if "historical" in applicability:
        return Facets("historical", "historical-applicability", expired, has_successor, deadline)
    if status == "deprecated":
        if has_successor:
            return Facets("superseded", "deprecated-with-successor", expired, True, deadline)
        return Facets("withdrawn", "deprecated-without-successor", expired, False, deadline)
    if expired:
        return Facets("expired", "deadline-reached", True, has_successor, deadline)
    return Facets("current", None, False, has_successor, None)
