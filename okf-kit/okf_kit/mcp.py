"""The ``okf-mcp`` server (MCPServer, transport-agnostic).

Exposes OKF bundles to MCP clients with stable read tools, preview-only draft
write tools, and one ``okf://<bundle>/concepts/<cid>.md`` resource per concept.
Tools are thin wrappers over :mod:`okf_kit.core`.

Bundle registration: each CLI positional argument is either a bare path
(registered under its directory basename, the original behavior — e.g. a
container mounting a bundle at ``/bundle`` registers it as ``bundle``) or an
explicit ``NAME=PATH`` form to give a bundle a name independent of its mount
point or directory name. Registering two bundles under the same name is a
startup error, not a silent overwrite.

Transports (selectable at runtime via ``--transport``):
  stdio           — default; classic pipe/subprocess mode.
  streamable-http — HTTP+SSE, binds loopback (127.0.0.1) by default.
  sse             — legacy SSE-only HTTP mode.

When running HTTP transport, host and port are passed to ``run()`` via ``http_run_kwargs()``
(passed to the :class:`MCPServer` constructor) so DNS-rebinding protection is
activated automatically for loopback binds.

Tool descriptions are the agent trigger surface (design §11); the
``wiki/reference/tools.md`` concept is the source of truth and a test asserts
they stay in sync.

Every tool call emits one structured JSON line to **stderr** (never stdout —
under stdio transport, stdout is the MCP JSON-RPC wire itself, and writing
logs there would corrupt the protocol stream). This is Phase 1 of an
instrumentation-before-splitting plan: rather than guessing whether/how to
segregate a bundle, collect real usage signals first (zero-result rate,
concept-read locality, bundle growth) and let that data decide. See
:func:`_log_tool_call`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import Resource as MCPResource
from mcp.types import ToolAnnotations
from pydantic import Field

from okf_kit import tool_descriptions
from okf_kit.core import context as context_mod
from okf_kit.core import governance as governance_mod
from okf_kit import governance_view
from okf_kit.core.availability import BundleUnavailableError, require_available, unavailable_reason
from okf_kit.core.currency import utc_now
from okf_kit.core.gitio import GitWriter
from okf_kit.core.links import GraphEdge, concept_graph_edges, iter_concept_files, resolve_cid_path
from okf_kit.core.parse import parse_concept
from okf_kit.core.search import Hit, build_index, currency_page, search_page
from okf_kit.core.sync import DEFAULT_REVALIDATE_SECONDS, SyncCoordinator
from okf_kit.core.templates import create_concept, init_bundle
from okf_kit.core.validate import hive_authoring_errors, validate_bundle


def _canonical_upstream_ref(upstream_ref: str) -> tuple[str, str]:
    """Return the canonical remote ref and its full branch name.

    Accepted forms are ``REMOTE/BRANCH`` and
    ``refs/remotes/REMOTE/BRANCH``. ``REMOTE`` is one path component and
    ``BRANCH`` is every remaining component, so hierarchical branch names
    retain their full identity.
    """
    short = upstream_ref
    if short.startswith("refs/remotes/"):
        short = short.removeprefix("refs/remotes/")
    elif short.startswith("refs/"):
        short = ""
    parts = short.split("/")
    invalid_component = any(
        not part
        or part.startswith(".")
        or part.startswith("-")
        or part.endswith(".")
        or part.endswith(".lock")
        for part in parts
    )
    forbidden = any(ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in short)
    if len(parts) < 2 or invalid_component or ".." in short or "@{" in short or forbidden:
        raise ValueError(
            "upstream_ref must be a canonical remote branch ref: "
            "REMOTE/BRANCH or refs/remotes/REMOTE/BRANCH"
        )
    return f"refs/remotes/{short}", "/".join(parts[1:])


_CREATE_DESC = tool_descriptions.CREATE_DESC
# Optional in the hive profile; omitting them is reported, never refused.
_HIVE_RECOMMENDED_FIELDS = ("x-hive-subject-id", "x-hive-owner-repo", "x-hive-authority")
_GRAPH_DESC = tool_descriptions.GRAPH_DESC
_INIT_DESC = tool_descriptions.INIT_DESC
_LIST_BUNDLES_DESC = tool_descriptions.LIST_BUNDLES_DESC
_READ_DESC = tool_descriptions.READ_DESC
_SEARCH_DESC = tool_descriptions.SEARCH_DESC
_GOVERNING_SET_DESC = tool_descriptions.GOVERNING_SET_DESC
_READ_GOVERNING_SOURCE_DESC = tool_descriptions.READ_GOVERNING_SOURCE_DESC
_SYNC_STATUS_DESC = tool_descriptions.SYNC_STATUS_DESC
_VALIDATE_DESC = tool_descriptions.VALIDATE_DESC


def _lane_suffix(
    lane: str,
    write_mode: str,
    expected_write_branch: str | None,
    *,
    tool_writes: bool = False,
) -> str:
    """A per-instance self-description appended to a tool's description at
    registration time in :func:`make_server`.

    Deliberately NOT part of the canonical ``tool_descriptions`` module
    constants above (those describe what a tool *does* and are shared,
    synced-with-wiki text — see ``tests/test_docs.py``); this describes
    *which instance* answered, which varies per deployment (stable vs.
    review lane, or a domain bundle) and cannot be a module-level constant.

    Tool-selection reliability degrades sharply as the number of available
    tools/servers grows: a client talking to several MCP servers side by
    side benefits from being able to tell which instance answered from the
    tool call itself, not only from an external routing document it has to
    already know to consult.

    ``tool_writes`` distinguishes a tool that itself performs the write
    (``create_concept``/``init_bundle``, only ever registered when
    ``write_mode == "draft"``) from a read-only tool that merely happens to
    be served by a draft-mode instance — without this, a read-only tool's
    description would misleadingly say "writes are accepted" about itself.
    """
    if write_mode == "draft":
        if expected_write_branch is None:
            raise ValueError("draft write mode requires expected_write_branch for _lane_suffix")
        if tool_writes:
            return (
                f" [{lane} lane: this tool writes and commits to the "
                f"'{expected_write_branch}' branch for human review — nothing "
                "written here is authoritative until a human merges it.]"
            )
        return (
            f" [{lane} lane: this server accepts writes (create_concept/init_bundle) "
            f"committing to '{expected_write_branch}' for human review; this tool "
            "itself is read-only.]"
        )
    if lane == "preview":
        # write_mode=="disabled" with lane=="preview" is a read-only view of
        # the preview branch, not the writable review lane itself — telling
        # the caller to use "this bundle's review-lane endpoint" would be
        # circular since this already reports as the preview lane.
        return (
            " [preview lane, read-only: this instance is not currently accepting "
            "writes — check sync_status for a writable review-lane instance.]"
        )
    return (
        f" [{lane} lane: read-only published content; inspect each concept's governance "
        "and trust metadata. Propose changes through the repository's normal PR workflow.]"
    )


BundleName = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "Registered bundle name. When okf-mcp is launched from the CLI, this is the "
            "bundle directory name."
        ),
    ),
]
SearchQuery = Annotated[
    str,
    Field(
        description=(
            "Search terms. Use an empty string only when you intentionally want to list all "
            "concepts after applying filters."
        )
    ),
]
TypeFilter = Annotated[
    list[str] | None,
    Field(description="Optional exact type filters, for example ['Table', 'Metric']."),
]
TagFilter = Annotated[
    list[str] | None,
    Field(description="Optional exact tag filters. A concept matches if it has any listed tag."),
]
SearchLimit = Annotated[
    int,
    Field(ge=1, le=100, description="Maximum number of hits to return."),
]
MetadataFilter = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "Optional exact frontmatter filters; a scalar matches membership in list-valued facets."
        )
    ),
]
SearchCursor = Annotated[
    str | None,
    Field(description="Opaque next_cursor returned by an earlier search page."),
]
SearchResponseVersion = Annotated[
    str,
    Field(
        pattern=r"^(v1|legacy)$",
        description=(
            "Response contract: v1 returns a cursor page; legacy returns the pre-0.3 hit list."
        ),
    ),
]
IncludeHistory = Annotated[
    bool,
    Field(
        description=(
            "Include non-current concepts (superseded, deprecated, expired, historical, draft). "
            "Default false: they are counted in non_current_hidden instead."
        )
    ),
]
Direction = Annotated[
    str,
    Field(pattern=r"^(outgoing|incoming|both)$", description="Graph traversal direction."),
]
RelationFilter = Annotated[
    list[str] | None,
    Field(description="Optional exact graph relation names to include."),
]
ConceptId = Annotated[
    str,
    Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$",
        description=(
            "Bundle-relative concept id without .md, such as 'tables/users'. Segments must "
            "match [A-Za-z0-9_][A-Za-z0-9_.-]*."
        ),
    ),
]
Depth = Annotated[
    int,
    Field(
        ge=0,
        le=5,
        description="Neighborhood depth. Use 0 for one concept; increase only when links matter.",
    ),
]
TokenBudget = Annotated[
    int,
    Field(
        ge=500,
        le=50000,
        description=(
            "Approximate token budget for depth>0 context. The seed concept is always included "
            "in full; neighbors may be omitted."
        ),
    ),
]
ConceptType = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "Concept type stored in frontmatter. Built-ins include Table, Metric, Runbook, "
            "Playbook, and API; custom types are allowed."
        ),
    ),
]
ConceptTitle = Annotated[
    str,
    Field(min_length=1, description="Human-readable title for the concept frontmatter."),
]
ConceptDescription = Annotated[
    str,
    Field(
        min_length=1,
        description="One-sentence, specific summary used in search results and indexes.",
    ),
]
ConceptBody = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "Substantive Markdown body, not a stub. Must be >=120 words and include at least "
            "one accepted depth heading (# Overview, # Definition, # Schema, # Endpoints, "
            "# API, # Steps, # Examples, or # Citations). Prefer concrete facts, examples, "
            "relationships, caveats, and bundle-relative Markdown links to related concepts."
        ),
    ),
]
Tags = Annotated[
    list[str] | None,
    Field(description="Optional short tags for filtering and discovery."),
]
ConceptResource = Annotated[
    str | None,
    Field(
        description=(
            "Optional canonical URI of the underlying asset (SPEC §2.3). Omit for "
            "abstract concepts; e.g. 'bigquery://proj.datasets.ds.tables.users'."
        )
    ),
]
Timestamp = Annotated[
    str | None,
    Field(description="Optional ISO-8601 'last meaningful change' timestamp (SPEC §2.3)."),
]
ExtraFrontmatter = Annotated[
    dict[str, Any] | None,
    Field(
        description=(
            "Optional extra/extension frontmatter keys to write and preserve "
            "(SPEC §2.3 extension policy). Explicit resource/timestamp args override "
            "a same-named key here."
        )
    ),
]
OkfVersion = Annotated[
    str,
    Field(description="OKF version to write in root index.md frontmatter.", min_length=1),
]


def _log_tool_call(tool: str, started_at: float, ok: bool, **fields: Any) -> None:
    """Emit one structured JSON line to **stderr** for a completed tool call.

    Phase 1 of an instrumentation-before-splitting plan for multi-bundle
    knowledge bases: rather than guessing whether a bundle needs to be split
    into several, collect real usage signals (zero-result queries, which
    concepts get read vs. never touched, per-directory read locality) and
    let that data decide. Deliberately dependency-free (stdlib only) and
    deliberately never raises — a logging failure must never break the tool
    call it describes, matching this codebase's existing "parser never
    raises, validator is the only judge" discipline.

    Deliberately **stderr**, not stdout: under stdio transport, stdout is the
    MCP JSON-RPC wire itself, and writing logs there would corrupt the
    protocol stream.
    """
    try:
        record: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "tool": tool,
            "ok": ok,
            "latency_ms": round((time.monotonic() - started_at) * 1000, 2),
        }
        record.update({k: v for k, v in fields.items() if v is not None})
        print(json.dumps(record, default=str), file=sys.stderr, flush=True)
    except Exception:
        pass


class DuplicateBundleNameError(ValueError):
    """Raised when two bundle arguments would register under the same name."""


class BundleRegistry:
    """Maps a registered bundle name to its resolved root path.

    Accepts either a ``dict[name, path]`` directly, or (from the CLI) an
    ordered list of ``(name, path)`` pairs — the list form is what detects a
    duplicate name, since a plain ``dict`` literal would already have
    silently discarded the earlier entry before the registry ever saw it.
    """

    def __init__(
        self,
        bundles: dict[str, Any] | list[tuple[str, Any]],
        *,
        governance_registry: Path | None = None,
    ) -> None:
        # dict inputs can never trigger the duplicate check below — dict keys
        # are unique by construction, so any duplicate was already silently
        # resolved (last write wins) before this constructor ever sees it.
        # The check only does real work for the list-of-pairs form, which is
        # exactly why the CLI passes bundles as a list rather than a dict.
        items = bundles.items() if isinstance(bundles, dict) else bundles
        resolved: dict[str, Path] = {}
        for name, path in items:
            if name in resolved:
                raise DuplicateBundleNameError(
                    f"bundle name {name!r} is already registered "
                    f"(paths: {resolved[name]} and {Path(path).resolve()}) — "
                    "give each bundle a distinct NAME=PATH"
                )
            resolved[name] = Path(path).resolve()
        self._bundles: dict[str, Path] = resolved
        self._governance_path = Path(governance_registry) if governance_registry is not None else None
        self._governance: governance_mod.GovernanceStore | None = None

    def governance_store(self) -> governance_mod.GovernanceStore:
        """The governing-set resolver; raises ``registry-unavailable`` when unconfigured."""
        if self._governance_path is None:
            raise governance_mod.GovernanceError(
                "registry-unavailable", "no governance registry is configured"
            )
        if self._governance is None:
            self._governance = governance_mod.GovernanceStore(
                self._governance_path,
                locate=self._locate_member,
                load=self._load_member,
                root_of=self._root_or_none,
            )
        return self._governance

    def _root_or_none(self, name: str) -> Path | None:
        try:
            return self.get(name)
        except (KeyError, BundleUnavailableError):
            return None

    def _locate_member(self, bundle: str, cid: str) -> Path | None:
        root = self._root_or_none(bundle)
        return None if root is None else resolve_cid_path(root, cid)

    def _load_member(self, bundle: str, cid: str) -> governance_mod.Member | None:
        root = self._root_or_none(bundle)
        path = None if root is None else resolve_cid_path(root, cid)
        if path is None:
            return None
        raw = path.read_bytes()
        concept = parse_concept(path, root)
        frontmatter = None if concept.frontmatter_error else concept.frontmatter
        return governance_mod.Member(frontmatter, hashlib.sha256(raw).hexdigest())

    def get(self, name: str) -> Path:
        """Return the root of a bundle that is usable now; raises if unknown or unavailable."""
        if name not in self._bundles:
            registered = ", ".join(self.names()) or "none"
            raise KeyError(f"unknown bundle {name!r} (registered: {registered})")
        root = self._bundles[name]
        require_available(name, root)
        return root

    def path(self, name: str) -> Path:
        """Registered root for ``name`` without an availability check (for listing)."""
        return self._bundles[name]

    def names(self) -> list[str]:
        """Registered bundle names, alphabetically sorted (not registration order)."""
        return sorted(self._bundles)


class GitBackend:
    """Per-bundle :class:`GitWriter` cache for the draft write path.

    Discovery (``git rev-parse --show-toplevel`` from the bundle root) runs
    once per bundle, lazily, so a server whose bundles live outside any git
    repository still starts and serves reads normally — the git result on a
    write then reports the discovery failure instead of raising.
    """

    def __init__(self, reg: BundleRegistry) -> None:
        self._reg = reg
        self._writers: dict[str, GitWriter | None] = {}

    def writer_for(self, bundle: str) -> GitWriter | None:
        if bundle not in self._writers:
            self._writers[bundle] = GitWriter.discover(self._reg.path(bundle))
        return self._writers[bundle]

    def require_branch(self, bundle: str, expected_branch: str) -> GitWriter:
        """Verify the configured review branch before any filesystem mutation."""
        writer = self.writer_for(bundle)
        if writer is None:
            raise ValueError("draft writes require a git-tracked bundle")
        writer.require_branch(expected_branch)
        writer.sync_before_write(expected_branch)
        return writer


def tool_search(
    reg: BundleRegistry,
    bundle: BundleName,
    query: SearchQuery,
    type: TypeFilter = None,
    tag: TagFilter = None,
    limit: SearchLimit = 20,
    metadata: MetadataFilter = None,
    cursor: SearchCursor = None,
    response_version: SearchResponseVersion = "v1",
    include_history: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, Any] | list[dict[str, Any]]:
    started_at = time.monotonic()
    ok = False
    hits: list[Hit] = []
    try:
        if response_version not in {"v1", "legacy"}:
            raise ValueError("response_version must be v1 or legacy")
        if response_version == "legacy" and cursor is not None:
            raise ValueError("legacy search responses do not accept a cursor")
        index = build_index(reg.get(bundle))
        if response_version == "legacy":
            # Pre-change legacy contract: unfiltered search_page rows, bare hit fields only.
            hits = search_page(index, query, type=type, tag=tag, metadata=metadata, limit=limit)[0]
            ok = True
            return [_hit_dict(h) for h in hits]
        page = currency_page(
            index,
            query,
            now=clock(),
            type=type,
            tag=tag,
            metadata=metadata,
            limit=limit,
            cursor=cursor,
            include_history=include_history,
        )
        ok = True
        hits = page.hits
        return {
            "schema_version": "1",
            "results": [_hit_dict(h, page.currency[h.cid]) for h in hits],
            "total": page.total,
            "next_cursor": page.next_cursor,
            "non_current_hidden": page.hidden,
        }
    finally:
        _log_tool_call(
            "search",
            started_at,
            ok,
            bundle=bundle,
            query=query,
            n_results=len(hits),
            top_score=hits[0].score if hits else None,
        )


def tool_read_concept(
    reg: BundleRegistry,
    bundle: BundleName,
    concept_id: ConceptId,
    depth: Depth = 0,
    token_budget: TokenBudget = 8000,
    direction: Direction = "both",
    *,
    include_history: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> str:
    started_at = time.monotonic()
    ok = False
    try:
        result = context_mod.read_concept(
            reg.get(bundle),
            concept_id,
            depth=depth,
            token_budget=token_budget,
            direction=direction,
            include_history=include_history,
            now=clock(),
        )
        ok = True
        return result
    finally:
        _log_tool_call(
            "read_concept", started_at, ok, bundle=bundle, concept_id=concept_id, depth=depth
        )


def _peer_is_current(
    edge: GraphEdge,
    bundle: BundleName,
    concept_id: ConceptId,
    index: dict[tuple[str, str], Any],
    now: datetime,
) -> bool:
    if edge.source_bundle == bundle and edge.source_cid == concept_id:
        peer = index.get((edge.target_bundle, edge.target_cid))
    else:
        peer = index.get((edge.source_bundle, edge.source_cid))
    return peer is not None and context_mod.concept_facets(peer, now).is_current


def tool_governing_set(
    reg: BundleRegistry,
    repository: str,
    paths: list[str] | None = None,
    languages: list[str] | None = None,
    tasks: list[str] | None = None,
    cursor: str | None = None,
    limit: int = 15,
    *,
    include_history: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, Any]:
    """Resolve the governing set for one canonical repository (see ``governance``)."""
    started_at = time.monotonic()
    ok = False
    try:
        result = reg.governance_store().governing_set(
            repository,
            paths=paths,
            languages=languages,
            tasks=tasks,
            cursor=cursor,
            limit=limit,
            include_history=include_history,
            now=clock(),
        )
        ok = True
        return result
    finally:
        _log_tool_call("governing_set", started_at, ok, repository=repository)


def tool_read_governing_source(
    reg: BundleRegistry, repository: str, concept_id: ConceptId
) -> dict[str, Any]:
    """Return the pinned upstream bytes for a registered upstream-owned pointer."""
    started_at = time.monotonic()
    ok = False
    try:
        result = reg.governance_store().read_source(repository, concept_id)
        ok = True
        return result
    finally:
        _log_tool_call(
            "read_governing_source", started_at, ok, repository=repository, concept_id=concept_id
        )


def tool_graph_links(
    reg: BundleRegistry,
    bundle: BundleName,
    concept_id: ConceptId,
    direction: Direction = "both",
    relation: RelationFilter = None,
    *,
    include_history: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, Any]:
    """Return typed graph edges touching one concept across registered bundles.

    Unless ``include_history`` is true, a non-current seed yields no edges
    (``withheld``), and edges whose other endpoint is non-current are dropped.
    """
    started_at = time.monotonic()
    ok = False
    selected: set[GraphEdge] = set()
    try:
        if direction not in {"outgoing", "incoming", "both"}:
            raise ValueError("direction must be outgoing, incoming, or both")
        if resolve_cid_path(reg.get(bundle), concept_id) is None:
            raise context_mod.ConceptNotFound(concept_id, [])
        allowed = set(relation) if relation else None
        roots: dict[BundleName, Path] = {}
        unavailable: list[dict[str, str]] = []
        for name in reg.names():
            try:
                roots[name] = reg.get(name)
            except BundleUnavailableError:
                unavailable.append(
                    {"bundle": name, "reason": unavailable_reason(reg.path(name)) or "unknown"}
                )
        scans: dict[BundleName, list[Path]] = {}
        for name, scanned_root in list(roots.items()):
            try:
                scans[name] = [parse_concept(md, scanned_root) for md in iter_concept_files(scanned_root)]
            except BundleUnavailableError as exc:
                if name == bundle:
                    raise
                unavailable.append({"bundle": name, "reason": str(exc)})
                del roots[name]
        for source_bundle, root in roots.items():
            for concept in scans[source_bundle]:
                if concept.reserved is not None:
                    continue
                for edge in concept_graph_edges(root, concept, source_bundle):
                    target_root = roots.get(edge.target_bundle)
                    if target_root is None or resolve_cid_path(target_root, edge.target_cid) is None:
                        continue
                    outgoing = edge.source_bundle == bundle and edge.source_cid == concept_id
                    incoming = edge.target_bundle == bundle and edge.target_cid == concept_id
                    touches = (direction in {"outgoing", "both"} and outgoing) or (
                        direction in {"incoming", "both"} and incoming
                    )
                    if touches and (allowed is None or edge.relation in allowed):
                        selected.add(edge)
        now = clock()
        index = {(b, c.cid): c for b, cs in scans.items() for c in cs}
        seed = index.get((bundle, concept_id))
        seed_facets = context_mod.concept_facets(seed, now) if seed is not None else None
        withheld = seed_facets is not None and not seed_facets.is_current and not include_history
        if withheld:
            selected.clear()
        elif not include_history:
            selected = {e for e in selected if _peer_is_current(e, bundle, concept_id, index, now)}
        edges = [edge.to_dict() for edge in sorted(selected)]
        ok = True
        return {
            "bundle": bundle,
            "concept_id": concept_id,
            "direction": direction,
            "edges": edges,
            "incomplete": bool(unavailable),
            "unavailable_members": unavailable,
            "seed_currency": seed_facets.as_currency() if seed_facets is not None else None,
            "withheld": withheld,
        }
    finally:
        _log_tool_call(
            "graph_links",
            started_at,
            ok,
            bundle=bundle,
            concept_id=concept_id,
            direction=direction,
            n_edges=len(selected),
        )


def _parse_bundle_profiles(parser: Any, specs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs:
        name, sep, profile = spec.partition("=")
        if not sep or not name or not profile:
            parser.error(f"--bundle-publication-profile expects BUNDLE=PROFILE, got {spec!r}")
        if name in out:
            parser.error(f"duplicate --bundle-publication-profile for {name!r}")
        out[name] = profile
    return out


def tool_validate(
    reg: BundleRegistry, bundle: BundleName, publication_profile: str | None = None
) -> dict[str, Any]:
    started_at = time.monotonic()
    ok = False
    report: dict[str, Any] = {}
    try:
        report = validate_bundle(reg.get(bundle), profile=publication_profile).to_dict()
        ok = True
        return report
    finally:
        _log_tool_call(
            "validate",
            started_at,
            ok,
            bundle=bundle,
            n_errors=len(report.get("errors", [])) if report else None,
            n_warnings=len(report.get("warnings", [])) if report else None,
            n_info=len(report.get("info", [])) if report else None,
        )


# Richness floor — the mechanism that makes "created via MCP => good info".
_RICH_MIN_WORDS = 120
_RICHNESS_SECTIONS = frozenset(
    {"examples", "schema", "api", "citations", "steps", "definition", "endpoints", "overview"}
)


def _check_richness(body: str) -> None:
    """Reject thin concept bodies (too few words, or no depth section)."""
    words = len(body.split())
    sections = {line[2:].strip().lower() for line in body.splitlines() if line.startswith("# ")}
    found = sections & _RICHNESS_SECTIONS
    problems: list[str] = []
    if words < _RICH_MIN_WORDS:
        problems.append(f"{words} words (need >= {_RICH_MIN_WORDS})")
    if not found:
        problems.append(
            "no depth section (add one of: " + ", ".join(sorted(_RICHNESS_SECTIONS)) + ")"
        )
    if problems:
        raise ValueError("concept body is too thin: " + "; ".join(problems))


def _git_commit_result(
    git: GitBackend | None,
    bundle: str,
    paths: list[Path],
    message: str,
    *,
    expected_branch: str | None = None,
) -> dict[str, Any] | None:
    """Commit-and-push for a completed write, or ``None`` when git mode is off.

    Never raises: a bundle outside any git repository degrades to a
    structured ``{committed: false, detail: ...}`` result. With an expected
    branch the writer undoes a failed write and marks the outcome
    ``failed: true``; callers turn that into a tool error via
    ``_raise_if_write_failed``.
    """
    if git is None:
        return None
    writer = git.writer_for(bundle)
    if writer is None:
        return {
            "committed": False,
            "pushed": False,
            "detail": "bundle is not inside a git repository (or git is unavailable)",
        }
    return writer.commit_and_push(paths, message, expected_branch=expected_branch)


def _raise_if_write_failed(outcome: dict[str, Any] | None) -> None:
    """Fail the tool call when a preview-lane write could not reach the hub."""
    if outcome and outcome.get("failed"):
        raise ValueError(f"draft write not saved: {outcome.get('detail', 'git failure')}")


def tool_create_concept(
    reg: BundleRegistry,
    bundle: BundleName,
    cid: ConceptId,
    type: ConceptType,
    title: ConceptTitle,
    description: ConceptDescription,
    body: ConceptBody,
    tags: Tags = None,
    resource: ConceptResource = None,
    timestamp: Timestamp = None,
    extra: ExtraFrontmatter = None,
    git: GitBackend | None = None,
    expected_branch: str | None = None,
    publication_profile: str | None = None,
) -> dict[str, Any]:
    """Create a concept via MCP, enforcing the richness floor.

    Forwards all recommended frontmatter (title/description/tags/resource/timestamp)
    plus arbitrary extension keys (``extra``) to ``core.templates.create_concept``.
    An explicit ``resource``/``timestamp`` arg overrides a same-named ``extra`` key.

    In draft write mode the concept additionally receives the OKF
    v0.3 trust fields ``status: draft`` and ``generated: {by: process:okf-mcp}``
    (caller-supplied status/generated values are overwritten and verified/trust
    fields are rejected), and the written
    file is committed and pushed; the git outcome is reported in the result's
    ``git`` key. A failed commit or push undoes the write and fails the call.

    With the ``hive`` publication profile a draft write must meet the profile's
    required set (``x-hive-governance`` for governed types; ``x-hive-origin`` is assigned at
    acceptance). Optional profile fields are validated when supplied, and the
    result's ``warnings`` names recommended ones that were omitted. Every
    problem is reported in one error and nothing is written.
    """
    started_at = time.monotonic()
    ok = False
    git_outcome: dict[str, Any] | None = None
    omitted: list[str] = []
    try:
        if git is not None:
            if expected_branch is None:
                raise ValueError("draft writes require an explicit expected branch")
            git.require_branch(bundle, expected_branch)
        _check_richness(body)
        extra_fm: dict[str, Any] = dict(extra) if extra else {}
        if resource is not None:
            extra_fm["resource"] = resource
        if timestamp is not None:
            extra_fm["timestamp"] = timestamp
        if git is not None:
            # Provenance for the post-hoc review workflow: MCP-authored
            # concepts stay draft until a human flips status + adds verified.
            forbidden = {"verified", "trust"} & extra_fm.keys()
            if forbidden:
                raise ValueError(
                    "draft authoring rejects caller trust fields: " + ", ".join(sorted(forbidden))
                )
            extra_fm["status"] = "draft"
            extra_fm["generated"] = {
                "by": "process:okf-mcp",
                "at": datetime.now(UTC).isoformat(),
            }
            if publication_profile == "hive":
                authored: dict[str, Any] = {"type": type, "title": title, **extra_fm}
                if description:
                    authored["description"] = description
                problems = hive_authoring_errors(authored)
                if problems:
                    raise ValueError(
                        "concept does not meet the hive publication profile: "
                        + "; ".join(problems)
                    )
                omitted = [
                    name for name in _HIVE_RECOMMENDED_FIELDS if name not in extra_fm
                ]
        path = create_concept(
            reg.get(bundle),
            cid,
            type,
            title=title,
            description=description,
            tags=tags,
            body=body,
            extra=extra_fm or None,
        )
        result: dict[str, Any] = {"created": True, "cid": cid, "path": str(path)}
        if omitted:
            result["warnings"] = [
                "recommended hive profile fields omitted: " + ", ".join(omitted)
                + " (x-hive-subject-id: reuse the id of a concept this one supersedes)"
            ]
        git_outcome = _git_commit_result(
            git,
            bundle,
            [path],
            f"okf-mcp: create concept {cid}",
            expected_branch=expected_branch,
        )
        _raise_if_write_failed(git_outcome)
        ok = True
        if git_outcome is not None:
            result["git"] = git_outcome
        return result
    finally:
        _log_tool_call(
            "create_concept",
            started_at,
            ok,
            bundle=bundle,
            cid=cid,
            type=type,
            committed=git_outcome.get("committed") if git_outcome else None,
            pushed=git_outcome.get("pushed") if git_outcome else None,
        )


def tool_init_bundle(
    reg: BundleRegistry,
    bundle: BundleName,
    okf_version: OkfVersion = "0.3",
    git: GitBackend | None = None,
    expected_branch: str | None = None,
) -> dict[str, Any]:
    """Initialize a bundle root via MCP (idempotent)."""
    started_at = time.monotonic()
    ok = False
    git_outcome: dict[str, Any] | None = None
    try:
        if git is not None:
            if expected_branch is None:
                raise ValueError("draft writes require an explicit expected branch")
            git.require_branch(bundle, expected_branch)
        path = init_bundle(reg.path(bundle), okf_version=okf_version)
        result: dict[str, Any] = {"initialized": True, "path": str(path)}
        git_outcome = _git_commit_result(
            git,
            bundle,
            [path],
            f"okf-mcp: init bundle {bundle}",
            expected_branch=expected_branch,
        )
        _raise_if_write_failed(git_outcome)
        ok = True
        if git_outcome is not None:
            result["git"] = git_outcome
        return result
    finally:
        _log_tool_call(
            "init_bundle",
            started_at,
            ok,
            bundle=bundle,
            okf_version=okf_version,
            committed=git_outcome.get("committed") if git_outcome else None,
            pushed=git_outcome.get("pushed") if git_outcome else None,
        )


def tool_sync_status(
    reg: BundleRegistry,
    git: GitBackend,
    bundle: BundleName,
    *,
    write_mode: str = "disabled",
    lane: str = "stable",
    upstream_ref: str = "origin/main",
    expected_write_branch: str | None = None,
    git_commit: bool | None = None,
    coordinator: SyncCoordinator | None = None,
) -> dict[str, Any]:
    """Report a bundle's git provenance (sha/branch/dirty) for staleness checks.

    With ``coordinator`` set, also reports the last hub-convergence outcome
    (:mod:`okf_kit.core.sync`) — the served sha this checkout last converged
    to, when, and whether that convergence hit a problem (``diverged``,
    ``dirty``, ``error``). ``served_sha``/``reconciliation`` in the base
    ``writer.status()`` result reflect the checkout's OWN tracking ref,
    which only convergence (or an explicit fetch) advances — the caller
    wiring this into ``make_server`` runs a revalidate check before this
    call, so these two views agree in practice.
    """
    if git_commit:
        write_mode = "draft"
        if lane == "stable":
            lane = "preview"
    started_at = time.monotonic()
    ok = False
    try:
        path = reg.get(bundle)
        writer = git.writer_for(bundle)
        result: dict[str, Any] = {
            "bundle": bundle,
            "path": str(path),
            "lane": lane,
            "write_mode": write_mode,
            "expected_write_branch": expected_write_branch,
            "git_commit": write_mode == "draft" if git_commit is None else git_commit,
            "tracked": writer is not None,
        }
        if writer is not None:
            result.update(writer.status(upstream_ref))
        if coordinator is not None:
            outcome = coordinator.last_outcome(bundle)
            result.update(
                outcome.to_dict()
                if outcome is not None
                else {
                    "sync_action": None,
                    "sync_lane": None,
                    "sync_branch": None,
                    "last_sync_at": None,
                    "hub_sha": None,
                    "last_sync_error": None,
                }
            )
        ok = True
        return result
    finally:
        _log_tool_call("sync_status", started_at, ok, bundle=bundle)


def tool_list_bundles(reg: BundleRegistry) -> list[dict[str, Any]]:
    """List every registered bundle name and its resolved root path."""
    started_at = time.monotonic()
    ok = False
    names: list[str] = []
    try:
        names = reg.names()
        ok = True
        out: list[dict[str, Any]] = []
        for name in names:
            root = reg.path(name)
            reason = unavailable_reason(root)
            out.append(
                {"bundle": name, "path": str(root), "available": reason is None, "reason": reason}
            )
        return out
    finally:
        _log_tool_call("list_bundles", started_at, ok, n_bundles=len(names))


def http_run_kwargs(
    host: str = "127.0.0.1",
    port: int = 4020,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    stateless: bool = False,
) -> dict[str, Any]:
    """Streamable-HTTP options for ``MCPServer.run`` (MCP 2 moved them off the constructor).

    DNS-rebinding protection is enabled only when an allowlist is supplied;
    otherwise the SDK defaults apply.

    ``stateless`` keeps no sessions, so a client that never reconnects survives a server
    restart and the SDK's idle-session timeout.
    """
    kwargs: dict[str, Any] = {"host": host, "port": port, "streamable_http_path": "/mcp"}
    if stateless:
        kwargs["stateless_http"] = True
    if allowed_hosts is not None or allowed_origins is not None:
        from mcp.server.transport_security import TransportSecuritySettings

        kwargs["transport_security"] = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(allowed_hosts or []),
            allowed_origins=list(allowed_origins or []),
        )
    return kwargs


def make_server(
    bundles: dict[str, Any] | list[tuple[str, Any]],
    *,
    write_mode: str = "disabled",
    lane: str = "stable",
    expected_write_branch: str | None = None,
    upstream_ref: str = "origin/main",
    publication_profile: str | None = None,
    bundle_publication_profiles: Mapping[str, str] | None = None,
    git_commit: bool | None = None,
    sync_branch: str | None = None,
    sync_revalidate: float = DEFAULT_REVALIDATE_SECONDS,
    refresh_route: bool = True,
    clock: Callable[[], datetime] = utc_now,
    governance_registry: Path | None = None,
) -> MCPServer:
    """Build a MCPServer server with tools + per-concept ``okf://`` resources.

    Args:
        bundles: Mapping of bundle name to bundle root path, or an ordered
            list of ``(name, path)`` pairs (the list form is required to
            detect a duplicate name — see :class:`BundleRegistry`).
        host: Bind address for HTTP/SSE transports (default loopback ``127.0.0.1``).
              Passed to :class:`MCPServer`; DNS-rebinding protection is enabled
              automatically for loopback addresses.
        port: TCP port for HTTP/SSE transports (default ``4020``, the hive OKF port band).
              Ignored in stdio mode but always forwarded to the constructor so a single
              ``make_server()`` call covers all transport choices.
        write_mode: ``disabled`` omits mutators; ``draft`` exposes them and
              commits successful writes from a preview checkout.
        lane: Authority lane reported by ``sync_status``. Draft mode requires preview.
        expected_write_branch: Required in draft mode and verified twice per write.
        upstream_ref: Canonical remote branch ref compared with the served checkout.
        publication_profile: Optional governed-publication validation dialect.
        git_commit: Deprecated compatibility alias for draft/preview mode.
        sync_branch: Hub branch this server's bundles converge to
              (:mod:`okf_kit.core.sync`) so a hub advance is picked up
              without a restart: fast-forwarded, or — preview lane only —
              safely reset past an admin rebuild. Defaults to the stable
              branch resolved from ``upstream_ref`` for the stable lane, or
              ``expected_write_branch`` for the preview lane.
        sync_revalidate: Seconds between the self-healing hub-freshness
              check every read tool call makes (0 disables it — rely
              entirely on the refresh route or an external poller).
        refresh_route: Serve ``POST /okf/refresh`` (HTTP transports only;
              a no-op under stdio) so an external trigger — a hub's
              ``reference-transaction`` hook — can request an immediate
              sync instead of waiting out ``sync_revalidate``.
    """
    if write_mode not in {"disabled", "draft"}:
        raise ValueError("write_mode must be disabled or draft")
    if lane not in {"stable", "preview"}:
        raise ValueError("lane must be stable or preview")
    if publication_profile not in {None, "hive"}:
        raise ValueError("publication_profile must be hive when configured")
    bundle_profiles = dict(bundle_publication_profiles or {})
    for profile in bundle_profiles.values():
        if profile != "hive":
            raise ValueError("bundle publication profile must be hive")
    if git_commit:
        write_mode = "draft"
        if lane == "stable":
            lane = "preview"
    upstream_ref, stable_branch = _canonical_upstream_ref(upstream_ref)
    if write_mode == "draft" and lane != "preview":
        raise ValueError("draft write mode requires the preview lane")
    if write_mode == "draft" and not expected_write_branch:
        raise ValueError("draft write mode requires expected_write_branch")
    if (
        write_mode == "draft"
        and expected_write_branch is not None
        and expected_write_branch in {"main", stable_branch}
    ):
        raise ValueError(
            "draft write mode requires a preview destination distinct from "
            f"main and upstream stable branch {stable_branch!r}"
        )
    reg = BundleRegistry(bundles, governance_registry=governance_registry)
    unknown_profile_bundles = sorted(set(bundle_profiles) - set(reg.names()))
    if unknown_profile_bundles:
        raise ValueError(
            "bundle publication profile names unknown bundle(s): "
            + ", ".join(unknown_profile_bundles)
        )

    def effective_profile(bundle: str) -> str | None:
        return bundle_profiles.get(bundle, publication_profile)

    if governance_registry is not None:
        # Eager validation: a configured but missing or invalid registry fails startup.
        reg.governance_store().model()
    git = GitBackend(reg)
    write_git = git if write_mode == "draft" else None

    # -- hub->serve convergence (okf_kit.core.sync) --------------------
    #
    # A single global branch/lane, matching upstream_ref/lane/
    # expected_write_branch above: production registers exactly one bundle
    # per process (one OKF_INSTANCES entry -> one container), so there is
    # no per-bundle divergence to account for here.
    sync_branch_resolved = sync_branch or (
        expected_write_branch if lane == "preview" and expected_write_branch else stable_branch
    )
    # refs/okf/preview-before/<ts> is where an admin rebuild (ADR-0509 F4)
    # records a preview tip it is about to move past — only the preview
    # lane is ever rewritten that way, so only it may reset onto a
    # diverged hub tip; the stable lane never resets, only fast-forwards.
    preserve_ref_globs: tuple[str, ...] = (
        ("refs/okf/preview-before/*",) if lane == "preview" else ()
    )
    sync_coordinator = SyncCoordinator()

    def _revalidate(bundle: str) -> None:
        """Self-healing backstop, called at the top of every read tool.

        A no-op for a bundle with no discoverable git remote (most test
        fixtures, or a deployment that genuinely isn't hub-backed) and for
        the common case where the last check is still fresh — see
        SyncCoordinator.revalidate_if_stale.
        """
        writer = git.writer_for(bundle)
        if writer is None:
            return
        sync_coordinator.revalidate_if_stale(
            writer,
            bundle,
            branch=sync_branch_resolved,
            lane=lane,
            preserve_ref_globs=preserve_ref_globs,
            interval=sync_revalidate,
        )

    # Sync once at construction, before any request is served, so a
    # server that starts stale (e.g. restarted for a process-breaking
    # change) doesn't wait out sync_revalidate before its first answer is
    # current.
    for _name in reg.names():
        _writer = git.writer_for(_name)
        if _writer is not None:
            sync_coordinator.sync_now(
                _writer,
                _name,
                branch=sync_branch_resolved,
                lane=lane,
                preserve_ref_globs=preserve_ref_globs,
            )

    server = MCPServer("okf")
    lane_suffix = _lane_suffix(lane, write_mode, expected_write_branch)
    # Separate suffix for the two tools that actually perform the write
    # (only ever registered below when write_mode == "draft", so this is
    # only ever computed — and only ever differs from lane_suffix — in that
    # case; see _lane_suffix's tool_writes parameter).
    write_lane_suffix = (
        _lane_suffix(lane, write_mode, expected_write_branch, tool_writes=True)
        if write_mode == "draft"
        else lane_suffix
    )

    @server.tool(
        name="search",
        title="Search concepts",
        description=_SEARCH_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _search(
        bundle: BundleName,
        query: SearchQuery,
        type: TypeFilter = None,
        tag: TagFilter = None,
        limit: SearchLimit = 20,
        metadata: MetadataFilter = None,
        cursor: SearchCursor = None,
        response_version: SearchResponseVersion = "v1",
        include_history: IncludeHistory = False,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        _revalidate(bundle)
        return tool_search(
            reg,
            bundle,
            query,
            type,
            tag,
            limit,
            metadata,
            cursor,
            response_version,
            include_history=include_history,
            clock=clock,
        )

    @server.tool(
        name="read_concept",
        title="Read concept",
        description=_READ_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _read_concept(
        bundle: BundleName,
        concept_id: ConceptId,
        depth: Depth = 0,
        token_budget: TokenBudget = 8000,
        direction: Direction = "both",
        include_history: IncludeHistory = False,
    ) -> str:
        _revalidate(bundle)
        return tool_read_concept(
            reg,
            bundle,
            concept_id,
            depth,
            token_budget,
            direction,
            include_history=include_history,
            clock=clock,
        )

    @server.tool(
        name="graph_links",
        title="Traverse graph links",
        description=_GRAPH_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _graph_links(
        bundle: BundleName,
        concept_id: ConceptId,
        direction: Direction = "both",
        relation: RelationFilter = None,
        include_history: IncludeHistory = False,
    ) -> dict[str, Any]:
        # Traverses every registered bundle (tool_graph_links walks reg.names()),
        # not only the seed bundle, so every one needs to be current.
        for _b in reg.names():
            _revalidate(_b)
        return tool_graph_links(
            reg,
            bundle,
            concept_id,
            direction,
            relation,
            include_history=include_history,
            clock=clock,
        )

    if governance_registry is not None:

        @server.tool(
            name="governing_set",
            title="Governing set for a repository",
            description=_GOVERNING_SET_DESC + lane_suffix,
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        )
        def _governing_set(
            repository: str,
            paths: list[str] | None = None,
            languages: list[str] | None = None,
            tasks: list[str] | None = None,
            cursor: str | None = None,
            limit: int = 15,
            include_history: IncludeHistory = False,
        ) -> dict[str, Any]:
            for _b in reg.names():
                _revalidate(_b)
            return tool_governing_set(
                reg,
                repository,
                paths,
                languages,
                tasks,
                cursor,
                limit,
                include_history=include_history,
                clock=clock,
            )

        @server.tool(
            name="read_governing_source",
            title="Read pinned upstream source",
            description=_READ_GOVERNING_SOURCE_DESC + lane_suffix,
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        )
        def _read_governing_source(repository: str, concept_id: ConceptId) -> dict[str, Any]:
            for _b in reg.names():
                _revalidate(_b)
            return tool_read_governing_source(reg, repository, concept_id)

    @server.tool(
        name="validate",
        title="Validate bundle",
        description=_VALIDATE_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _validate(bundle: BundleName) -> dict[str, Any]:
        _revalidate(bundle)
        return tool_validate(reg, bundle, effective_profile(bundle))

    def _create_concept(
        bundle: BundleName,
        cid: ConceptId,
        type: ConceptType,
        title: ConceptTitle,
        description: ConceptDescription,
        body: ConceptBody,
        tags: Tags = None,
        resource: ConceptResource = None,
        timestamp: Timestamp = None,
        extra: ExtraFrontmatter = None,
    ) -> dict[str, Any]:
        return tool_create_concept(
            reg,
            bundle,
            cid,
            type,
            title,
            description,
            body,
            tags,
            resource,
            timestamp,
            extra,
            git=write_git,
            expected_branch=expected_write_branch,
            publication_profile=effective_profile(bundle),
        )

    def _init_bundle(bundle: BundleName, okf_version: OkfVersion = "0.3") -> dict[str, Any]:
        return tool_init_bundle(
            reg,
            bundle,
            okf_version,
            git=write_git,
            expected_branch=expected_write_branch,
        )

    if write_mode == "draft":
        server.tool(
            name="create_concept",
            title="Create concept",
            description=_CREATE_DESC + write_lane_suffix,
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
        )(_create_concept)
        server.tool(
            name="init_bundle",
            title="Initialize bundle",
            description=_INIT_DESC + write_lane_suffix,
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        )(_init_bundle)

    @server.tool(
        name="list_bundles",
        title="List registered bundles",
        description=_LIST_BUNDLES_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _list_bundles() -> list[dict[str, Any]]:
        for _b in reg.names():
            _revalidate(_b)
        return tool_list_bundles(reg)

    @server.tool(
        name="sync_status",
        title="Bundle git provenance",
        description=_SYNC_STATUS_DESC + lane_suffix,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def _sync_status(bundle: BundleName) -> dict[str, Any]:
        _revalidate(bundle)
        return tool_sync_status(
            reg,
            git,
            bundle,
            write_mode=write_mode,
            lane=lane,
            upstream_ref=upstream_ref,
            expected_write_branch=expected_write_branch,
            git_commit=git_commit,
            coordinator=sync_coordinator,
        )

    sync_config = _SyncConfig(
        branch=sync_branch_resolved,
        lane=lane,
        preserve_ref_globs=preserve_ref_globs,
    )
    if refresh_route:
        _register_refresh_route(server, reg, git, sync_coordinator, sync_config)
    if governance_registry is not None:
        _register_governance_routes(server, reg)
    _register_resources(server, reg)
    return server


@dataclass(frozen=True)
class _SyncConfig:
    """The three :func:`make_server`-level settings a per-request sync needs.

    Bundled so :func:`_register_refresh_route` doesn't have to thread three
    separate closure variables through — not exposed outside this module.
    """

    branch: str
    lane: str
    preserve_ref_globs: tuple[str, ...]


def _register_governance_routes(server: MCPServer, reg: BundleRegistry) -> None:
    """Serve the read-only governing-set views on the MCP HTTP process."""
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import HTMLResponse

    def _history(request: Request) -> bool:
        return request.query_params.get("history") in {"1", "true"}

    async def _index(request: Request) -> HTMLResponse:
        status, body = await run_in_threadpool(
            governance_view.index_response, reg.governance_store(), history=_history(request)
        )
        return HTMLResponse(body, status_code=status)

    async def _repository(request: Request) -> HTMLResponse:
        repo = f"{request.path_params['owner']}/{request.path_params['name']}"
        status, body = await run_in_threadpool(
            governance_view.repository_response,
            reg.governance_store(),
            repo,
            history=_history(request),
        )
        return HTMLResponse(body, status_code=status)

    server.custom_route(governance_view.INDEX_PATH, methods=["GET"], name="governance_index")(_index)
    server.custom_route(
        f"{governance_view.INDEX_PATH}/{{owner}}/{{name}}",
        methods=["GET"],
        name="governance_repository",
    )(_repository)


def _register_refresh_route(
    server: MCPServer,
    reg: BundleRegistry,
    git: GitBackend,
    coordinator: SyncCoordinator,
    sync_config: _SyncConfig,
) -> None:
    """``POST /okf/refresh`` — an external trigger's fast path to convergence.

    Meant for a hub's ``reference-transaction`` hook to call immediately
    after a committed ref update, rather than every server waiting out its
    own ``--sync-revalidate`` interval. A no-op (200, ``{"synced": []}``)
    for any bundle with no discoverable git remote. Ignored under stdio
    transport (custom_route only applies to HTTP transports; MCPServer simply
    never mounts it there).

    Runs the actual git work on a worker thread (``anyio.to_thread``) so a
    slow or unreachable hub does not block the event loop other requests
    (including in-flight MCP tool calls) share.
    """
    import anyio
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    async def _refresh(request: Request) -> JSONResponse:
        synced: list[dict[str, Any]] = []
        for name in reg.names():
            writer = git.writer_for(name)
            if writer is None:
                continue
            outcome = await anyio.to_thread.run_sync(
                lambda w=writer, n=name: coordinator.sync_now(
                    w,
                    n,
                    branch=sync_config.branch,
                    lane=sync_config.lane,
                    preserve_ref_globs=sync_config.preserve_ref_globs,
                )
            )
            synced.append({"bundle": name, **outcome.to_dict()})
        return JSONResponse({"synced": synced})

    server.custom_route("/okf/refresh", methods=["POST"], name="okf_refresh")(_refresh)


_log = logging.getLogger(__name__)


def _register_resources(server: MCPServer, reg: BundleRegistry) -> None:
    """Wire ``resources/list`` and ``resources/read`` to re-scan the disk live.

    Overrides the two lowlevel MCP handlers directly (the same mechanism
    ``MCPServer._setup_handlers`` itself uses — see
    ``mcp.server.lowlevel.server.Server.list_resources``/``read_resource``)
    rather than the static per-file registration this replaced: a static
    registration is fixed at server construction, so a concept created,
    renamed or removed by a later hub sync would never show up (new) or
    would 404 (removed) without a process restart — exactly the restart
    this module exists to avoid. Reads were already effectively live (each
    registered reader re-read its file from disk on every call); this only
    extends "live" to which URIs exist at all.

    Couples to ``MCPServer._mcp_server``, a private attribute, because the
    public API has no supported way to replace ``resources/list``/
    ``resources/read`` after construction. Guarded by the ``mcp>=1.9.0,<2``
    dependency floor in pyproject.toml (a v2 is explicitly out of range);
    within 1.x this has held from 1.9 through the 1.30 series this repo's
    lockfile and MacPorts both pin. The assertion below turns a future
    breakage of that coupling into a loud startup failure instead of a
    server that silently serves an empty or stale resource list.
    """
    async def _list() -> list[MCPResource]:
        resources: list[MCPResource] = []
        now = utc_now()
        for name in reg.names():
            try:
                root = reg.get(name)
                files = [parse_concept(md, root) for md in iter_concept_files(root)]
            except BundleUnavailableError as exc:
                _log.warning("resources/list skipped member %r: %s", name, exc)
                continue
            for concept in files:
                if concept.reserved is not None:
                    continue
                if not context_mod.concept_facets(concept, now).is_current:
                    continue
                cid = concept.cid
                title_value = concept.frontmatter.get("title")
                desc_value = concept.frontmatter.get("description")
                resources.append(
                    MCPResource(
                        uri=f"okf://{name}/concepts/{cid}.md",  # type: ignore[arg-type]
                        name=title_value if isinstance(title_value, str) else cid,
                        description=desc_value if isinstance(desc_value, str) else None,
                        mime_type="text/markdown",
                    )
                )
        return resources

    async def _read(uri: Any, context: Any = None) -> list[ReadResourceContents]:
        text = str(uri)
        prefix, _, rest = text.partition("://")
        bundle, _, tail = rest.partition("/concepts/")
        if prefix != "okf" or not bundle or not tail.endswith(".md"):
            raise ResourceNotFoundError(f"not an okf concept resource: {text!r}")
        cid = tail[: -len(".md")]
        try:
            root = reg.get(bundle)
        except KeyError as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        path = resolve_cid_path(root, cid)
        if path is None:
            raise ResourceNotFoundError(f"unknown concept resource: {text!r}")
        concept = parse_concept(path, root)
        if context_mod.concept_facets(concept, utc_now()).is_current:
            text = path.read_text(encoding="utf-8")
        else:
            # Withheld: the state/successor notice, never the superseded body.
            text = context_mod.read_concept(root, cid)
        return [
            ReadResourceContents(
                content=text, mime_type="text/markdown"
            )
        ]

    # MCPServer's resources/list and resources/read handlers call these two
    # public methods, so rebinding them makes both wire and in-process paths live.
    server.list_resources = _list  # type: ignore[method-assign]
    server.read_resource = _read  # type: ignore[method-assign]


def _hit_dict(hit: Hit, currency: dict[str, Any] | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "cid": hit.cid,
        "title": hit.title,
        "type": hit.type,
        "snippet": hit.snippet,
        "score": hit.score,
    }
    if currency is not None:
        row["currency"] = currency
    return row


def _parse_bundle_arg(raw: str) -> tuple[str, str]:
    """Parse one CLI bundle argument: either ``NAME=PATH`` or a bare ``PATH``.

    A bare path is registered under its directory basename (the original
    behavior — this is why a container mounting a bundle at ``/bundle``
    registers it as the not-very-meaningful name ``bundle``). ``NAME=PATH``
    lets a deployment give the bundle a real name independent of its mount
    point. Splitting on the first ``=`` is a convention, not a hard
    guarantee: ``=`` *is* a legal character in a POSIX path (though rare in
    practice for deployment mount points), so a bare path containing ``=``
    would be misparsed as ``NAME=PATH``. Bundles are expected to be named
    without ``=`` in this deployment; a directory that genuinely needs one
    should use the explicit ``NAME=PATH`` form to disambiguate.
    """
    if "=" in raw:
        name, _, path = raw.partition("=")
        name = name.strip()
        path = path.strip()
        if not name or not path:
            raise ValueError(f"invalid NAME=PATH bundle argument: {raw!r}")
        return name, path
    return Path(raw).name, raw


def main(argv: list[str] | None = None) -> int:
    import argparse

    _TRANSPORT_ALIASES = {"http": "streamable-http"}

    parser = argparse.ArgumentParser(
        prog="okf-mcp",
        description=(
            "OKF MCP server. Each bundle argument is either a bare directory path "
            "(registered under its directory basename) or an explicit NAME=PATH to name "
            "it independently of its mount point/directory name. "
            "Use --transport to select stdio (default), streamable-http, or sse."
        ),
    )
    parser.add_argument(
        "bundles",
        nargs="+",
        help=(
            "Bundle directories to serve — PATH (registered by directory basename) or "
            "NAME=PATH (registered under an explicit name)."
        ),
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "http", "streamable-http", "sse"],
        help=(
            "Transport to use: stdio (default), streamable-http (or alias http), sse. "
            "HTTP transports bind --host:--port (loopback by default)."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for HTTP/SSE transports (default 127.0.0.1 — loopback only).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=4020,
        help="Port for HTTP/SSE transports (default 4020 — hive OKF port band).",
    )
    parser.add_argument(
        "--stateless-http",
        action="store_true",
        help=(
            "Keep no client sessions (streamable-http only). Clients that open one session "
            "and never reconnect then survive idle periods and server restarts."
        ),
    )
    parser.add_argument(
        "--write-mode",
        choices=["disabled", "draft"],
        default="disabled",
        help=(
            "Write policy: disabled omits mutating tools; draft exposes reviewed-preview authoring."
        ),
    )
    parser.add_argument(
        "--lane",
        choices=["stable", "preview"],
        default="stable",
        help="Authority lane reported by sync_status; draft writes require preview.",
    )
    parser.add_argument(
        "--expected-write-branch",
        help=(
            "Required with draft mode; must name a preview branch distinct from main and "
            "the upstream stable branch. Every write verifies it before mutation and "
            "pushes explicitly to that preview ref."
        ),
    )
    parser.add_argument(
        "--upstream-ref",
        default="origin/main",
        help=(
            "Canonical remote branch ref used for reconciliation: REMOTE/BRANCH or "
            "refs/remotes/REMOTE/BRANCH (default origin/main). Git revision expressions "
            "and raw object IDs are rejected."
        ),
    )
    parser.add_argument(
        "--publication-profile",
        choices=["hive"],
        default=None,
        help="Optional governed-publication validation profile.",
    )
    parser.add_argument(
        "--bundle-publication-profile",
        action="append",
        default=[],
        metavar="BUNDLE=PROFILE",
        help="Per-bundle governed-publication profile (repeatable; PROFILE is hive).",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="Allowed Host header value (repeatable); enables DNS-rebinding protection.",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="Allowed Origin header value (repeatable); enables DNS-rebinding protection.",
    )
    parser.add_argument(
        "--git-commit",
        action="store_true",
        help=(
            "DEPRECATED alias for --write-mode draft --lane preview; also requires "
            "--expected-write-branch. Commit and push each "
            "successful write (create_concept, init_bundle) into the "
            "git repository containing the bundle; MCP-created concepts get status: draft + "
            "generated: process:okf-mcp trust fields. Writes are all or nothing, as with "
            "--write-mode draft: a failed commit or push rolls the write back and fails "
            "the tool call."
        ),
    )
    parser.add_argument(
        "--sync-branch",
        default=None,
        help=(
            "Hub branch this server's bundles converge to on every request (see "
            "--sync-revalidate) and on the refresh route, without a restart. Defaults "
            "to the stable branch resolved from --upstream-ref for --lane stable, or "
            "--expected-write-branch for --lane preview."
        ),
    )
    parser.add_argument(
        "--sync-revalidate",
        type=float,
        default=DEFAULT_REVALIDATE_SECONDS,
        help=(
            "Seconds between the self-healing hub-freshness check every read tool call "
            f"makes (default {DEFAULT_REVALIDATE_SECONDS:g}). 0 disables it."
        ),
    )
    parser.add_argument(
        "--no-refresh-route",
        dest="refresh_route",
        action="store_false",
        help=(
            "Disable POST /okf/refresh (HTTP transports only). By default a hub's "
            "reference-transaction hook can POST there for an immediate sync."
        ),
    )
    parser.add_argument(
        "--governance-registry",
        type=Path,
        default=None,
        metavar="PATH",
        help="central governance registry (repositories.json); enables governing_set and /governance views",
    )
    args = parser.parse_args(argv)
    transport: str = _TRANSPORT_ALIASES.get(args.transport, args.transport)
    bundles = [_parse_bundle_arg(b) for b in args.bundles]
    if args.git_commit:
        print(
            "warning: --git-commit is deprecated; use --write-mode draft --lane preview "
            "--expected-write-branch BRANCH",
            file=sys.stderr,
        )
    server = make_server(
        bundles,
        write_mode=args.write_mode,
        lane=args.lane,
        expected_write_branch=args.expected_write_branch,
        upstream_ref=args.upstream_ref,
        publication_profile=args.publication_profile,
        bundle_publication_profiles=_parse_bundle_profiles(parser, args.bundle_publication_profile),
        git_commit=True if args.git_commit else None,
        sync_branch=args.sync_branch,
        sync_revalidate=args.sync_revalidate,
        refresh_route=args.refresh_route,
        governance_registry=args.governance_registry,
    )
    if transport == "streamable-http":
        server.run(
            transport="streamable-http",
            **http_run_kwargs(
                args.host,
                args.port,
                args.allowed_host or None,
                args.allowed_origin or None,
                stateless=args.stateless_http,
            ),
        )
    else:
        server.run(transport=transport)  # type: ignore[arg-type]
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
