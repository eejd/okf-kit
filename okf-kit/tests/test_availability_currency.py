"""Unavailable-member errors, empty-bundle success, and currency-aware search."""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path

import pytest

from okf_kit.cli import main
from okf_kit.core.availability import BundleUnavailableError
from okf_kit.mcp import BundleRegistry, tool_list_bundles, tool_search

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _clock() -> dt.datetime:
    return NOW


def _concept(root: Path, cid: str, front: str) -> None:
    path = root / f"{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{front}---\nalpha body\n", encoding="utf-8")


def _currency_bundle(tmp_path: Path) -> Path:
    """Three current concepts and two non-current concepts, all matching 'alpha'."""
    root = tmp_path / "kb"
    root.mkdir()
    (root / "index.md").write_text("---\nokf_version: '0.3'\n---\n# Root\n", encoding="utf-8")
    for cid in ("cur1", "cur2", "cur3"):
        _concept(root, cid, f"type: Table\ntitle: Alpha {cid}\ndescription: d\n")
    _concept(root, "old", "type: Table\ntitle: Alpha old\ndescription: d\n"
             "status: deprecated\nsuperseded_by: cur1\n")
    _concept(root, "hist", "type: Table\ntitle: Alpha hist\ndescription: d\n"
             "x-hive-applicability: historical\n")
    return root


# --- Defect A: unavailable members -------------------------------------------

def test_missing_member_is_unavailable_at_use_time_not_empty_success(tmp_path: Path):
    reg = BundleRegistry({"missing": tmp_path / "nope"})
    with pytest.raises(BundleUnavailableError, match="bundle 'missing' is unavailable: path does not exist"):
        tool_search(reg, "missing", "alpha")


def test_file_member_is_unavailable_as_not_a_directory(tmp_path: Path):
    stub = tmp_path / "a-file"
    stub.write_text("x", encoding="utf-8")
    reg = BundleRegistry({"file": stub})
    with pytest.raises(BundleUnavailableError, match="not a directory"):
        reg.get("file")


def test_member_unmounted_after_registration_errors_at_get_time(tmp_path: Path):
    root = _currency_bundle(tmp_path)
    reg = BundleRegistry({"kb": root})
    assert tool_search(reg, "kb", "alpha")["total"] == 3
    shutil.rmtree(root)
    with pytest.raises(BundleUnavailableError, match="path does not exist"):
        tool_search(reg, "kb", "alpha")


def test_existing_empty_bundle_is_a_legitimate_empty_success(tmp_path: Path):
    root = tmp_path / "empty"
    root.mkdir()
    reg = BundleRegistry({"empty": root})
    page = tool_search(reg, "empty", "alpha")
    assert page["results"] == []
    assert page["total"] == 0
    assert page["non_current_hidden"] == 0


def test_list_bundles_reports_unavailable_member_with_reason(tmp_path: Path):
    reg = BundleRegistry({"missing": tmp_path / "nope"})
    listed = tool_list_bundles(reg)
    assert listed == [
        {
            "bundle": "missing",
            "path": str(tmp_path / "nope"),
            "available": False,
            "reason": "path does not exist",
        }
    ]


def test_cli_search_on_missing_path_exits_2_with_message(tmp_path: Path, capsys):
    rc = main(["search", str(tmp_path / "nope"), "alpha"])
    assert rc == 2
    assert "is unavailable: path does not exist" in capsys.readouterr().err


# --- Defect B: currency-aware search -----------------------------------------

def test_default_search_hides_non_current_and_counts_them(tmp_path: Path):
    reg = BundleRegistry({"kb": _currency_bundle(tmp_path)})
    page = tool_search(reg, "kb", "alpha", clock=_clock)
    assert sorted(r["cid"] for r in page["results"]) == ["cur1", "cur2", "cur3"]
    assert page["total"] == 3
    assert page["non_current_hidden"] == 2


def test_include_history_returns_all_hits_with_states(tmp_path: Path):
    reg = BundleRegistry({"kb": _currency_bundle(tmp_path)})
    page = tool_search(reg, "kb", "alpha", include_history=True, clock=_clock)
    by_cid = {r["cid"]: r for r in page["results"]}
    assert set(by_cid) == {"cur1", "cur2", "cur3", "old", "hist"}
    assert page["total"] == 5
    assert page["non_current_hidden"] == 0
    assert by_cid["old"]["currency"] == {
        "state": "superseded",
        "reason": "deprecated-with-successor",
        "expired": False,
        "has_successor": True,
    }
    assert by_cid["hist"]["currency"]["state"] == "historical"
    assert by_cid["cur1"]["currency"]["state"] == "current"


