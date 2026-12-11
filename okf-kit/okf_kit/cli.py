"""The ``okf`` CLI — init / new / validate / search / read / index / code.

A thin presentation layer over :mod:`okf_kit.core`. Exit codes: ``0`` success,
``1`` conformance errors, ``2`` usage / not-found / IO errors.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from okf_kit.core import context as context_mod
from okf_kit.core.context import ConceptNotFound
from okf_kit.core.index import regenerate_indexes
from okf_kit.core.availability import require_available
from okf_kit.core.currency import utc_now
from okf_kit.core.search import build_index, currency_page, search_page
from okf_kit.core.templates import TEMPLATE_TYPES, create_concept, init_bundle
from okf_kit.core.validate import Report, validate_bundle
from okf_kit.tool_descriptions import READ_DESC, SEARCH_DESC, VALIDATE_DESC


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        return _dispatch(args)
    except ConceptNotFound as exc:
        print(f"error: concept not found: {exc.cid}", file=sys.stderr)
        if exc.suggestions:
            print(f"       did you mean: {', '.join(exc.suggestions[:5])}", file=sys.stderr)
        return 2
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="okf", description="Open Knowledge Format (OKF v0.3) CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold a new OKF bundle.")
    p_init.add_argument("dir", help="Directory to create the bundle in.")
    p_init.add_argument("--okf-version", default="0.3")
    p_init.add_argument(
        "--name", help="Bundle display name (root index heading; defaults to the directory name)."
    )

    p_new = sub.add_parser(
        "new", help="Create a concept from a type template."
    )
    p_new.add_argument("bundle", help="Bundle root directory.")
    p_new.add_argument(
        "type",
        help=f"Concept type (built-ins: {', '.join(TEMPLATE_TYPES)}; or any custom value).",
    )
    p_new.add_argument("path", help="Concept id (e.g. tables/users).")
    p_new.add_argument("--title")
    p_new.add_argument("--desc")
    p_new.add_argument("--tag", action="append", default=[])

    p_val = sub.add_parser(
        "validate", help="Validate OKF v0.3 conformance (SPEC §11).",
        description=VALIDATE_DESC,
    )
    p_val.add_argument("bundle")
    p_val.add_argument("--json", action="store_true", help="Emit a JSON report.")
    p_val.add_argument(
        "--profile",
        choices=("hive",),
        help="Apply a publication profile separately from OKF conformance.",
    )

    p_search = sub.add_parser(
        "search", help="Full-text search across the bundle.", description=SEARCH_DESC
    )
    p_search.add_argument("bundle")
    p_search.add_argument("query")
    p_search.add_argument("--type", action="append", default=[])
    p_search.add_argument("--tag", action="append", default=[])
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--cursor")
    p_search.add_argument(
        "--response-version", choices=("v1", "legacy"), default="v1",
        help="JSON response contract; legacy emits the pre-0.3 hit list.",
    )
    p_search.add_argument(
        "--include-history", action="store_true",
        help="Include non-current concepts (superseded, deprecated, expired, historical, draft).",
    )
    p_search.add_argument(
        "--metadata", action="append", default=[], metavar="KEY=JSON",
        help="Exact frontmatter filter; repeat for multiple facets.",
    )
    p_search.add_argument("--json", action="store_true")

    p_read = sub.add_parser(
        "read", help="Read a concept; use --depth for progressive context (neighborhood).",
        description=READ_DESC,
    )
    p_read.add_argument("bundle")
    p_read.add_argument("concept_id")
    p_read.add_argument("--depth", type=int, default=0)
    p_read.add_argument("--token-budget", type=int, default=8000)
    p_read.add_argument("--direction", choices=("outgoing", "incoming", "both"), default="both")

    p_index = sub.add_parser("index", help="index.md management.")
    idx_sub = p_index.add_subparsers(dest="index_command", required=True)
    p_regen = idx_sub.add_parser("regen", help="Regenerate per-directory index.md files.")
    p_regen.add_argument("bundle")

    p_code = sub.add_parser("code", help="Codebase indexing into OKF concepts.")
    code_sub = p_code.add_subparsers(dest="code_command", required=True)
    p_code_index = code_sub.add_parser(
        "index",
        help=(
            "Index source code into compact OKF CodeSummary and CodeModule concepts "
            "(requires okf-kit[treesitter])."
        ),
        description=(
            "Index source code into compact OKF CodeSummary entry points and "
            "CodeModule concepts for summary-first search and depth-1 impact "
            "analysis. Default scope skips tests, vendor/build/generated/static "
            "noise unless included explicitly. Supported languages require "
            "okf-kit[treesitter]."
        ),
    )
    p_code_index.add_argument("workspace", help="Source repository or workspace root to index.")
    p_code_index.add_argument(
        "bundle",
        help="OKF bundle root to write CodeSummary and CodeModule concepts.",
    )
    p_code_index.add_argument(
        "--language",
        action="append",
        help=(
            "Source language to index; repeat for multiple languages. "
            "Default: all supported languages. Supported: python, javascript, typescript, java, "
            "scala, rust, go, kotlin, perl, csharp, php, html."
        ),
    )
    p_code_index.add_argument(
        "--update",
        action="store_true",
        default=True,
        help=(
            "Accepted for compatibility; generated code concepts refresh by default "
            "while preserving narrative notes."
        ),
    )
    p_code_index.add_argument(
        "--profile",
        choices=("compact", "full"),
        default="compact",
        help="Generated concept detail profile. Default: compact.",
    )
    p_code_index.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test files in the generated code concepts.",
    )
    p_code_index.add_argument(
        "--include",
        action="append",
        default=[],
        help="Workspace-relative glob to include; repeat for multiple patterns.",
    )
    p_code_index.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Workspace-relative glob to exclude; repeat for multiple patterns.",
    )
    p_code_index.add_argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        help="Discovered repository id or workspace-relative repository path to index.",
    )

    p_serve = sub.add_parser(
        "serve", help="Serve a read-only web UI for a bundle (localhost, on demand)."
    )
    p_serve.add_argument("bundle")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument(
        "--governance-registry",
        type=Path,
        default=None,
        metavar="PATH",
        help="governance registry (repositories.json) to enable /governance/repositories views",
    )

    p_agent = sub.add_parser("agent", help="Install OKF agent assets.")
    agent_sub = p_agent.add_subparsers(dest="agent_command", required=True)
    p_agent_install = agent_sub.add_parser(
        "install", help="Install OKF skills for Claude Code or Codex."
    )
    p_agent_install.add_argument("target", choices=("claude-code", "codex"))
    p_agent_install.add_argument("--scope", choices=("project", "user"), default="project")
    p_agent_install.add_argument("--dry-run", action="store_true")
    p_agent_install.add_argument(
        "--update",
        action="store_true",
        default=True,
        help="Accepted for compatibility; OKF-owned skills refresh by default.",
    )

    return parser


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "init":
        return _cmd_init(args)
    if args.command == "new":
        return _cmd_new(args)
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "search":
        return _cmd_search(args)
    if args.command == "read":
        return _cmd_read(args)
    if args.command == "index":
        return _cmd_index_regen(args)
    if args.command == "code":
        return _cmd_code(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "agent":
        return _cmd_agent(args)
    return 2  # unreachable: argparse requires a subcommand


def _cmd_init(args: argparse.Namespace) -> int:
    path = init_bundle(Path(args.dir), okf_version=args.okf_version, name=args.name)
    print(f"initialized bundle: {path}")
    return 0


def _cmd_new(args: argparse.Namespace) -> int:
    path = create_concept(
        Path(args.bundle),
        args.path,
        args.type,
        title=args.title,
        description=args.desc,
        tags=args.tag or None,
    )
    print(f"created concept: {path}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    require_available(args.bundle, Path(args.bundle))
    report = validate_bundle(Path(args.bundle), profile=args.profile)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        _print_report(report)
    return 0 if (report.publishable if args.profile else report.conformant) else 1


def _cmd_search(args: argparse.Namespace) -> int:
    if args.response_version == "legacy" and args.cursor:
        raise ValueError("legacy search responses do not accept a cursor")
    require_available(args.bundle, Path(args.bundle))
    index = build_index(Path(args.bundle))
    metadata = _parse_metadata_filters(args.metadata)
    if args.response_version == "legacy":
        # Pre-change legacy contract: unfiltered search_page rows, bare hit fields only.
        legacy_hits = search_page(
            index,
            args.query,
            type=args.type or None,
            tag=args.tag or None,
            metadata=metadata or None,
            limit=args.limit,
        )[0]
        if args.json:
            print(json.dumps([_hit_dict(h) for h in legacy_hits], indent=2))
        else:
            _print_hits(legacy_hits)
        return 0
    page = currency_page(
        index,
        args.query,
        now=utc_now(),
        type=args.type or None,
        tag=args.tag or None,
        metadata=metadata or None,
        limit=args.limit,
        cursor=args.cursor,
        include_history=args.include_history,
    )
    hits = page.hits
    if args.json:
        results = [_hit_dict(h, page.currency[h.cid]) for h in hits]
        payload = {
            "schema_version": "1", "results": results, "total": page.total,
            "next_cursor": page.next_cursor, "non_current_hidden": page.hidden,
        }
        print(json.dumps(payload, indent=2))
    else:
        _print_hits(hits)
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    require_available(args.bundle, Path(args.bundle))
    text = context_mod.read_concept(
        Path(args.bundle),
        args.concept_id,
        depth=args.depth,
        token_budget=args.token_budget,
        direction=args.direction,
    )
    print(text)
    return 0


def _parse_metadata_filters(raw_filters: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for raw in raw_filters:
        key, sep, raw_value = raw.partition("=")
        if not sep or not key:
            raise ValueError(f"invalid metadata filter {raw!r}; expected KEY=JSON")
        try:
            parsed[key] = json.loads(raw_value)
        except json.JSONDecodeError:
            parsed[key] = raw_value
    return parsed


def _cmd_index_regen(args: argparse.Namespace) -> int:
    require_available(args.bundle, Path(args.bundle))
    written = regenerate_indexes(Path(args.bundle))
    print(f"regenerated {len(written)} index.md file(s)")
    return 0


def _cmd_code(args: argparse.Namespace) -> int:
    if args.code_command == "index":
        return _cmd_code_index(args)
    return 2


def _cmd_code_index(args: argparse.Namespace) -> int:
    from okf_kit.code.indexer import index_codebase

    result = index_codebase(
        Path(args.workspace),
        Path(args.bundle),
        languages=args.language,
        update=args.update,
        profile=args.profile,
        include_tests=args.include_tests,
        include=args.include,
        exclude=args.exclude,
        repos=args.repos,
    )
    print(
        "indexed code: "
        f"wrote {result.written}, updated {result.updated}, skipped {result.skipped}"
    )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from okf_kit.web.server import serve as serve_web

    serve_web(
        Path(args.bundle),
        host=args.host,
        port=args.port,
        governance_registry=args.governance_registry,
    )
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    if args.agent_command == "install":
        return _cmd_agent_install(args)
    return 2


def _cmd_agent_install(args: argparse.Namespace) -> int:
    from okf_kit.agent_install import install_agent_assets

    actions = install_agent_assets(
        Path.cwd(),
        args.target,
        scope=args.scope,
        dry_run=args.dry_run,
        update=args.update,
    )
    for action in actions:
        print(action.message)
    return 0


def _print_report(report: Report) -> None:
    status = "conformant" if report.conformant else "NOT conformant"
    publication = ""
    if report.profile:
        publication = f", {'publishable' if report.publishable else 'NOT publishable'}"
    print(
        f"{status}{publication}: {len(report.errors)} error(s), "
        f"{len(report.publication_errors)} publication error(s), "
        f"{len(report.warnings)} warning(s), {len(report.info)} info"
    )
    findings = report.errors + report.publication_errors + report.warnings + report.info
    for finding in findings:
        loc = finding.cid or (finding.path.name if finding.path else "")
        suffix = f" ({loc})" if loc else ""
        print(f"  [{finding.severity}] {finding.code}: {finding.message}{suffix}")


def _print_hits(hits: list[Any]) -> None:
    if not hits:
        print("no results")
        return
    for hit in hits:
        snippet = hit.snippet.replace("\n", " ")
        print(f"{hit.cid}\t[{hit.type}]\t{hit.title}\t{snippet}")


def _hit_dict(hit: Any, currency: dict[str, Any] | None = None) -> dict[str, Any]:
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


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
