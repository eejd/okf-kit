"""Governing-set resolution: registry validation, matching, currency, history opt-in,
revision-bound pagination, explicit errors, and pinned upstream source reads.

The fixture is a small portfolio: an owned private repo, an owned public repo, an
upstream fork, an archived repo, and two owners sharing the basename ``tool``.
Concepts are written to a real bundle and read through the MCP registry, so the
member loaders and the currency evaluator are exercised end to end.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest

from okf_kit.core import governance as gov
from okf_kit.mcp import BundleRegistry, tool_governing_set, tool_read_governing_source

SHA = "a" * 40
UP_BYTES = b"# upstream rules\nkeep upstream\n"
UP_DIGEST = "sha256:" + hashlib.sha256(UP_BYTES).hexdigest()
T = dt.datetime(2030, 1, 1, tzinfo=dt.UTC)
PRIVATE = "acme/private-app"
PUBLIC = "acme/public-lib"
FORK = "ours/forked-lib"
ARCHIVED = "old/archived"
TOOL_A = "alice/tool"
TOOL_B = "bob/tool"


def _repo(repo, *, ownership="owned", upstream=None, treatment="centralize", aliases=()):
    row = {
        "repo": repo,
        "aliases": list(aliases),
        "ownership": ownership,
        "upstream": {"repo": upstream} if upstream else None,
        "visibility": "private",
        "frozen_sha": SHA,
        "treatment": treatment,
    }
    return row


def _binding(cid, scope, summary, *, selectors=None, overrides=None, conflicts=None):
    row = {
        "id": f"okf://hive/concepts/{cid}.md",
        "scope": scope,
        "summary": summary,
        "selectors": selectors or {},
    }
    if overrides:
        row["overrides"] = overrides
    if conflicts:
        row["conflicts_with"] = conflicts
    return row


def _write_concept(root: Path, cid: str, meta: str, body: str = "body\n") -> None:
    path = root / f"{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{meta}---\n{body}", encoding="utf-8")


def _write_registry(path: Path, repositories, bindings) -> None:
    doc = {"schema_version": "1", "repositories": repositories, "bindings": bindings}
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def portfolio(tmp_path: Path):
    root = tmp_path / "hive"
    root.mkdir()
    (root / "sources").mkdir()
    (root / "sources" / "README.md").write_bytes(UP_BYTES)

    _write_concept(root, "spec-broad", "class: spec\ntitle: Broad\n")
    _write_concept(root, "guide-python", "class: guideline\ntitle: Python\n")
    _write_concept(root, "spec-src", "class: spec\ntitle: Src only\n")
    _write_concept(root, "pref-review", "class: preference\ntitle: Review style\n")
    _write_concept(root, "rule-tabs", "class: spec\ntitle: Tabs\n")
    _write_concept(root, "rule-spaces", "class: spec\ntitle: Spaces\n")
    _write_concept(root, "rule-private", "class: guideline\ntitle: Private override\n")
    _write_concept(
        root,
        "upstream-readme",
        "class: spec\ntitle: Upstream readme\n"
        f"x-hive-origin: {{repo: upstream/forked-lib, path: README.md, commit: {SHA}, "
        f"digest: \"{UP_DIGEST}\", captured_at: \"2029-12-31T00:00:00Z\"}}\n"
        "sources: [{resource: sources/README.md}]\n",
    )
    _write_concept(root, "old-spec", "class: spec\ntitle: Old\nstatus: deprecated\nsuperseded_by: spec-broad\n")
    _write_concept(root, "draft-spec", "class: spec\ntitle: Draft\nstatus: draft\n")
    _write_concept(root, "expiring", f"class: spec\ntitle: Expiring\nx-hive-valid-until: \"{T.isoformat().replace('+00:00', 'Z')}\"\n")
    _write_concept(root, "malformed", "class: spec\ntitle: Malformed\nx-hive-valid-until: \"not-a-time\"\n")

    registry = tmp_path / "repositories.json"
    repos = [
        _repo(PRIVATE),
        _repo(PUBLIC),
        _repo(FORK, ownership="upstream-owned", upstream="upstream/forked-lib", treatment="upstream-reference"),
        _repo(ARCHIVED, treatment="historical"),
        _repo(TOOL_A),
        _repo(TOOL_B),
    ]
    bindings = [
        _binding("spec-broad", "hive-wide", "Broad Hive spec"),
        _binding("guide-python", "guideline", "Python guideline", selectors={"languages": ["python"]}),
        _binding("spec-src", "repo-owned", "Source paths only", selectors={"repositories": [PRIVATE], "paths": ["src/**"]}),
        _binding("pref-review", "personal", "Shared review preference", selectors={"tasks": ["review"]}),
        _binding("rule-tabs", "hive-wide", "Use tabs", conflicts=["okf://hive/concepts/rule-spaces.md"]),
        _binding("rule-spaces", "hive-wide", "Use spaces"),
        _binding(
            "rule-private",
            "repo-owned",
            "Private repo overrides tabs",
            selectors={"repositories": [PRIVATE]},
            overrides=["okf://hive/concepts/rule-tabs.md"],
        ),
        _binding("upstream-readme", "upstream-owned", "Upstream README", selectors={"repositories": [FORK]}),
        _binding("old-spec", "hive-wide", "Superseded spec", selectors={"repositories": [PUBLIC]}),
        _binding("draft-spec", "hive-wide", "Draft spec", selectors={"repositories": [PUBLIC]}),
        _binding("expiring", "hive-wide", "Expiring spec", selectors={"repositories": [PUBLIC]}),
        _binding("malformed", "hive-wide", "Malformed deadline", selectors={"repositories": [PUBLIC]}),
    ]
    _write_registry(registry, repos, bindings)
    reg = BundleRegistry({"hive": root}, governance_registry=registry)
    return reg, root, registry


def _ids(result) -> list[str]:
    return [item["id"].rsplit("/", 1)[-1].removesuffix(".md") for item in result["items"]]


def _set(reg, repo, **kw):
    return tool_governing_set(reg, repo, clock=lambda: T, **kw)


def test_startup_returns_always_applicable_and_counts_conditional(portfolio):
    reg, _, _ = portfolio
    result = _set(reg, PRIVATE)
    assert result["mode"] == "startup"
    ids = _ids(result)
    assert "spec-broad" in ids
    assert "spec-src" not in ids  # conditional on paths
    assert result["conditional_total"] >= 1


def test_path_query_adds_matching_conditional_items(portfolio):
    reg, _, _ = portfolio
    assert "spec-src" in _ids(_set(reg, PRIVATE, paths=["src/app.py"]))
    assert "spec-src" not in _ids(_set(reg, PRIVATE, paths=["docs/app.md"]))


def test_language_and_task_signals_select_exact_ids(portfolio):
    reg, _, _ = portfolio
    assert "guide-python" in _ids(_set(reg, PUBLIC, languages=["python"]))
    assert "guide-python" not in _ids(_set(reg, PUBLIC, languages=["rust"]))
    # personal preference is task-scoped
    assert "pref-review" in _ids(_set(reg, PUBLIC, tasks=["review"]))
    assert "pref-review" not in _ids(_set(reg, PUBLIC, tasks=["build"]))


def test_override_removes_target_only_for_matching_binding(portfolio):
    reg, _, _ = portfolio
    private_ids = _ids(_set(reg, PRIVATE))
    assert "rule-private" in private_ids
    assert "rule-tabs" not in private_ids
    # the same rule still applies where the overriding binding does not
    assert "rule-tabs" in _ids(_set(reg, PUBLIC))


def test_conflicts_are_visible_and_both_sides_returned(portfolio):
    reg, _, _ = portfolio
    result = _set(reg, PUBLIC)
    ids = _ids(result)
    assert "rule-tabs" in ids and "rule-spaces" in ids
    assert result["conflicts"], "conflicts_with must be reported, not silently resolved"


def test_history_is_opt_in_and_counted(portfolio):
    reg, _, _ = portfolio
    current = _set(reg, PUBLIC, include_history=False)
    assert "old-spec" not in _ids(current)
    assert "draft-spec" not in _ids(current)
    assert current["non_current_hidden"] >= 2
    history = _set(reg, PUBLIC, include_history=True)
    assert {"old-spec", "draft-spec"} <= set(_ids(history))
    states = {i["id"].rsplit("/", 1)[-1]: i["currency"]["state"] for i in history["items"]}
    assert states["old-spec.md"] == "superseded"
    assert states["draft-spec.md"] == "in-progress"


def test_expiry_at_deadline_and_one_second_either_side(tmp_path, portfolio):
    reg, _, _ = portfolio
    before = T - dt.timedelta(seconds=1)
    at = T
    assert "expiring" in _ids(tool_governing_set(reg, PUBLIC, clock=lambda: before))
    assert "expiring" not in _ids(tool_governing_set(reg, PUBLIC, clock=lambda: at))
    assert "expiring" in _ids(tool_governing_set(reg, PUBLIC, clock=lambda: before, include_history=True))


def test_malformed_deadline_is_not_current(portfolio):
    reg, _, _ = portfolio
    assert "malformed" not in _ids(_set(reg, PUBLIC))
    hist = _set(reg, PUBLIC, include_history=True)
    states = {i["id"].rsplit("/", 1)[-1]: i["currency"]["state"] for i in hist["items"]}
    assert states["malformed.md"] != "current"


def test_cursor_is_revision_bound_and_rejected_after_registry_change(portfolio):
    reg, _, registry = portfolio
    first = _set(reg, PUBLIC, limit=2)
    assert first["next_cursor"]
    second = _set(reg, PUBLIC, limit=2, cursor=first["next_cursor"])
    assert not set(_ids(first)) & set(_ids(second))
    # same cursor, different query → invalid
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, PUBLIC, limit=2, paths=["x/y.py"], cursor=first["next_cursor"])
    assert exc.value.code == "invalid-cursor"
    # registry change → new revision → cursor refused
    doc = json.loads(registry.read_text())
    doc["bindings"].append(_binding("spec-src", "repo-owned", "Renamed summary", selectors={"repositories": [PUBLIC]}))
    doc["bindings"] = [b for b in doc["bindings"] if b["id"] != "okf://hive/concepts/spec-src.md"] + [
        _binding("spec-src", "repo-owned", "Renamed summary", selectors={"repositories": [PUBLIC]})
    ]
    _write_registry(registry, doc["repositories"], doc["bindings"])
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, PUBLIC, limit=2, cursor=first["next_cursor"])
    assert exc.value.code == "cursor-revision-mismatch"


def test_pagination_is_sorted_by_canonical_uri(portfolio):
    reg, _, _ = portfolio
    ids = _ids(_set(reg, PUBLIC, include_history=True, limit=100))
    assert ids == sorted(ids)


def test_unknown_ambiguous_and_historical_repositories_are_explicit(portfolio):
    reg, _, _ = portfolio
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, "nobody/nothing")
    assert exc.value.code == "unknown-repository"
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, "tool")  # basename shared by alice/tool and bob/tool
    assert exc.value.code == "ambiguous-repository"
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, ARCHIVED)
    assert exc.value.code == "not-governing-repository"


def test_bad_selector_is_an_error_not_an_empty_set(portfolio):
    reg, _, _ = portfolio
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, PRIVATE, paths=["../etc/passwd"])
    assert exc.value.code == "invalid-selector"


def test_known_empty_set_is_not_unavailable(tmp_path: Path):
    root = tmp_path / "hive"
    root.mkdir()
    registry = tmp_path / "repositories.json"
    _write_registry(registry, [_repo(PUBLIC)], [])
    reg = BundleRegistry({"hive": root}, governance_registry=registry)
    result = _set(reg, PUBLIC)
    assert result["items"] == [] and result["total"] == 0


def test_unavailable_registry_is_explicit_error(portfolio):
    reg, _, registry = portfolio
    registry.unlink()
    with pytest.raises(gov.GovernanceError) as exc:
        _set(reg, PUBLIC)
    assert exc.value.code == "registry-unavailable"


def test_unconfigured_registry_is_explicit_error(tmp_path: Path):
    reg = BundleRegistry({"hive": tmp_path})
    with pytest.raises(gov.GovernanceError) as exc:
        tool_governing_set(reg, PUBLIC)
    assert exc.value.code == "registry-unavailable"


def test_duplicate_basename_across_owners_resolves_by_canonical_name(portfolio):
    reg, _, registry = portfolio
    doc = json.loads(registry.read_text())
    _write_concept(registry.parent / "hive", "guide-alice", "class: guideline\ntitle: Alice tool\n")
    doc["bindings"].append(_binding("guide-alice", "repo-owned", "Alice tool rule", selectors={"repositories": [TOOL_A]}))
    _write_registry(registry, doc["repositories"], doc["bindings"])
    assert "guide-alice" in _ids(_set(reg, TOOL_A))
    assert "guide-alice" not in _ids(_set(reg, TOOL_B))
    with pytest.raises(gov.GovernanceError):
        _set(reg, "tool")


def test_hive_or_personal_may_not_override_upstream_owned(tmp_path: Path):
    raw = json.dumps(
        {
            "schema_version": "1",
            "repositories": [_repo(FORK, ownership="upstream-owned", upstream="upstream/forked-lib", treatment="upstream-reference")],
            "bindings": [
                _binding("upstream-readme", "upstream-owned", "Upstream", selectors={"repositories": [FORK]}),
                _binding(
                    "personal-try",
                    "personal",
                    "Try to override upstream",
                    selectors={"repositories": [FORK]},
                    overrides=["okf://hive/concepts/upstream-readme.md"],
                ),
            ],
        }
    ).encode()
    with pytest.raises(gov.GovernanceError) as exc:
        gov.parse_registry(raw)
    assert exc.value.code == "registry-invalid"


def test_override_cycle_and_missing_target_are_publication_errors(tmp_path: Path):
    base = [_repo(PUBLIC)]
    cycle = [
        _binding("a", "hive-wide", "A", overrides=["okf://hive/concepts/b.md"]),
        _binding("b", "hive-wide", "B", overrides=["okf://hive/concepts/a.md"]),
    ]
    missing = [_binding("a", "hive-wide", "A", overrides=["okf://hive/concepts/none.md"])]
    for bindings in (cycle, missing):
        raw = json.dumps({"schema_version": "1", "repositories": base, "bindings": bindings}).encode()
        with pytest.raises(gov.GovernanceError) as exc:
            gov.parse_registry(raw)
        assert exc.value.code == "registry-invalid"


def test_upstream_source_returns_exact_bytes_with_identity(portfolio):
    reg, _, _ = portfolio
    out = tool_read_governing_source(reg, FORK, "okf://hive/concepts/upstream-readme.md")
    assert out["content"].encode() == UP_BYTES
    assert out["upstream"]["repo"] == "upstream/forked-lib"
    assert out["upstream"]["commit"] == SHA
    assert out["upstream"]["digest"] == UP_DIGEST


def test_upstream_source_rejects_tamper_missing_traversal_and_arbitrary_url(portfolio):
    reg, root, _ = portfolio
    target = root / "sources" / "README.md"
    target.write_bytes(b"tampered\n")
    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, FORK, "okf://hive/concepts/upstream-readme.md")
    assert exc.value.code == "source-digest-mismatch"
    target.write_bytes(UP_BYTES)

    target.unlink()
    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, FORK, "okf://hive/concepts/upstream-readme.md")
    assert exc.value.code == "source-missing"
    target.write_bytes(UP_BYTES)

    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, FORK, "https://example.com/README.md")
    assert exc.value.code == "source-rejected"


def test_upstream_source_rejects_traversal_and_private_tier(portfolio):
    reg, root, _ = portfolio
    _write_concept(
        root,
        "upstream-escape",
        "class: spec\ntitle: Escape\n"
        f"x-hive-origin: {{repo: upstream/forked-lib, path: README.md, commit: {SHA}, digest: \"{UP_DIGEST}\"}}\n"
        "sources: [{resource: ../outside.md}]\n",
    )
    doc = json.loads(reg.governance_store().path.read_text())
    doc["bindings"].append(
        _binding("upstream-escape", "upstream-owned", "Escape", selectors={"repositories": [FORK]})
    )
    _write_registry(reg.governance_store().path, doc["repositories"], doc["bindings"])
    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, FORK, "okf://hive/concepts/upstream-escape.md")
    assert exc.value.code in {"invalid-selector", "source-rejected"}

    # a personal/hive binding is not a source pointer and must not be readable as one
    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, PRIVATE, "okf://hive/concepts/pref-review.md")
    assert exc.value.code in {"source-rejected", "unknown-source"}


def test_symlinked_upstream_resource_is_rejected(portfolio):
    reg, root, _ = portfolio
    link = root / "sources" / "link.md"
    link.symlink_to(root / "sources" / "README.md")
    _write_concept(
        root,
        "upstream-link",
        "class: spec\ntitle: Link\n"
        f"x-hive-origin: {{repo: upstream/forked-lib, path: README.md, commit: {SHA}, digest: \"{UP_DIGEST}\"}}\n"
        "sources: [{resource: sources/link.md}]\n",
    )
    store = reg.governance_store()
    doc = json.loads(store.path.read_text())
    doc["bindings"].append(_binding("upstream-link", "upstream-owned", "Link", selectors={"repositories": [FORK]}))
    _write_registry(store.path, doc["repositories"], doc["bindings"])
    with pytest.raises(gov.GovernanceError) as exc:
        tool_read_governing_source(reg, FORK, "okf://hive/concepts/upstream-link.md")
    assert exc.value.code == "source-missing"


def test_historical_rows_need_no_upstream_or_frozen_sha():
    blocked = _repo("eejd/blocked", ownership="upstream-owned", treatment="historical")
    blocked["frozen_sha"] = None
    blocked["visibility"] = None
    assert gov._parse_repository(blocked).visibility == "unknown"

    live = _repo("eejd/live", ownership="upstream-owned", treatment="upstream-reference")
    with pytest.raises(gov.GovernanceError, match="upstream identity"):
        gov._parse_repository(live)
    owned = _repo("eejd/owned")
    owned["frozen_sha"] = None
    with pytest.raises(gov.GovernanceError, match="frozen_sha"):
        gov._parse_repository(owned)