def test_cursor_paging_counts_only_visible_set(tmp_path: Path):
    reg = BundleRegistry({"kb": _currency_bundle(tmp_path)})
    first = tool_search(reg, "kb", "alpha", limit=2, clock=_clock)
    assert first["total"] == 3
    assert len(first["results"]) == 2
    assert first["next_cursor"] is not None
    second = tool_search(reg, "kb", "alpha", limit=2, cursor=first["next_cursor"], clock=_clock)
    seen = [r["cid"] for r in first["results"]] + [r["cid"] for r in second["results"]]
    assert sorted(seen) == ["cur1", "cur2", "cur3"]
    assert second["total"] == 3
    assert second["next_cursor"] is None


def test_cursor_from_default_view_is_rejected_in_history_view(tmp_path: Path):
    reg = BundleRegistry({"kb": _currency_bundle(tmp_path)})
    first = tool_search(reg, "kb", "alpha", limit=2, clock=_clock)
    with pytest.raises(ValueError, match="does not match"):
        tool_search(
            reg, "kb", "alpha", limit=2, cursor=first["next_cursor"],
            include_history=True, clock=_clock,
        )


def test_legacy_response_is_filtered_list_with_currency_and_no_counters(tmp_path: Path):
    reg = BundleRegistry({"kb": _currency_bundle(tmp_path)})
    rows = tool_search(reg, "kb", "alpha", response_version="legacy", clock=_clock)
    assert isinstance(rows, list)
    assert sorted(r["cid"] for r in rows) == ["cur1", "cur2", "cur3"]
    assert all(r["currency"]["state"] == "current" for r in rows)
    assert not any("non_current_hidden" in r for r in rows)


def test_cli_json_reports_non_current_hidden(tmp_path: Path, capsys):
    root = _currency_bundle(tmp_path)
    assert main(["search", str(root), "alpha", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["non_current_hidden"] == 2
    assert payload["total"] == 3


def test_cli_include_history_flag_returns_all(tmp_path: Path, capsys):
    root = _currency_bundle(tmp_path)
    assert main(["search", str(root), "alpha", "--json", "--include-history"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 5
    assert payload["non_current_hidden"] == 0


# --- Unavailable members in graph_links and resources/list -------------------

def test_graph_links_complete_scan_reports_not_incomplete(tmp_path: Path):
    from okf_kit.mcp import tool_graph_links

    root = _currency_bundle(tmp_path)
    reg = BundleRegistry({"kb": root})
    result = tool_graph_links(reg, "kb", "cur1")
    assert result["incomplete"] is False
    assert result["unavailable_members"] == []


def test_graph_links_skips_unavailable_scanned_member_and_reports_it(tmp_path: Path):
    from okf_kit.mcp import tool_graph_links

    root = _currency_bundle(tmp_path)
    reg = BundleRegistry({"kb": root, "gone": tmp_path / "nope"})
    result = tool_graph_links(reg, "kb", "cur1")
    assert result["incomplete"] is True
    assert result["unavailable_members"] == [
        {"bundle": "gone", "reason": "path does not exist"}
    ]


def test_graph_links_requested_bundle_unavailable_raises(tmp_path: Path):
    from okf_kit.mcp import tool_graph_links

    reg = BundleRegistry({"gone": tmp_path / "nope", "kb": _currency_bundle(tmp_path)})
    with pytest.raises(BundleUnavailableError, match="bundle 'gone' is unavailable"):
        tool_graph_links(reg, "gone", "cur1")


def test_resources_list_skips_unavailable_member_and_keeps_others(tmp_path: Path, caplog):
    import asyncio
    import logging

    from okf_kit.mcp import make_server

    root = _currency_bundle(tmp_path)
    server = make_server([("kb", root), ("gone", tmp_path / "nope")])
    with caplog.at_level(logging.WARNING, logger="okf_kit.mcp"):
        resources = asyncio.run(server.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "okf://kb/concepts/cur1.md" in uris
    assert not any(uri.startswith("okf://gone/") for uri in uris)
    assert any("gone" in rec.getMessage() for rec in caplog.records)
