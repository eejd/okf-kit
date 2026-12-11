"""Vectors ported from the reference currency evaluator (KS-CURRENCY-001..008)."""

from __future__ import annotations

import datetime as dt

import pytest

from okf_kit.core.currency import TimeError, evaluate, parse_time

UTC = dt.timezone.utc
NOON = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _at(second_offset: int) -> dt.datetime:
    return NOON + dt.timedelta(seconds=second_offset)


def test_date_only_deadline_is_expired_at_exact_midnight():
    meta = {"stale_after": "2026-12-06"}
    midnight = dt.datetime(2026, 12, 6, tzinfo=UTC)
    assert evaluate(meta, midnight).expired is True
    assert evaluate(meta, midnight - dt.timedelta(seconds=1)).expired is False


def test_valid_until_boundary_is_inclusive_by_one_second():
    meta = {"x-hive-valid-until": "2026-12-06T12:00:00Z"}
    assert evaluate(meta, _at(-1)).state == "current"
    facets = evaluate(meta, _at(0))
    assert facets.state == "expired"
    assert facets.expired is True
    assert facets.deadline == NOON


def test_offsetless_datetime_is_rejected_as_invalid():
    facets = evaluate({"stale_after": "2026-12-06T12:00:00"}, _at(0))
    assert facets.state == "invalid"
    assert facets.reason.startswith("malformed-time")
    assert facets.expired is False


def test_offsetless_datetime_object_is_rejected():
    with pytest.raises(TimeError):
        parse_time(dt.datetime(2026, 12, 6, 12))


def test_malformed_time_keeps_successor_flag():
    facets = evaluate({"x-hive-valid-from": "not-a-time", "superseded_by": "x"}, _at(0))
    assert facets.state == "invalid"
    assert facets.has_successor is True


def test_draft_with_reached_deadline_keeps_expired_flag():
    facets = evaluate({"status": "draft", "x-hive-valid-until": "2026-12-01"}, _at(0))
    assert facets.state == "in-progress"
    assert facets.reason == "draft"
    assert facets.expired is True


def test_historical_applicability_wins_over_current_status():
    facets = evaluate({"x-hive-applicability": ["historical"]}, _at(0))
    assert facets.state == "historical"
    assert facets.reason == "historical-applicability"


def test_deprecated_with_successor_is_superseded():
    facets = evaluate({"status": "deprecated", "superseded_by": "new"}, _at(0))
    assert facets.state == "superseded"
    assert facets.has_successor is True


def test_deprecated_without_successor_is_withdrawn():
    facets = evaluate({"status": "deprecated"}, _at(0))
    assert facets.state == "withdrawn"
    assert facets.has_successor is False


def test_nonstandard_status_is_invalid_and_not_repaired():
    facets = evaluate({"status": "withdrawn"}, _at(0))
    assert facets.state == "invalid"
    assert facets.reason.startswith("nonstandard-status")


def test_concept_without_currency_fields_is_current():
    facets = evaluate({"title": "plain"}, _at(0))
    assert facets.is_current
    assert facets.as_currency() == {
        "state": "current", "reason": None, "expired": False, "has_successor": False,
    }


def test_future_valid_from_is_not_yet_valid():
    facets = evaluate({"x-hive-valid-from": "2027-01-01"}, _at(0))
    assert facets.state == "in-progress"
    assert facets.reason == "not-yet-valid"


def test_expired_current_reports_deadline_reached():
    facets = evaluate({"stale_after": "2026-06-01"}, _at(0))
    assert facets.state == "expired"
    assert facets.reason == "deadline-reached"
    assert facets.expired is True
