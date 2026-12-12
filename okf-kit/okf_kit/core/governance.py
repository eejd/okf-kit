"""Governing-set resolution over a central repository-binding registry.

Stdlib-only: this module is packed into offline snapshots, so it must not
import ``yaml`` or the concept parser. The MCP layer supplies member loaders
that return frontmatter and content digests.

Registry file (``governance/repositories.json``)::

    {"schema_version": "1", "repositories": [...], "bindings": [...]}

Selectors are OR within a field, AND across supplied fields; a missing field
is unrestricted. No "most specific wins" ordering exists: every applicable
current binding is returned, sorted by canonical URI.
"""

from __future__ import annotations

import base64
import datetime as dt
import fnmatch
import hashlib
import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from okf_kit.core.currency import Facets, TimeError, evaluate, parse_time

SCHEMA_VERSION = "1"
SCOPES = frozenset({"upstream-owned", "repo-owned", "hive-wide", "guideline", "personal"})
OWNERSHIP = frozenset({"owned", "upstream-owned"})
TREATMENTS = frozenset({"centralize", "upstream-reference", "native-central", "historical"})
SELECTOR_FIELDS = frozenset({"repositories", "paths", "languages", "tasks"})
DEFAULT_LIMIT = 15
MAX_LIMIT = 100

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_URI_RE = re.compile(r"^okf://([^/]+)/concepts/(.+)\.md$")
_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


