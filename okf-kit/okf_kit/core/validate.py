"""OKF v0.3 conformance validation (SPEC §11; REQ-BM-04, REQ-API-01..04).

Walks a bundle, classifies every ``.md`` into errors / warnings / info, and
returns a :class:`Report`. The validator is the *only* judge — the parser is
permissive and never raises; this module turns parse diagnostics into
conformance findings.

Severity policy:
- **errors** (block conformance): missing/unparseable frontmatter, empty
  ``type``, malformed reserved files.
- **warnings**: missing recommended fields (``title``/``description``), broken
  internal links.
- **info**: extension frontmatter keys (aggregated one finding per distinct
  key, not one per concept — a bundle that leans on extension keys
  everywhere, as a dialect layer typically does, would otherwise emit one
  finding per key per concept and bury the handful of findings that
  actually need a human's attention), nested ``index.md`` carrying
  frontmatter (a forward-compat sub-bundle marker — NOT an error), missing
  or mismatched ``okf_version``, empty bundles.

v0.3 recognizes the v0.2 known frontmatter keys, all optional and none validated
beyond presence — per the spec's own permissive-conformance rule, consumers
MUST NOT reject a concept for a missing optional family (provenance, trust,
lifecycle, computation), so this validator does not shape-check
``generated``/``verified``/``sources`` beyond "known key, not an extension":
``status`` (draft/stable/deprecated lifecycle marker — SPEC §5.4),
``stale_after`` (staleness date — SPEC §5.5), ``sources`` (provenance list —
SPEC §5.1), ``generated``/``verified`` (trust fields — SPEC §5.2; trust-tier
derivation from ``verified`` — SPEC §5.3).
The v0.1 ``timestamp`` field remains recognized for backward compatibility
even though v0.2 introduced ``generated.at`` for the same purpose.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from okf_kit.core.links import broken_links, cid_segments_valid, iter_concept_files
from okf_kit.core.parse import parse_concept

_KNOWN_FRONTMATTER_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "resource",
        "tags",
        "timestamp",
        "okf_version",
        # OKF v0.2+ additions (SPEC §5), current under v0.3:
        "status",
        "stale_after",
        "sources",
        "generated",
        "verified",
    }
)
# How many example concept ids to attach to an aggregated extension-key finding.
_MAX_EXTENSION_KEY_EXAMPLES = 3
# Warn only on the human-facing recommended fields; resource/tags/timestamp are
# intentionally optional (often legitimately absent) and stay silent.
_RECOMMENDED_WARN_FIELDS = ("title", "description")
_SUPPORTED_OKF_VERSION = "0.3"


@dataclass
class Finding:
    severity: str  # 'error' | 'warning' | 'info'
    code: str
    message: str
    cid: str | None = None
    path: Path | None = None


@dataclass
class Report:
    errors: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)
    info: list[Finding] = field(default_factory=list)
    publication_errors: list[Finding] = field(default_factory=list)
    profile: str | None = None

    @property
    def conformant(self) -> bool:
        return not self.errors

    @property
    def publishable(self) -> bool:
        return self.conformant and not self.publication_errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "conformant": self.conformant,
            "publishable": self.publishable,
            "profile": self.profile,
            "errors": [vars(f) for f in self.errors],
            "publication_errors": [vars(f) for f in self.publication_errors],
            "warnings": [vars(f) for f in self.warnings],
            "info": [vars(f) for f in self.info],
        }


def validate_bundle(root: Path, profile: str | None = None) -> Report:
    """Validate every ``.md`` under ``root`` against OKF v0.3 conformance."""
    if profile not in {None, "hive"}:
        raise ValueError("unknown publication profile")
    root = Path(root).resolve()
    report = Report(profile=profile)
    concept_count = 0
    root_okf_version: str | None = None
    root_index_seen = False
    extension_key_counts: Counter[str] = Counter()
    extension_key_examples: dict[str, list[str]] = {}

    for md in iter_concept_files(root):
        concept = parse_concept(md, root)
        rel = md.relative_to(root).as_posix()

        if concept.reserved == "index":
            if rel == "index.md":
                root_index_seen = True
                root_okf_version = concept.frontmatter.get("okf_version")
                for key in concept.frontmatter:
                    if key != "okf_version":
                        report.info.append(
                            Finding("info", "index-extra-key",
                                    f"root index.md has unexpected frontmatter key '{key}'",
                                    None, md)
                        )
            elif concept.frontmatter:
                # Forward-compat: a nested index.md carrying frontmatter is the
                # likely sub-bundle marker — info, not error (design §14).
                report.info.append(
                    Finding("info", "nested-index-frontmatter",
                            "nested index.md carries frontmatter (possible sub-bundle marker)",
                            concept.cid, md)
                )
            if concept.frontmatter_error:
                report.errors.append(
                    Finding("error", "frontmatter-invalid", concept.frontmatter_error,
                            concept.cid, md)
                )
            continue

        if concept.reserved == "log":
            if concept.frontmatter_error:
                report.errors.append(
                    Finding("error", "frontmatter-invalid", concept.frontmatter_error,
                            concept.cid, md)
                )
            elif concept.frontmatter:
                report.info.append(
                    Finding("info", "log-frontmatter", "log.md carries frontmatter",
                            concept.cid, md)
                )
            continue

        concept_count += 1
        _check_concept(report, concept, extension_key_counts, extension_key_examples)
        if profile == "hive":
            _check_hive_publication(report, concept)

    for key, count in sorted(extension_key_counts.items()):
        examples = extension_key_examples.get(key, [])[:_MAX_EXTENSION_KEY_EXAMPLES]
        suffix = f" (e.g. {', '.join(examples)})" if examples else ""
        report.info.append(
            Finding(
                "info",
                "extension-key",
                f"extension frontmatter key '{key}' used on {count} concept(s){suffix}",
            )
        )

    if concept_count == 0:
        report.info.append(Finding("info", "empty-bundle", "bundle has no concept files"))

    _check_okf_version(report, root, root_index_seen, root_okf_version)
    if profile == "hive":
        report.publication_errors.append(
            Finding(
                "error",
                "hive-external-publication-required",
                "Hive profile v"
                f"{_HIVE_PROFILE_SCHEMA_VERSION} concept metadata was checked, but "
                "publishability also requires the knowledge-hive portfolio validator to "
                "verify migration-manifest provenance, unique current authority across "
                "bundles, and graph connectivity",
            )
        )
    return report


_HIVE_PROFILE_SCHEMA_VERSION = "3"
_HIVE_PROFILE_SCHEMA = json.loads(
    (
        Path(__file__).with_name("schemas")
        / "hive-publication-profile.v3.schema.json"
    ).read_text(encoding="utf-8")
)


# Bare spellings retired by the v0.3 Hive dialect (their x-hive-* replacements
# are in the profile). Schema-level extras are permissive, so retirement is a
# Hive policy check rather than a schema property.
_RETIRED_BARE_HIVE_KEYS = frozenset(
    {
        "governance",
        "implementation",
        "applicability",
        "hive",
        "owner_repo",
        "subject_id",
        "authority",
        "origin",
        "related",
        "governs",
        "implements",
        "depends-on",
        "evidence-for",
        "supersedes",
    }
)


def _retired_bare_key_messages(frontmatter: dict[str, Any]) -> list[str]:
    return [
        f"$.{key}: retired bare Hive key; use x-hive-{key.replace('_', '-')}"
        for key in sorted(_RETIRED_BARE_HIVE_KEYS.intersection(frontmatter))
    ]


def _publication_error(report: Report, concept: Any, code: str, message: str) -> None:
    report.publication_errors.append(
        Finding("error", code, message, concept.cid, concept.path)
    )


def _check_hive_publication(report: Report, concept: Any) -> None:
    """Apply the canonical concept-level Hive profile without changing conformance."""
    fm = concept.frontmatter
    for message in _schema_errors(fm, _HIVE_PROFILE_SCHEMA):
        _publication_error(
            report,
            concept,
            "hive-profile-schema",
            message,
        )
    for message in _retired_bare_key_messages(fm):
        _publication_error(report, concept, "hive-retired-bare-key", message)
    if "relations" in fm:
        _publication_error(
            report,
            concept,
            "hive-relations-top-level",
            "typed relations must use top-level relation keys",
        )


def hive_authoring_errors(frontmatter: dict[str, Any]) -> list[str]:
    """Hive-profile problems an author can fix before a draft is written.

    This is the concept-level profile minus ``origin``: a native concept's
    origin pins the commit that introduces it, so only the acceptance step
    can assign it. A caller-supplied ``origin`` is refused for the same
    reason (nothing could verify it).
    """
    errors = [
        message
        for message in _schema_errors(frontmatter, _HIVE_PROFILE_SCHEMA)
        if message != f"$: {_MISSING_PROPERTY.format(key='x-hive-origin')}"
    ]
    if "x-hive-origin" in frontmatter:
        errors.append("$.x-hive-origin: assigned at acceptance, do not supply it")
    errors.extend(_retired_bare_key_messages(frontmatter))
    return errors


# Shared with hive_authoring_errors, which filters on the exact message.
_MISSING_PROPERTY = "missing required property {key!r}"


def _schema_errors(
    value: Any, schema: dict[str, Any], path: str = "$"
) -> list[str]:
    """Validate the JSON-Schema subset used by the vendored Hive profile."""
    reference = schema.get("$ref")
    if isinstance(reference, str):
        if not reference.startswith("#/$defs/"):
            return [f"{path}: unsupported schema reference {reference!r}"]
        definition = _HIVE_PROFILE_SCHEMA.get("$defs", {}).get(reference.rsplit("/", 1)[-1])
        if not isinstance(definition, dict):
            return [f"{path}: unresolved schema reference {reference!r}"]
        return _schema_errors(value, definition, path)

    errors: list[str] = []
    expected = schema.get("type")
    expected_types = expected if isinstance(expected, list) else [expected]
    type_checks = {
        "array": lambda candidate: isinstance(candidate, list),
        "boolean": lambda candidate: isinstance(candidate, bool),
        "object": lambda candidate: isinstance(candidate, dict),
        "string": lambda candidate: isinstance(candidate, str),
    }
    supported_types = [item for item in expected_types if item in type_checks]
    if supported_types and not any(type_checks[item](value) for item in supported_types):
        return [f"{path}: must be {' or '.join(supported_types)}"]

    allowed = schema.get("enum")
    if isinstance(allowed, list) and value not in allowed:
        errors.append(f"{path}: must be one of {', '.join(repr(item) for item in allowed)}")
    minimum_length = schema.get("minLength")
    if isinstance(value, str) and isinstance(minimum_length, int) and len(value) < minimum_length:
        errors.append(f"{path}: must contain at least {minimum_length} character(s)")
    pattern = schema.get("pattern")
    if isinstance(value, str) and isinstance(pattern, str) and re.search(pattern, value) is None:
        errors.append(f"{path}: must match {pattern}")

    if isinstance(value, list):
        minimum_items = schema.get("minItems")
        if isinstance(minimum_items, int) and len(value) < minimum_items:
            errors.append(f"{path}: must contain at least {minimum_items} item(s)")
        if schema.get("uniqueItems") and any(
            value[index] in value[:index] for index in range(len(value))
        ):
            errors.append(f"{path}: items must be unique")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_schema_errors(item, item_schema, f"{path}[{index}]"))

    condition = schema.get("if")
    consequence = schema.get("then")
    if (
        isinstance(condition, dict)
        and isinstance(consequence, dict)
        and not _schema_errors(value, condition, path)
    ):
        errors.extend(_schema_errors(value, consequence, path))

    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    errors.append(f"{path}: {_MISSING_PROPERTY.format(key=key)}")
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            if schema.get("additionalProperties") is False:
                for key in sorted(set(value) - set(properties)):
                    errors.append(f"{path}: unexpected property {key!r}")
            for key, child_schema in properties.items():
                if key in value and isinstance(child_schema, dict):
                    errors.extend(_schema_errors(value[key], child_schema, f"{path}.{key}"))
    return errors


def _check_concept(
    report: Report,
    concept: Any,
    extension_key_counts: Counter[str],
    extension_key_examples: dict[str, list[str]],
) -> None:
    if concept.frontmatter_error:
        report.errors.append(
            Finding("error", "frontmatter-invalid", concept.frontmatter_error,
                    concept.cid, concept.path)
        )
        return
    if not concept.frontmatter_present:
        report.errors.append(
            Finding("error", "frontmatter-missing", "missing frontmatter block",
                    concept.cid, concept.path)
        )
        return

    if not cid_segments_valid(concept.cid):
        report.warnings.append(
            Finding(
                "warning",
                "invalid-cid",
                f"concept id '{concept.cid}' violates the SPEC §2.2 segment regex "
                "(unaddressable by read_concept / search-graph)",
                concept.cid,
                concept.path,
            )
        )

    type_value = concept.frontmatter.get("type")
    if not isinstance(type_value, str) or not type_value.strip():
        report.errors.append(
            Finding("error", "type-empty", "frontmatter missing non-empty 'type'",
                    concept.cid, concept.path)
        )

    for name in _RECOMMENDED_WARN_FIELDS:
        value = concept.frontmatter.get(name)
        if value in (None, ""):
            report.warnings.append(
                Finding("warning", f"missing-{name}",
                        f"missing recommended field '{name}'", concept.cid, concept.path)
            )

    for key in concept.frontmatter:
        if key not in _KNOWN_FRONTMATTER_KEYS:
            extension_key_counts[key] += 1
            examples = extension_key_examples.setdefault(key, [])
            # Cap accumulation at the display limit — only ever a few examples
            # are shown, so there is no reason to hold every cid in memory for
            # a key used across a large bundle.
            if len(examples) < _MAX_EXTENSION_KEY_EXAMPLES:
                examples.append(concept.cid)

    for target in broken_links(concept.root, concept):
        report.warnings.append(
            Finding("warning", "broken-link", f"broken internal link '{target}'",
                    concept.cid, concept.path)
        )


def _check_okf_version(
    report: Report, root: Path, root_index_seen: bool, version: str | None
) -> None:
    if not root_index_seen or version is None:
        report.info.append(
            Finding("info", "okf-version-missing",
                    "root index.md missing okf_version", None, root / "index.md")
        )
    elif version != _SUPPORTED_OKF_VERSION:
        report.info.append(
            Finding("info", "okf-version-mismatch",
                    f"okf_version '{version}' (supported: {_SUPPORTED_OKF_VERSION})",
                    None, root / "index.md")
        )
