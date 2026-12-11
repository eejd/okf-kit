"""PR #27 review fixes: non-string status, unreadable subtrees, web/CLI/sync availability, legacy contract."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from okf_kit.cli import main
from okf_kit.core.availability import BundleUnavailableError
from okf_kit.core.search import build_index, search_page
from okf_kit.mcp import BundleRegistry, tool_search, tool_sync_status, tool_validate
from okf_kit.web.server import route

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _clock() -> dt.datetime:
    return NOW


def _skip_if_root() -> None:
    if os.geteuid() == 0:
        pytest.skip("chmod 000 does not restrict root")


def test_list_valued_status_is_invalid_not_a_crash(tmp_path: Path):
    (tmp_path / "odd.md").write_text("---\nstatus: [x]\n---\nalpha body\n", encoding="utf-8")
    reg = BundleRegistry({"kb": tmp_path})
    page = tool_search(reg, "kb", "alpha", include_history=True, clock=_clock)
    (hit,) = [r for r in page["results"] if r["cid"] == "odd"]
    assert hit["currency"]["state"] == "invalid"


def test_unreadable_subdirectory_is_unavailable_not_a_smaller_bundle(tmp_path: Path):
    _skip_if_root()
    (tmp_path / "a.md").write_text("---\ntitle: A\n---\nalpha\n", encoding="utf-8")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "hidden.md").write_text("---\ntitle: H\n---\nalpha\n", encoding="utf-8")
    locked.chmod(0)
    try:
        with pytest.raises(BundleUnavailableError, match="unreadable subdirectory"):
            tool_validate(BundleRegistry({"kb": tmp_path}), "kb")
    finally:
        locked.chmod(0o755)


def test_web_api_on_unavailable_bundle_is_an_error_not_an_empty_success(tmp_path: Path):
    resp = route("GET", "/api/index", tmp_path / "nope")
    assert resp.status == 503
    assert "is unavailable" in json.loads(resp.body)["error"]


def test_sync_status_errors_for_unavailable_member(tmp_path: Path):
    reg = BundleRegistry({"gone": tmp_path / "nope"})
    with pytest.raises(BundleUnavailableError, match="bundle 'gone' is unavailable: path does not exist"):
        tool_sync_status(reg, None, "gone")  # type: ignore[arg-type]


def test_cli_index_regen_on_missing_path_exits_2(tmp_path: Path, capsys):
    rc = main(["index", "regen", str(tmp_path / "nope")])
    assert rc == 2
    assert "is unavailable: path does not exist" in capsys.readouterr().err


def test_legacy_response_is_the_pre_change_unfiltered_list(tmp_path: Path):
    (tmp_path / "live.md").write_text("---\nstatus: stable\n---\nalpha body\n", encoding="utf-8")
    (tmp_path / "old.md").write_text("---\nstatus: deprecated\n---\nalpha body\n", encoding="utf-8")
    reg = BundleRegistry({"kb": tmp_path})
    rows = tool_search(reg, "kb", "alpha", response_version="legacy", clock=_clock)
    expected_cids = [h.cid for h in search_page(build_index(tmp_path), "alpha")[0]]
    assert [r["cid"] for r in rows] == expected_cids
    assert {"old", "live"} <= {r["cid"] for r in rows}
    assert all(set(r) == {"cid", "title", "type", "snippet", "score"} for r in rows)


def test_stale_cursor_reports_restart_message(tmp_path: Path):
    (tmp_path / "one.md").write_text("---\nstatus: stable\n---\nalpha body\n", encoding="utf-8")
    (tmp_path / "two.md").write_text("---\nstatus: stable\n---\nalpha body\n", encoding="utf-8")
    reg = BundleRegistry({"kb": tmp_path})
    first = tool_search(reg, "kb", "alpha", limit=1, clock=_clock)
    assert first["next_cursor"] is not None
    (tmp_path / "three.md").write_text("---\nstatus: stable\n---\nalpha body\n", encoding="utf-8")
    with pytest.raises(ValueError, match="search cursor no longer matches") as exc:
        tool_search(reg, "kb", "alpha", limit=1, cursor=first["next_cursor"], clock=_clock)
    assert "restart the search" in str(exc.value)


def _bundle_with_locked_subdir(base: Path, name: str) -> Path:
    root = base / name
    root.mkdir()
    (root / "a.md").write_text("---\ntitle: A\n---\nalpha\n", encoding="utf-8")
    locked = root / "locked"
    locked.mkdir()
    (locked / "hidden.md").write_text("---\ntitle: H\n---\nalpha\n", encoding="utf-8")
    locked.chmod(0)
    return root


def test_graph_links_sibling_unreadable_subtree_is_reported_not_raised(tmp_path: Path):
    _skip_if_root()
    from okf_kit.mcp import tool_graph_links

    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "a.md").write_text("---\ntitle: A\n---\nalpha\n", encoding="utf-8")
    sib = _bundle_with_locked_subdir(tmp_path, "sib")
    try:
        result = tool_graph_links(BundleRegistry({"kb": kb, "sib": sib}), "kb", "a")
    finally:
        (sib / "locked").chmod(0o755)
    assert result["incomplete"] is True
    assert result["unavailable_members"] == [
        {"bundle": "sib", "reason": "unreadable subdirectory"}
    ]


def test_graph_links_requested_bundle_unreadable_subtree_raises(tmp_path: Path):
    _skip_if_root()
    from okf_kit.mcp import tool_graph_links

    kb = _bundle_with_locked_subdir(tmp_path, "kb")
    try:
        with pytest.raises(BundleUnavailableError, match="unreadable subdirectory"):
            tool_graph_links(BundleRegistry({"kb": kb}), "kb", "a")
    finally:
        (kb / "locked").chmod(0o755)


def test_resources_list_skips_sibling_with_unreadable_subtree(tmp_path: Path, caplog):
    _skip_if_root()
    import asyncio
    import logging

    from okf_kit.mcp import make_server

    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "good.md").write_text("---\ntitle: G\n---\nbody\n", encoding="utf-8")
    sib = _bundle_with_locked_subdir(tmp_path, "sib")
    try:
        server = make_server([("kb", kb), ("sib", sib)])
        with caplog.at_level(logging.WARNING, logger="okf_kit.mcp"):
            resources = asyncio.run(server.list_resources())
    finally:
        (sib / "locked").chmod(0o755)
    uris = {str(r.uri) for r in resources}
    assert "okf://kb/concepts/good.md" in uris
    assert not any(uri.startswith("okf://sib/") for uri in uris)
    assert any("sib" in rec.getMessage() for rec in caplog.records)


def test_web_api_unreadable_subtree_returns_503_json(tmp_path: Path):
    _skip_if_root()
    root = _bundle_with_locked_subdir(tmp_path, "kb")
    try:
        resp = route("GET", "/api/validate", root)
    finally:
        (root / "locked").chmod(0o755)
    assert resp.status == 503
    assert "unreadable subdirectory" in json.loads(resp.body)["error"]


def _bundle_with_locked_file(base: Path, name: str) -> Path:
    root = base / name
    root.mkdir()
    (root / "a.md").write_text("---\ntitle: A\n---\nalpha\n", encoding="utf-8")
    locked = root / "b.md"
    locked.write_text("---\ntitle: B\n---\nbeta\n", encoding="utf-8")
    locked.chmod(0)
    return root


def test_parse_concept_unreadable_file_is_unavailable_not_permission_error(tmp_path: Path):
    _skip_if_root()
    from okf_kit.core.parse import parse_concept

    root = _bundle_with_locked_file(tmp_path, "kb")
    try:
        with pytest.raises(BundleUnavailableError, match="unreadable file"):
            parse_concept(root / "b.md", root)
    finally:
        (root / "b.md").chmod(0o644)


def test_graph_links_sibling_unreadable_file_is_reported_not_raised(tmp_path: Path):
    _skip_if_root()
    from okf_kit.mcp import tool_graph_links

    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "a.md").write_text("---\ntitle: A\n---\nalpha\n", encoding="utf-8")
    sib = _bundle_with_locked_file(tmp_path, "sib")
    try:
        result = tool_graph_links(BundleRegistry({"kb": kb, "sib": sib}), "kb", "a")
    finally:
        (sib / "b.md").chmod(0o644)
    assert result["incomplete"] is True
    assert result["unavailable_members"] == [{"bundle": "sib", "reason": "unreadable file"}]


def test_graph_links_requested_bundle_unreadable_file_raises(tmp_path: Path):
    _skip_if_root()
    from okf_kit.mcp import tool_graph_links

    kb = _bundle_with_locked_file(tmp_path, "kb")
    try:
        with pytest.raises(BundleUnavailableError, match="unreadable file"):
            tool_graph_links(BundleRegistry({"kb": kb}), "kb", "a")
    finally:
        (kb / "b.md").chmod(0o644)


def test_resources_list_skips_sibling_with_unreadable_file(tmp_path: Path, caplog):
    _skip_if_root()
    import asyncio
    import logging

    from okf_kit.mcp import make_server

    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "good.md").write_text("---\ntitle: G\n---\nbody\n", encoding="utf-8")
    sib = _bundle_with_locked_file(tmp_path, "sib")
    try:
        server = make_server([("kb", kb), ("sib", sib)])
        with caplog.at_level(logging.WARNING, logger="okf_kit.mcp"):
            resources = asyncio.run(server.list_resources())
    finally:
        (sib / "b.md").chmod(0o644)
    uris = {str(r.uri) for r in resources}
    assert "okf://kb/concepts/good.md" in uris
    assert not any(uri.startswith("okf://sib/") for uri in uris)
    assert any("sib" in rec.getMessage() for rec in caplog.records)


def test_web_api_unreadable_file_returns_503_json(tmp_path: Path):
    _skip_if_root()
    root = _bundle_with_locked_file(tmp_path, "kb")
    try:
        resp = route("GET", "/api/validate", root)
    finally:
        (root / "b.md").chmod(0o644)
    assert resp.status == 503
    assert "unreadable file" in json.loads(resp.body)["error"]