class GovernanceError(ValueError):
    """Explicit governance failure. ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Repository:
    repo: str
    aliases: tuple[str, ...]
    ownership: str
    upstream: str | None
    visibility: str
    frozen_sha: str | None
    treatment: str


@dataclass(frozen=True)
class Binding:
    id: str
    bundle: str
    cid: str
    scope: str
    summary: str
    repositories: frozenset[str] | None
    paths: tuple[str, ...] | None
    languages: frozenset[str] | None
    tasks: frozenset[str] | None
    overrides: tuple[str, ...]
    conflicts_with: tuple[str, ...]

    @property
    def conditional(self) -> bool:
        return self.paths is not None or self.languages is not None or self.tasks is not None


@dataclass(frozen=True)
class Registry:
    digest: str
    repositories: tuple[Repository, ...]
    bindings: tuple[Binding, ...]


@dataclass(frozen=True)
class Member:
    """A concept as seen by the resolver. ``frontmatter`` is None when unparseable."""

    frontmatter: Mapping[str, Any] | None
    digest: str


def _invalid(message: str) -> GovernanceError:
    return GovernanceError("registry-invalid", message)


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise _invalid(f"{where} must be a list of non-empty strings")
    return tuple(value)


def check_repo_name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _REPO_RE.match(value) or value in (".", ".."):
        raise _invalid(f"{where} must be a canonical owner/name, got {value!r}")
    return value


def check_relative_path(value: str, where: str) -> str:
    """Repo-relative POSIX path or glob: no absolute, no ``..``, no backslash."""
    if not value or value.startswith("/") or "\\" in value:
        raise GovernanceError("invalid-selector", f"{where}: path must be repo-relative POSIX: {value!r}")
    segments = value.split("/")
    if any(seg in ("", "..") for seg in segments):
        raise GovernanceError("invalid-selector", f"{where}: path has empty or '..' segment: {value!r}")
    return value


def parse_uri(value: Any, where: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise _invalid(f"{where} must be a concept URI string")
    m = _URI_RE.match(value)
    if not m:
        raise _invalid(f"{where} must match okf://<bundle>/concepts/<cid>.md: {value!r}")
    bundle, cid = m.group(1), m.group(2)
    if not all(_SEG_RE.match(seg) for seg in cid.split("/")):
        raise _invalid(f"{where} has an invalid concept id: {value!r}")
    return bundle, cid


def _parse_repository(raw: Any) -> Repository:
    if not isinstance(raw, dict):
        raise _invalid("repository row must be an object")
    repo = check_repo_name(raw.get("repo"), "repository.repo")
    aliases = _str_list(raw.get("aliases", []), f"{repo}.aliases")
    ownership = raw.get("ownership")
    if ownership not in OWNERSHIP:
        raise _invalid(f"{repo}.ownership must be one of {sorted(OWNERSHIP)}")
    upstream_raw = raw.get("upstream")
    upstream: str | None = None
    if upstream_raw is not None:
        if not isinstance(upstream_raw, dict):
            raise _invalid(f"{repo}.upstream must be an object or null")
        upstream = check_repo_name(upstream_raw.get("repo"), f"{repo}.upstream.repo")
    treatment = raw.get("treatment")
    if treatment not in TREATMENTS:
        raise _invalid(f"{repo}.treatment must be one of {sorted(TREATMENTS)}")
    # A historical row governs nothing: its source may be unreachable (blocked or removed), so it
    # carries neither an upstream identity nor a frozen revision.
    historical = treatment == "historical"
    if ownership == "upstream-owned" and upstream is None and not historical:
        raise _invalid(f"{repo}: upstream-owned rows need upstream identity")
    frozen = raw.get("frozen_sha")
    if historical and frozen is None:
        frozen = None
    elif not isinstance(frozen, str) or not _HEX40_RE.match(frozen):
        raise _invalid(f"{repo}.frozen_sha must be a full lowercase 40-hex SHA")
    visibility = raw.get("visibility")
    if historical and visibility is None:
        visibility = "unknown"
    elif not isinstance(visibility, str) or not visibility:
        raise _invalid(f"{repo}.visibility must be a non-empty string")
    return Repository(repo, aliases, ownership, upstream, visibility, frozen, treatment)


def _parse_binding(raw: Any) -> Binding:
    if not isinstance(raw, dict):
        raise _invalid("binding row must be an object")
    uri = raw.get("id")
    bundle, cid = parse_uri(uri, "binding.id")
    scope = raw.get("scope")
    if scope not in SCOPES:
        raise _invalid(f"{uri}: scope must be one of {sorted(SCOPES)}")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise _invalid(f"{uri}: summary must be non-empty")
    selectors = raw.get("selectors", {})
    if not isinstance(selectors, dict) or not set(selectors) <= SELECTOR_FIELDS:
        raise _invalid(f"{uri}: selectors may only contain {sorted(SELECTOR_FIELDS)}")
    repos = paths = langs = tasks = None
    if "repositories" in selectors:
        repos = frozenset(check_repo_name(r, f"{uri}.selectors.repositories") for r in _str_list(selectors["repositories"], f"{uri}.selectors.repositories"))
    if "paths" in selectors:
        paths = tuple(check_relative_path(p, f"{uri}.selectors.paths") for p in _str_list(selectors["paths"], f"{uri}.selectors.paths"))
    if "languages" in selectors:
        langs = frozenset(_str_list(selectors["languages"], f"{uri}.selectors.languages"))
    if "tasks" in selectors:
        tasks = frozenset(_str_list(selectors["tasks"], f"{uri}.selectors.tasks"))
    overrides = _str_list(raw.get("overrides", []), f"{uri}.overrides")
    conflicts = _str_list(raw.get("conflicts_with", []), f"{uri}.conflicts_with")
    return Binding(uri, bundle, cid, scope, summary, repos, paths, langs, tasks, overrides, conflicts)


def _check_override_graph(bindings: Mapping[str, Binding]) -> None:
    """Targets exist, cycles are rejected, and non-upstream may not override upstream."""
    for b in bindings.values():
        for target in b.overrides:
            if target not in bindings:
                raise _invalid(f"{b.id}: overrides missing target {target}")
            if bindings[target].scope == "upstream-owned" and b.scope != "upstream-owned":
                raise _invalid(f"{b.id}: {b.scope} binding may not override upstream-owned {target}")
        for target in b.conflicts_with:
            if target not in bindings:
                raise _invalid(f"{b.id}: conflicts_with missing target {target}")
    state: dict[str, int] = {}

    def visit(node: str) -> None:
        state[node] = 1
        for nxt in bindings[node].overrides:
            if state.get(nxt) == 1:
                raise _invalid(f"override cycle through {nxt}")
            if nxt not in state:
                visit(nxt)
        state[node] = 2

    for node in bindings:
        if node not in state:
            visit(node)


def parse_registry(raw: bytes) -> Registry:
    """Validate a registry document. Any violation raises ``registry-invalid``."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid(f"not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise _invalid(f"schema_version must be {SCHEMA_VERSION!r}")
    repo_rows = data.get("repositories")
    binding_rows = data.get("bindings")
    if not isinstance(repo_rows, list) or not isinstance(binding_rows, list):
        raise _invalid("repositories and bindings must be lists")
    repositories = tuple(_parse_repository(r) for r in repo_rows)
    seen: dict[str, str] = {}
    for row in repositories:
        for name in (row.repo, *row.aliases):
            key = name.casefold()
            if key in seen and seen[key] != row.repo:
                raise _invalid(f"name {name!r} claimed by {seen[key]} and {row.repo}")
            seen[key] = row.repo
        if len({r.repo.casefold() for r in repositories}) != len(repositories):
            raise _invalid("duplicate repository row")
    bindings: dict[str, Binding] = {}
    for raw_b in binding_rows:
        b = _parse_binding(raw_b)
        if b.id in bindings:
            raise _invalid(f"duplicate binding {b.id}")
        bindings[b.id] = b
    known = {r.repo for r in repositories}
    for b in bindings.values():
        if b.repositories is not None and not b.repositories <= known:
            raise _invalid(f"{b.id}: unknown repository selector {sorted(b.repositories - known)}")
    _check_override_graph(bindings)
    digest = hashlib.sha256(raw).hexdigest()
    return Registry(digest, repositories, tuple(sorted(bindings.values(), key=lambda b: b.id)))


