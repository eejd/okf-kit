"""Tests for okf_kit.mcp — the `okf-mcp` server: tools + okf:// resources."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from okf_kit.core.context import ConceptNotFound
from okf_kit.core.parse import parse_concept
from okf_kit.mcp import (
    BundleRegistry,
    DuplicateBundleNameError,
    _canonical_upstream_ref,
    _lane_suffix,
    _parse_bundle_arg,
    http_run_kwargs,
    make_server,
    tool_create_concept,
    tool_graph_links,
    tool_init_bundle,
    tool_list_bundles,
    tool_read_concept,
    tool_search,
    tool_validate,
)


def _bundle(tmp_path: Path) -> Path:
    (tmp_path / "index.md").write_text("---\nokf_version: '0.1'\n---\n# Root\n", encoding="utf-8")
    (tmp_path / "a.md").write_text("---\ntype: Table\ntitle: Alpha\ndescription: d\n---\nalpha\n", encoding="utf-8")
    (tmp_path / "tables").mkdir()
    (tmp_path / "tables" / "users.md").write_text(
        "---\ntype: Table\ntitle: Users\ndescription: Users table\n---\nbody\n", encoding="utf-8"
    )
    return tmp_path


def test_registry_resolves_and_raises(tmp_path: Path):
    root = _bundle(tmp_path)
    reg = BundleRegistry({"kb": root})
    assert reg.get("kb") == root.resolve()
    with pytest.raises(KeyError):
        reg.get("nope")


def test_tool_search_returns_dicts(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    page = tool_search(reg, "kb", "alpha")
    assert page["results"][0]["cid"] == "a"
    assert page["total"] == 1
    assert page["schema_version"] == "1"


def test_tool_search_legacy_response_preserves_hit_list(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    hits = tool_search(reg, "kb", "alpha", response_version="legacy")
    assert isinstance(hits, list)
    assert hits[0]["cid"] == "a"
    with pytest.raises(ValueError, match="do not accept a cursor"):
        tool_search(reg, "kb", "alpha", cursor="opaque", response_version="legacy")


def test_tool_read_concept_returns_markdown(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    assert "Alpha" in tool_read_concept(reg, "kb", "a")


def test_tool_read_concept_missing_raises(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    with pytest.raises(ConceptNotFound):
        tool_read_concept(reg, "kb", "nope")


def test_tool_validate_returns_report_dict(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    report = tool_validate(reg, "kb")
    assert report["conformant"] is True
    assert "errors" in report and "warnings" in report and "info" in report


# --- Tool-call logging (stderr, never stdout — see _log_tool_call docstring) ---


def _last_log_record(capsys: pytest.CaptureFixture) -> dict:
    captured = capsys.readouterr()
    assert captured.out == "", "tool-call logs must never write to stdout (the MCP wire)"
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert lines, "expected at least one log line on stderr"
    return json.loads(lines[-1])


def test_tool_search_logs_to_stderr_not_stdout(tmp_path: Path, capsys: pytest.CaptureFixture):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    tool_search(reg, "kb", "alpha")
    record = _last_log_record(capsys)
    assert record["tool"] == "search"
    assert record["ok"] is True
    assert record["bundle"] == "kb"
    assert record["query"] == "alpha"
    assert record["n_results"] == 1
    assert record["top_score"] > 0
    assert record["latency_ms"] >= 0
    assert "ts" in record


def test_tool_search_no_hits_logs_zero_results_and_no_top_score(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    tool_search(reg, "kb", "zzzznomatch")
    record = _last_log_record(capsys)
    assert record["n_results"] == 0
    assert "top_score" not in record  # None fields are dropped, not logged as null


def test_tool_read_concept_logs_even_on_not_found(tmp_path: Path, capsys: pytest.CaptureFixture):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    with pytest.raises(ConceptNotFound):
        tool_read_concept(reg, "kb", "nope")
    record = _last_log_record(capsys)
    assert record["tool"] == "read_concept"
    assert record["ok"] is False
    assert record["concept_id"] == "nope"


def test_tool_validate_logs_finding_counts(tmp_path: Path, capsys: pytest.CaptureFixture):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    tool_validate(reg, "kb")
    record = _last_log_record(capsys)
    assert record["tool"] == "validate"
    assert record["n_errors"] == 0
    assert isinstance(record["n_warnings"], int)
    assert isinstance(record["n_info"], int)


def test_tool_graph_links_logs_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    tool_graph_links(reg, "kb", "a")
    record = _last_log_record(capsys)
    assert record["tool"] == "graph_links"
    assert record["ok"] is True
    assert record["concept_id"] == "a"
    assert isinstance(record["n_edges"], int)


def test_tool_list_bundles_logs_count(tmp_path: Path, capsys: pytest.CaptureFixture):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    tool_list_bundles(reg)
    record = _last_log_record(capsys)
    assert record["tool"] == "list_bundles"
    assert record["n_bundles"] == 1


def test_make_server_stable_omits_mutating_tools(tmp_path: Path):
    server = make_server({"kb": _bundle(tmp_path)})
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert {
        "search", "read_concept", "graph_links", "validate", "list_bundles", "sync_status",
    } <= names
    assert "create_concept" not in names
    assert "init_bundle" not in names
    for tool in tools:
        assert tool.description and len(tool.description) > 30  # agent-triggerable


def test_lane_suffix_stable_names_lane_and_points_to_pr_workflow():
    suffix = _lane_suffix("stable", "disabled", None)
    assert "stable lane" in suffix
    assert "read-only" in suffix
    assert "normal PR workflow" in suffix
    assert "review-lane" not in suffix


def test_lane_suffix_draft_write_tool_names_lane_and_destination_branch():
    suffix = _lane_suffix("preview", "draft", "okf-preview-hive-okf", tool_writes=True)
    assert "preview lane" in suffix
    assert "'okf-preview-hive-okf'" in suffix
    assert "not authoritative" in suffix or "nothing written here is authoritative" in suffix


def test_lane_suffix_draft_read_only_tool_does_not_claim_it_writes():
    suffix = _lane_suffix("preview", "draft", "okf-preview-hive-okf")
    assert "preview lane" in suffix
    assert "okf-preview-hive-okf" in suffix
    assert "this tool itself is read-only" in suffix
    assert "this tool writes" not in suffix


def test_lane_suffix_draft_requires_expected_write_branch():
    with pytest.raises(ValueError):
        _lane_suffix("preview", "draft", None)


def test_lane_suffix_disabled_preview_is_not_circular():
    suffix = _lane_suffix("preview", "disabled", None)
    assert "preview lane" in suffix
    # Would be circular if phrased as "use this bundle's review-lane MCP
    # endpoint instead" — the caller IS already on the preview lane.
    assert "use this bundle's review-lane MCP endpoint" not in suffix
    assert "not currently accepting" in suffix


def test_make_server_stable_tool_descriptions_self_describe_lane(tmp_path: Path):
    server = make_server({"kb": _bundle(tmp_path)})
    tools = asyncio.run(server.list_tools())
    for tool in tools:
        assert "stable lane" in tool.description
        assert "read-only" in tool.description


def test_make_server_preview_tool_descriptions_self_describe_lane_and_branch(tmp_path: Path):
    server = make_server(
        {"kb": _bundle(tmp_path)},
        write_mode="draft",
        lane="preview",
        expected_write_branch="okf-preview-kb",
    )
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert {"create_concept", "init_bundle"} <= names
    for tool in tools:
        assert "preview lane" in tool.description
        assert "okf-preview-kb" in tool.description
        if tool.name in {"create_concept", "init_bundle"}:
            assert "this tool writes" in tool.description
        else:
            # A read-only tool must never claim it writes, even on a
            # draft-mode server — only the server-level capability note.
            assert "this tool itself is read-only" in tool.description
            assert "this tool writes" not in tool.description


def test_registry_rejects_duplicate_names_from_list_form(tmp_path: Path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with pytest.raises(DuplicateBundleNameError):
        BundleRegistry([("kb", a), ("kb", b)])


def test_registry_accepts_dict_form_unchanged(tmp_path: Path):
    root = _bundle(tmp_path)
    reg = BundleRegistry({"kb": root})
    assert reg.names() == ["kb"]


def test_tool_list_bundles_reports_registered_names(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    listed = tool_list_bundles(reg)
    assert listed == [
        {"bundle": "kb", "path": str(reg.get("kb")), "available": True, "reason": None}
    ]


def test_parse_bundle_arg_bare_path_uses_basename():
    name, path = _parse_bundle_arg("/some/dir/mybundle")
    assert name == "mybundle"
    assert path == "/some/dir/mybundle"


def test_parse_bundle_arg_name_equals_path():
    name, path = _parse_bundle_arg("hive-dev=/bundle")
    assert name == "hive-dev"
    assert path == "/bundle"


def test_parse_bundle_arg_rejects_empty_name_or_path():
    with pytest.raises(ValueError):
        _parse_bundle_arg("=/bundle")
    with pytest.raises(ValueError):
        _parse_bundle_arg("name=")


def test_make_server_publishes_argument_metadata_and_annotations(tmp_path: Path):
    server = make_server(
        {"kb": _bundle(tmp_path)}, write_mode="draft", lane="preview",
        expected_write_branch="preview",
    )
    tools = {t.name: t for t in asyncio.run(server.list_tools())}

    search_schema = tools["search"].input_schema
    assert search_schema["properties"]["query"]["description"].startswith("Search terms")
    assert search_schema["properties"]["limit"]["minimum"] == 1
    assert search_schema["properties"]["limit"]["maximum"] == 100
    assert tools["search"].annotations.read_only_hint is True
    assert tools["search"].annotations.open_world_hint is False

    read_schema = tools["read_concept"].input_schema
    assert read_schema["properties"]["concept_id"]["pattern"]
    assert read_schema["properties"]["depth"]["maximum"] == 5
    assert tools["read_concept"].annotations.read_only_hint is True

    create_schema = tools["create_concept"].input_schema
    assert "Substantive Markdown body" in create_schema["properties"]["body"]["description"]
    assert "cid" in create_schema["required"]
    assert tools["create_concept"].annotations.read_only_hint is False
    assert tools["create_concept"].annotations.destructive_hint is False

    init_tool = tools["init_bundle"]
    assert init_tool.annotations.destructive_hint is True
    assert init_tool.annotations.idempotent_hint is True


def test_make_server_draft_requires_preview_lane(tmp_path: Path):
    with pytest.raises(ValueError, match="preview"):
        make_server({"kb": _bundle(tmp_path)}, write_mode="draft")


def test_make_server_draft_requires_explicit_expected_branch(tmp_path: Path):
    with pytest.raises(ValueError, match="expected_write_branch"):
        make_server({"kb": _bundle(tmp_path)}, write_mode="draft", lane="preview")


def test_make_server_draft_rejects_main_destination(tmp_path: Path):
    with pytest.raises(ValueError, match="preview destination"):
        make_server(
            {"kb": _bundle(tmp_path)}, write_mode="draft", lane="preview",
            expected_write_branch="main",
        )


@pytest.mark.parametrize(
    ("expected_write_branch", "upstream_ref"),
    [
        ("stable", "origin/stable"),
        ("release/stable", "origin/release/stable"),
        ("release/stable", "refs/remotes/origin/release/stable"),
        ("stable", "release/stable"),
    ],
)
def test_make_server_draft_rejects_configured_upstream_branch(
    tmp_path: Path,
    expected_write_branch: str,
    upstream_ref: str,
):
    with pytest.raises(ValueError, match="preview destination"):
        make_server(
            {"kb": _bundle(tmp_path)}, write_mode="draft", lane="preview",
            expected_write_branch=expected_write_branch, upstream_ref=upstream_ref,
        )


@pytest.mark.parametrize(
    "upstream_ref",
    [
        "origin/release/stable^0",
        "origin/release/stable~1",
        "a" * 40,
    ],
)
def test_make_server_rejects_non_branch_upstream_revisions(
    tmp_path: Path,
    upstream_ref: str,
):
    with pytest.raises(ValueError, match="canonical remote branch ref"):
        make_server({"kb": _bundle(tmp_path)}, upstream_ref=upstream_ref)


def test_make_server_allows_distinct_suffix_branch_names(tmp_path: Path):
    server = make_server(
        {"kb": _bundle(tmp_path)},
        write_mode="draft",
        lane="preview",
        expected_write_branch="stable",
        upstream_ref="origin/release/stable",
    )
    assert {tool.name for tool in asyncio.run(server.list_tools())} >= {
        "create_concept",
        "init_bundle",
    }


def test_canonical_upstream_ref_preserves_full_hierarchical_branch():
    assert _canonical_upstream_ref("origin/release/stable") == (
        "refs/remotes/origin/release/stable",
        "release/stable",
    )


def test_tool_search_paginates_and_filters_exact_metadata(tmp_path: Path):
    root = _bundle(tmp_path)
    for name, status in (("b", "stable"), ("c", "stable"), ("d", "draft")):
        (root / f"{name}.md").write_text(
            f"---\ntype: Note\ntitle: {name}\ndescription: d\nstatus: {status}\napplicability: [v1]\n---\ncommon\n",
            encoding="utf-8",
        )
    reg = BundleRegistry({"kb": root})
    first = tool_search(reg, "kb", "common", limit=1, metadata={"status": "stable", "applicability": "v1"})
    assert first["total"] == 2 and first["next_cursor"]
    second = tool_search(
        reg, "kb", "common", limit=1,
        metadata={"status": "stable", "applicability": "v1"},
        cursor=first["next_cursor"],
    )
    assert first["results"][0]["cid"] != second["results"][0]["cid"]


def test_graph_links_reports_typed_cross_bundle_incoming_and_outgoing(tmp_path: Path):
    a = tmp_path / "a_bundle"
    b = tmp_path / "b_bundle"
    a.mkdir()
    b.mkdir()
    (a / "source.md").write_text(
        "---\ntype: T\ntitle: Source\ndescription: d\nx-hive-governs: okf://b/concepts/target.md\n---\n[target](okf://b/concepts/target.md)\n",
        encoding="utf-8",
    )
    (b / "target.md").write_text("---\ntype: T\ntitle: Target\ndescription: d\n---\nbody\n", encoding="utf-8")
    reg = BundleRegistry({"a": a, "b": b})
    outgoing = tool_graph_links(reg, "a", "source", "outgoing")
    assert {edge["relation"] for edge in outgoing["edges"]} == {"governs", "link"}
    incoming = tool_graph_links(reg, "b", "target", "incoming", ["governs"])
    assert [(edge["source_bundle"], edge["source_cid"]) for edge in incoming["edges"]] == [("a", "source")]


def test_make_server_registers_okf_resources(tmp_path: Path):
    server = make_server({"kb": _bundle(tmp_path)})
    resources = asyncio.run(server.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "okf://kb/concepts/a.md" in uris
    assert "okf://kb/concepts/tables/users.md" in uris


def test_make_server_registers_multi_level_bundle_id_resources(tmp_path: Path):
    server = make_server({"portfolio/science": _bundle(tmp_path)})
    resources = asyncio.run(server.list_resources())
    assert "okf://portfolio/science/concepts/a.md" in {str(item.uri) for item in resources}


# --- create_concept (richness floor) + init_bundle -------------------------


def test_tool_create_concept_rejects_thin_body(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    thin = "# Stub\n\nshort body\n"  # too few words, no depth section
    with pytest.raises(ValueError):
        tool_create_concept(reg, "kb", "thin", "Table", "T", "d", thin)


def test_tool_create_concept_accepts_rich_body(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    rich = "# Overview\n\n" + ("word " * 130) + "\n\n# Examples\n\n```\nokf new kb Table t\n```\n"
    res = tool_create_concept(reg, "kb", "rich", "Table", "Rich", "a rich concept", rich)
    assert res["created"] is True
    assert (tmp_path / "rich.md").is_file()


def test_tool_create_concept_rejects_traversal(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    rich = "# Overview\n\n" + ("word " * 130) + "\n\n# Examples\n\nx\n"
    with pytest.raises(ValueError):
        tool_create_concept(reg, "kb", "../escape", "Table", "T", "d", rich)


def test_tool_create_concept_persists_recommended_and_extra_frontmatter(tmp_path: Path):
    reg = BundleRegistry({"kb": _bundle(tmp_path)})
    rich = "# Overview\n\n" + ("word " * 130) + "\n"
    res = tool_create_concept(
        reg, "kb", "tables/orders", "Table", "Orders", "orders table", rich,
        resource="bigquery://proj.ds.tables.orders",
        timestamp="2026-06-17T14:30:00Z",
        extra={"owner": "data-eng", "pii": True},
    )
    assert res["created"] is True
    # Round-trip through the parser: every recommended + extra field is preserved.
    fm = parse_concept(tmp_path / "tables" / "orders.md", tmp_path).frontmatter
    assert fm["type"] == "Table"
    assert fm["resource"] == "bigquery://proj.ds.tables.orders"
    assert fm["timestamp"] == "2026-06-17T14:30:00Z"  # quoted on disk, string on parse
    assert fm["owner"] == "data-eng"
    assert fm["pii"] is True


def test_tool_init_bundle(tmp_path: Path):
    reg = BundleRegistry({"kb": tmp_path / "newkb"})
    res = tool_init_bundle(reg, "kb")
    assert res["initialized"] is True
    assert (tmp_path / "newkb" / "index.md").is_file()


# --- HTTP transport wiring (WS1: hive fork addition) -------------------------


def test_http_run_kwargs_carry_host_port_and_path():
    kw = http_run_kwargs("127.0.0.1", 4020)
    assert (kw["host"], kw["port"], kw["streamable_http_path"]) == ("127.0.0.1", 4020, "/mcp")


def test_http_run_kwargs_default_host_is_loopback():
    """Default host must be loopback, never 0.0.0.0 (security gate)."""
    assert http_run_kwargs()["host"] == "127.0.0.1"


def test_main_transport_flag_defaults_to_stdio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """--transport defaults to 'stdio'; run() receives 'stdio'."""
    from okf_kit import mcp as mcp_mod

    calls: list[str] = []

    class _FakeServer:
        def run(self, transport: str = "stdio", **_kw: object) -> None:
            calls.append(transport)

    monkeypatch.setattr(mcp_mod, "make_server", lambda bundles, **kw: _FakeServer())
    mcp_mod.main([str(tmp_path)])
    assert calls == ["stdio"]


def test_main_transport_http_alias_maps_to_streamable_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """--transport http is an alias for streamable-http."""
    from okf_kit import mcp as mcp_mod

    calls: list[str] = []

    class _FakeServer:
        def run(self, transport: str = "stdio", **_kw: object) -> None:
            calls.append(transport)

    monkeypatch.setattr(mcp_mod, "make_server", lambda bundles, **kw: _FakeServer())
    mcp_mod.main([str(tmp_path), "--transport", "http"])
    assert calls == ["streamable-http"]


def test_main_passes_authority_lane_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from okf_kit import mcp as mcp_mod

    seen: dict[str, object] = {}

    class _FakeServer:
        def run(self, transport: str = "stdio", **_kw: object) -> None:
            pass

    def _spy(bundles: object, **kwargs: object) -> _FakeServer:
        seen.update(kwargs)
        return _FakeServer()

    monkeypatch.setattr(mcp_mod, "make_server", _spy)
    mcp_mod.main([
        str(tmp_path), "--write-mode", "draft", "--lane", "preview",
        "--expected-write-branch", "preview",
        "--upstream-ref", "origin/main", "--publication-profile", "hive",
    ])
    assert seen["write_mode"] == "draft"
    assert seen["lane"] == "preview"
    assert seen["expected_write_branch"] == "preview"
    assert seen["upstream_ref"] == "origin/main"
    assert seen["publication_profile"] == "hive"


def test_main_transport_streamable_http_direct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """--transport streamable-http passes through unchanged."""
    from okf_kit import mcp as mcp_mod

    calls: list[str] = []
    kwargs_seen: list[dict] = []

    class _FakeServer:
        def run(self, transport: str = "stdio", **kw: object) -> None:
            calls.append(transport)
            kwargs_seen.append(dict(kw))

    def _fake_make_server(bundles: dict, **kw: object) -> _FakeServer:
        return _FakeServer()

    monkeypatch.setattr(mcp_mod, "make_server", _fake_make_server)
    mcp_mod.main([str(tmp_path), "--transport", "streamable-http", "--host", "127.0.0.1", "--port", "4021"])
    assert calls == ["streamable-http"]
    assert kwargs_seen[0]["host"] == "127.0.0.1"
    assert kwargs_seen[0]["port"] == 4021


def test_main_name_equals_path_registers_under_explicit_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """End-to-end: a NAME=PATH CLI argument reaches make_server as a bundles
    list that builds a real BundleRegistry under the explicit name — not just
    _parse_bundle_arg in isolation. The FakeServer stands in only for the
    FastMCP transport (.run()), which this test does not exercise; the
    bundles value itself is real and passed straight through main()."""
    from okf_kit import mcp as mcp_mod

    mount_point = tmp_path / "mount-point-name-would-be-wrong"
    mount_point.mkdir()
    root = _bundle(mount_point)
    registries_seen: list[mcp_mod.BundleRegistry] = []

    class _FakeServer:
        def run(self, transport: str = "stdio", **_kw: object) -> None:
            pass

    def _spy_make_server(bundles: object, **kw: object) -> object:
        registries_seen.append(mcp_mod.BundleRegistry(bundles))  # type: ignore[arg-type]
        return _FakeServer()

    monkeypatch.setattr(mcp_mod, "make_server", _spy_make_server)
    mcp_mod.main([f"hive-dev={root}"])
    assert registries_seen[0].names() == ["hive-dev"]
    assert registries_seen[0].get("hive-dev") == root.resolve()


def _two_bundles(tmp_path: Path) -> dict[str, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return {"hive-okf": _bundle(a), "science-okf": _bundle(b)}


def _validate_via_server(server, bundle: str) -> dict:
    result = asyncio.run(server.call_tool("validate", {"bundle": bundle}))
    structured = result.structured_content
    return structured.get("result", structured) if isinstance(structured, dict) else structured


def test_bundle_publication_profile_applies_only_to_named_bundle(tmp_path: Path):
    bundles = _two_bundles(tmp_path)
    server = make_server(bundles, bundle_publication_profiles={"hive-okf": "hive"})
    hive = _validate_via_server(server, "hive-okf")
    generic = _validate_via_server(server, "science-okf")
    hive_codes = json.dumps(hive)
    assert hive_codes != json.dumps(generic)
    assert hive["profile"] == "hive"
    assert generic["profile"] is None


def test_bundle_publication_profile_rejects_invalid_mappings(tmp_path: Path):
    bundles = _two_bundles(tmp_path)
    with pytest.raises(ValueError, match="unknown bundle"):
        make_server(bundles, bundle_publication_profiles={"nope": "hive"})
    with pytest.raises(ValueError, match="must be hive"):
        make_server(bundles, bundle_publication_profiles={"hive-okf": "strict"})


def test_main_rejects_duplicate_bundle_profile(tmp_path: Path):
    from okf_kit import mcp as mcp_mod

    with pytest.raises(SystemExit):
        mcp_mod.main([
            str(tmp_path),
            "--bundle-publication-profile", "x=hive",
            "--bundle-publication-profile", "x=hive",
        ])


def test_allowed_hosts_enable_dns_rebinding_protection():
    kw = http_run_kwargs(
        allowed_hosts=["okf-hive-dev.hive.sibeling.net", "127.0.0.1:4020"],
        allowed_origins=["https://okf-hive-dev.hive.sibeling.net"],
    )
    sec = kw["transport_security"]
    assert sec.enable_dns_rebinding_protection is True
    assert "127.0.0.1:4020" in sec.allowed_hosts
    assert sec.allowed_origins == ["https://okf-hive-dev.hive.sibeling.net"]


def test_default_transport_security_untouched():
    assert "transport_security" not in http_run_kwargs()


def test_stateless_http_serves_a_session_id_it_never_issued(tmp_path: Path):
    """A client keeps its old session id across a server restart; stateless mode must accept it."""
    import socket
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request

    from okf_kit.core.templates import init_bundle

    init_bundle(tmp_path / "kb")

    def call_with_unknown_session(*flags: str) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        command = [sys.executable, "-m", "okf_kit.mcp", str(tmp_path / "kb")]
        command += ["--transport=http", f"--port={port}", "--sync-revalidate=0", *flags]
        server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": "issued-before-the-restart",
            },
        )
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        return response.status
                except urllib.error.HTTPError as error:
                    return error.code
                except urllib.error.URLError:
                    time.sleep(0.1)
            raise AssertionError("server did not start")
        finally:
            server.terminate()
            server.wait(10)

    assert call_with_unknown_session() == 404
    assert call_with_unknown_session("--stateless-http") == 200