def glob_match(pattern: str, path: str) -> bool:
    """Recursive POSIX glob: ``**`` matches zero or more segments."""
    return _segments_match(pattern.split("/"), path.split("/"))


def _segments_match(pat: list[str], segs: list[str]) -> bool:
    if not pat:
        return not segs
    head, rest = pat[0], pat[1:]
    if head == "**":
        return any(_segments_match(rest, segs[i:]) for i in range(len(segs) + 1))
    if not segs:
        return False
    return fnmatch.fnmatchcase(segs[0], head) and _segments_match(rest, segs[1:])


def _query_path(value: Any, field_name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise GovernanceError("invalid-selector", f"{field_name} must be a non-empty list")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise GovernanceError("invalid-selector", f"{field_name} entries must be strings")
        out.append(check_relative_path(item, field_name))
    return tuple(out)


def _query_tokens(value: Any, field_name: str) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise GovernanceError("invalid-selector", f"{field_name} must be a non-empty list of strings")
    return frozenset(value)


def _future_deadline(meta: Mapping[str, Any], now: dt.datetime) -> dt.datetime | None:
    best: dt.datetime | None = None
    for key in ("stale_after", "x-hive-valid-until"):
        raw = meta.get(key)
        if raw is None:
            continue
        try:
            when = parse_time(raw)
        except TimeError:
            continue
        if when > now and (best is None or when < best):
            best = when
    return best


def _facets(member: Member, now: dt.datetime) -> Facets:
    if member.frontmatter is None:
        return Facets("invalid", "frontmatter-error", False, False, None)
    return evaluate(member.frontmatter, now)


def _encode_cursor(revision: str, query: str, offset: int) -> str:
    payload = json.dumps({"r": revision, "q": query, "o": offset}, sort_keys=True).encode()
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_cursor(cursor: str, revision: str, query: str) -> int:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        offset = data["o"]
        rev, qsig = data["r"], data["q"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise GovernanceError("invalid-cursor", "cursor is not a governing-set cursor") from exc
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise GovernanceError("invalid-cursor", "cursor offset is invalid")
    if rev != revision:
        raise GovernanceError("cursor-revision-mismatch", f"cursor was issued for revision {rev}; current is {revision}")
    if qsig != query:
        raise GovernanceError("invalid-cursor", "cursor was issued for a different query")
    return offset


@dataclass(frozen=True)
class Model:
    """A validated registry bound to one knowledge revision."""

    registry: Registry
    members: Mapping[tuple[str, str], Member | None]
    revision: str
    by_id: Mapping[str, Binding]
    by_repo: Mapping[str, Repository]
    aliases: Mapping[str, str]


LocateFn = Callable[[str, str], Path | None]
LoadFn = Callable[[str, str], Member | None]
RootFn = Callable[[str], Path | None]


class GovernanceStore:
    """Caches the validated model; revalidates by registry content and member stat."""

    def __init__(self, path: Path, *, locate: LocateFn, load: LoadFn, root_of: RootFn) -> None:
        self.path = Path(path)
        self._locate = locate
        self._load = load
        self._root_of = root_of
        self._lock = threading.Lock()
        self._model: Model | None = None
        self._stamps: dict[tuple[str, str], tuple[int, int, int] | None] = {}

    def _stamp(self, key: tuple[str, str]) -> tuple[int, int, int] | None:
        located = self._locate(*key)
        if located is None:
            return None
        try:
            st = located.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def model(self) -> Model:
        with self._lock:
            try:
                raw = self.path.read_bytes()
            except OSError as exc:
                raise GovernanceError("registry-unavailable", f"cannot read {self.path}: {exc}") from exc
            digest = hashlib.sha256(raw).hexdigest()
            cached = self._model
            if cached is not None and cached.registry.digest == digest and all(
                self._stamp(k) == self._stamps.get(k) for k in self._stamps
            ):
                return cached
            registry = parse_registry(raw)
            members: dict[tuple[str, str], Member | None] = {}
            stamps: dict[tuple[str, str], tuple[int, int, int] | None] = {}
            for b in registry.bindings:
                key = (b.bundle, b.cid)
                if key in members:
                    continue
                members[key] = self._load(*key)
                stamps[key] = self._stamp(key)
            rows = [
                [bid, None if members[(b.bundle, b.cid)] is None else members[(b.bundle, b.cid)].digest]
                for b in registry.bindings
                for bid in [b.id]
            ]
            revision = hashlib.sha256(
                json.dumps([registry.digest, rows], sort_keys=True).encode("utf-8")
            ).hexdigest()
            aliases: dict[str, str] = {}
            for row in registry.repositories:
                aliases[row.repo.casefold()] = row.repo
                for alias in row.aliases:
                    aliases[alias.casefold()] = row.repo
            model = Model(
                registry=registry,
                members=members,
                revision=revision,
                by_id={b.id: b for b in registry.bindings},
                by_repo={r.repo: r for r in registry.repositories},
                aliases=aliases,
            )
            self._model = model
            self._stamps = stamps
            return model

    def resolve_repository(self, model: Model, name: Any) -> Repository:
        if not isinstance(name, str) or not name.strip():
            raise GovernanceError("unknown-repository", "repository must be a non-empty string")
        q = name.strip().casefold()
        matches = [r for r in model.registry.repositories if r.repo.casefold() == q or q in {a.casefold() for a in r.aliases}]
        if len(matches) > 1:
            raise GovernanceError("ambiguous-repository", f"{name!r} matches {[m.repo for m in matches]}")
        if len(matches) == 1:
            row = matches[0]
        else:
            if "/" not in q:
                same = [r.repo for r in model.registry.repositories if r.repo.split("/", 1)[1].casefold() == q]
                if len(same) > 1:
                    raise GovernanceError("ambiguous-repository", f"basename {name!r} is shared by {same}")
            raise GovernanceError("unknown-repository", f"no registered repository {name!r}")
        if row.treatment == "historical":
            raise GovernanceError("not-governing-repository", f"{row.repo} is historical and has no governing set")
        return row

    def governing_set(
        self,
        repository: Any,
        *,
        paths: Any = None,
        languages: Any = None,
        tasks: Any = None,
        cursor: str | None = None,
        limit: Any = DEFAULT_LIMIT,
        include_history: bool = False,
        now: dt.datetime,
    ) -> dict[str, Any]:
        model = self.model()
        row = self.resolve_repository(model, repository)
        q_paths = _query_path(paths, "paths")
        q_langs = _query_tokens(languages, "languages")
        q_tasks = _query_tokens(tasks, "tasks")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise GovernanceError("invalid-argument", f"limit must be an integer 1..{MAX_LIMIT}")
        signature = hashlib.sha256(
            json.dumps(
                {
                    "repo": row.repo,
                    "paths": list(q_paths) if q_paths else None,
                    "languages": sorted(q_langs) if q_langs else None,
                    "tasks": sorted(q_tasks) if q_tasks else None,
                    "include_history": include_history,
                    "limit": limit,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        offset = 0 if cursor is None else _decode_cursor(cursor, model.revision, signature)

        candidates: list[Binding] = []
        conditional_total = 0
        for b in model.registry.bindings:
            if b.repositories is not None and row.repo not in b.repositories:
                continue
            if _matches(b, q_paths, q_langs, q_tasks):
                candidates.append(b)
            elif b.conditional:
                conditional_total += 1
        applicable_ids = {b.id for b in candidates}
        removed = {target for b in candidates for target in b.overrides if target in applicable_ids}
        kept = [b for b in candidates if b.id not in removed]

        unavailable: list[dict[str, str]] = []
        current: list[dict[str, Any]] = []
        included_ids: set[str] = set()
        non_current_hidden = 0
        next_deadline: dt.datetime | None = None
        for b in sorted(kept, key=lambda x: x.id):
            member = model.members.get((b.bundle, b.cid))
            if member is None:
                reason = "bundle-unavailable" if self._root_of(b.bundle) is None else "missing-source"
                unavailable.append({"id": b.id, "reason": reason})
                continue
            facets = _facets(member, now)
            if not facets.is_current and not include_history:
                non_current_hidden += 1
                continue
            meta = member.frontmatter or {}
            deadline = _future_deadline(meta, now) if facets.is_current else None
            if deadline is not None and (next_deadline is None or deadline < next_deadline):
                next_deadline = deadline
            included_ids.add(b.id)
            current.append(_item(b, member, facets))

        conflicts: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for b in kept:
            if b.id not in included_ids:
                continue
            for other in b.conflicts_with:
                if other in included_ids:
                    pair = tuple(sorted((b.id, other)))
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        conflicts.append({"ids": list(pair), "reason": "conflicts_with"})

        page = current[offset : offset + limit]
        next_cursor = _encode_cursor(model.revision, signature, offset + limit) if offset + limit < len(current) else None
        mode = "query" if (q_paths or q_langs or q_tasks) else "startup"
        return {
            "schema_version": SCHEMA_VERSION,
            "repository": row.repo,
            "revision": model.revision,
            "mode": mode,
            "include_history": include_history,
            "items": page,
            "total": len(current),
            "next_cursor": next_cursor,
            "conditional_total": conditional_total,
            "non_current_hidden": non_current_hidden,
            "next_deadline": next_deadline.isoformat() if next_deadline else None,
            "conflicts": conflicts,
            "unavailable_members": unavailable,
        }

    def read_source(self, repository: Any, concept_id: Any) -> dict[str, Any]:
        model = self.model()
        row = self.resolve_repository(model, repository)
        if not isinstance(concept_id, str) or not concept_id.startswith("okf://"):
            raise GovernanceError("source-rejected", "concept_id must be a registered okf:// concept URI")
        binding = model.by_id.get(concept_id)
        if binding is None:
            raise GovernanceError("unknown-source", f"no registered binding {concept_id}")
        if binding.scope != "upstream-owned":
            raise GovernanceError("source-rejected", "only upstream-owned bindings have source pointers")
        if binding.repositories is None or row.repo not in binding.repositories:
            raise GovernanceError("source-rejected", f"{concept_id} is not registered for {row.repo}")
        member = model.members.get((binding.bundle, binding.cid))
        if member is None or member.frontmatter is None:
            raise GovernanceError("source-missing", f"{concept_id} has no readable concept")
        origin = member.frontmatter.get("x-hive-origin")
        if not isinstance(origin, dict) or not isinstance(origin.get("path"), str):
            raise GovernanceError("source-missing", f"{concept_id} has no x-hive-origin pointer")
        sources = member.frontmatter.get("sources")
        resource = None
        if isinstance(sources, list) and sources and isinstance(sources[0], dict):
            resource = sources[0].get("resource")
        if not isinstance(resource, str):
            raise GovernanceError("source-missing", f"{concept_id} has no sources[].resource")
        check_relative_path(resource, "resource")
        root = self._root_of(binding.bundle)
        if root is None:
            raise GovernanceError("registry-unavailable", f"bundle {binding.bundle} is unavailable")
        root_resolved = root.resolve()
        target = root / resource
        if target.is_symlink() or not target.is_file():
            raise GovernanceError("source-missing", f"{resource} is not a regular file in the bundle")
        resolved = target.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise GovernanceError("source-rejected", "resource escapes the bundle root") from exc
        data = resolved.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        expected = str(origin.get("digest", ""))
        if expected.removeprefix("sha256:") != digest.removeprefix("sha256:"):
            raise GovernanceError("source-digest-mismatch", f"{resource} digest {digest} != pinned {expected}")
        out: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "repository": row.repo,
            "id": concept_id,
            "upstream": {
                "repo": origin.get("repo"),
                "path": origin.get("path"),
                "commit": origin.get("commit"),
                "digest": digest,
                "captured_at": origin.get("captured_at"),
            },
            "content_base64": base64.b64encode(data).decode("ascii"),
        }
        try:
            out["content"] = data.decode("utf-8")
        except UnicodeDecodeError:
            out["content"] = None
        return out


def _matches(b: Binding, paths: tuple[str, ...] | None, langs: frozenset[str] | None, tasks: frozenset[str] | None) -> bool:
    if b.paths is not None:
        if not paths or not any(glob_match(p, q) for p in b.paths for q in paths):
            return False
    if b.languages is not None and (not langs or not (b.languages & langs)):
        return False
    if b.tasks is not None and (not tasks or not (b.tasks & tasks)):
        return False
    return True


def _item(b: Binding, member: Member, facets: Facets) -> dict[str, Any]:
    meta = member.frontmatter or {}
    origin = meta.get("x-hive-origin")
    source: dict[str, Any] = {"uri": b.id, "bundle": b.bundle, "cid": b.cid}
    if isinstance(origin, dict):
        source["origin"] = origin
    return {
        "id": b.id,
        "summary": b.summary,
        "scope": b.scope,
        "class": meta.get("class"),
        "currency": facets.as_currency(),
        "trust": {"generated": meta.get("generated"), "verified": meta.get("verified")},
        "digest": member.digest,
        "source": source,
    }


def registry_bindings_for(model: Model, repo: str) -> list[Binding]:
    """Every binding whose repository selector names ``repo`` (for the view)."""
    return [b for b in model.registry.bindings if b.repositories is not None and repo in b.repositories]


__all__ = [
    "Binding",
    "GovernanceError",
    "GovernanceStore",
    "Member",
    "Model",
    "Registry",
    "Repository",
    "glob_match",
    "parse_registry",
    "registry_bindings_for",
]
