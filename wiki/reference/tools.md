---
type: Reference
title: Tool reference (canonical)
description: Canonical reference for the okf CLI and okf-mcp server — each tool's
  description lives in a desc:start/desc:end block asserted to match mcp.py, so docs
  and server never drift.
---
# Overview

Canonical reference for the `okf` CLI and the `okf-mcp` server. Each tool's **canonical description** — the agent trigger surface — lives in a `<!-- desc:start -->` … `<!-- desc:end -->` block below; the test suite asserts these match the strings embedded in [okf-mcp](/interfaces/okf-mcp.md), so this page and the server never drift (see [Tool doc sync](/conventions/tool-doc-sync.md)).

Most commands operate on a *bundle* — a directory of OKF `.md` concept files. Read-only servers expose `search`, `read_concept`, `graph_links`, `validate`, `list_bundles`, and `sync_status`. Preview servers started with `--write-mode draft --lane preview --expected-write-branch <preview-branch>` additionally expose `create_concept` and `init_bundle`. The preview branch must differ from `main` and the full branch named by `--upstream-ref`. Upstream refs use `REMOTE/BRANCH` or `refs/remotes/REMOTE/BRANCH`, with the complete remaining path treated as the branch; revision expressions and raw object IDs are rejected. Each write verifies the preview branch before mutation and pushes explicitly to that preview ref.

## search

Full-text discovery. Ranked hits (exact title > frontmatter > body) with a snippet. Cheap: ids + snippets, no full bodies — the first step of progressive context.

- **CLI:** `okf search <bundle> <query> [--type T --tag T --metadata KEY=JSON --limit N --cursor C --response-version v1|legacy --include-history] [--json]`
- **MCP:** `search(bundle, query, type[]?, tag[]?, metadata?, limit?, cursor?, response_version='v1', include_history=false) -> {schema_version,results,total,next_cursor,non_current_hidden}`

<!-- desc:start -->
Discover OKF concepts without loading full bodies. Searches title, description, body, tags, and type, then returns ranked hits with cid/title/type/snippet/score. Use this before read_concept when you do not already know the concept id, and narrow with type[], tag[], or exact metadata facets when the bundle is large. Returns a page with schema_version, results, total, non_current_hidden, and an opaque next_cursor bound to the query, filters, bundle revision, and history view. Hits whose currency is not current (superseded, withdrawn, historical, expired, in-progress, invalid) are hidden by default and counted in non_current_hidden; set include_history=true to return them. Set response_version='legacy' while migrating pre-0.3 list clients; legacy results are NON-GOVERNING: they are not currency-filtered and must not be used to resolve governing knowledge. Empty query lists concepts after filters. Example: search(bundle='analytics', query='customer churn', type=['Metric','Table']).
<!-- desc:end -->

The v1 response is exactly
`{"schema_version":"1","results":[Hit,...],"total":N,"next_cursor":null|string,"non_current_hidden":N}`,
where each `Hit` contains `cid`, `title`, `type`, `snippet`, numeric `score`, and `currency`
(`{state, reason, expired, has_successor}`). By default only hits whose `currency.state` is
`current` are returned; the others are counted in `non_current_hidden`. `total` and pagination
count only the returned (visible) set. `include_history=true` (CLI `--include-history`) returns
every hit and sets `non_current_hidden` to 0. A cursor binds to the history view and is rejected
when reused in the other view. `next_cursor` is null on the final page. Legacy mode
(`response_version='legacy'`) returns the pre-0.3 unfiltered `[Hit,...]` list directly, with only `cid`, `title`, `type`, `snippet`, and `score` per hit: no `currency`, no default currency filtering, no `non_current_hidden` counter, and it rejects any cursor. CLI `--response-version`
selects this shape only with `--json`; plain output remains one tab-separated row per hit and
prints `no results` for an empty page.

## read_concept

Read one concept, or — with `depth>0` — its N-hop link neighborhood as concatenated Markdown under a token budget. This is the progressive-context loader.

- **CLI:** `okf read <bundle> <concept-id> [--depth N --token-budget B --direction outgoing|incoming|both]`
- **MCP:** `read_concept(bundle, concept_id, depth=0, token_budget=8000, direction='both') -> markdown`

<!-- desc:start -->
Read a concept by id, or progressively load its linked neighborhood. depth=0 returns only that concept's raw frontmatter plus Markdown body. depth=1..N returns the seed in full plus neighbors in the selected outgoing, incoming, or both direction in deterministic BFS order within token_budget; a trailing marker names omitted neighbors. Start at depth=0, then increase depth only when the answer needs surrounding context. Example: read_concept(bundle='analytics', concept_id='metrics/churn', depth=1).
<!-- desc:end -->

## graph_links

Return relation metadata without loading bodies.

- **MCP:** `graph_links(bundle, concept_id, direction='both', relation[]?) -> {bundle,concept_id,direction,edges,incomplete,unavailable_members}`

<!-- desc:start -->
Traverse graph edges without loading concept bodies. Returns typed incoming, outgoing, or bidirectional edges for one concept, including cross-bundle okf:// relations when the target bundle, including a multi-level bundle id, is registered. Filter by relation when only governs, implements, depends-on, evidence-for, supersedes, related, or ordinary Markdown links matter. Other registered members that are unavailable are skipped and reported in unavailable_members with incomplete=true; the requested bundle itself must be available or the call errors.
<!-- desc:end -->

`incomplete` is `false` and `unavailable_members` is `[]` when every registered member was scanned. Otherwise `unavailable_members` lists `{bundle, reason}` for each skipped member, and edges that target those members are absent. The requested `bundle` itself must be available, or the call errors.

## governing_set

**MCP:** `governing_set(repository, paths?, languages?, tasks?, cursor?, limit?, include_history=false)`

Resolve the governing set for one canonical repository (owner/name). Returns schema_version, repository, revision, mode (startup without paths, query with paths), items sorted by canonical URI with id, summary, scope, class, currency, trust, digest and source, total, next_cursor bound to revision and query, conditional_total, conflicts and unavailable_members. Only current items are returned unless include_history=true. Unknown or ambiguous repositories, invalid selectors and an unavailable registry are errors.

## read_governing_source

**MCP:** `read_governing_source(repository, concept_id)`

Return the original upstream bytes for a registered upstream-owned governing pointer, with upstream repository, commit, digest and capture time. Only registered pointers are readable; arbitrary paths, URLs, symlinks and digest mismatches fail explicitly.

## validate

Check OKF v0.3 conformance (SPEC §11). Returns
`{conformant,publishable,profile,errors,publication_errors,warnings,info}`. Conformance errors
block conformance; profile publication errors separately block publishability. Warnings/info are
non-blocking.

- **CLI:** `okf validate <bundle> [--profile hive] [--json]`
- **MCP:** `validate(bundle) -> {conformant,publishable,profile,errors,publication_errors,warnings,info}`

<!-- desc:start -->
Validate an OKF bundle against v0.3 conformance (SPEC §11). Returns {conformant, publishable, profile, errors, publication_errors, warnings, info}. Generic OKF conformance stays permissive; an optional server publication profile adds publishability checks without changing conformance. Errors such as missing frontmatter, invalid frontmatter, or empty type block conformance. Warnings such as missing title/description, invalid cids, and broken links are non-blocking. Info includes extension keys, nested sub-bundle markers, okf_version state, and empty bundles. Use after authoring and before publishing or CI. Example: validate(bundle='analytics').
<!-- desc:end -->

## create_concept

Create a concept **via MCP**. Unlike the CLI's `okf new` (a thin stub), it enforces a **richness floor**: the body must be ≥120 words and contain a depth section. This makes "created via MCP → good info" true by construction.

- **MCP:** `create_concept(bundle, cid, type, title, description, body, tags?, resource?, timestamp?, extra?) -> {created, cid, path, git?}`
- Containment + atomic exclusive create are inherited from `core/templates.create_concept`.

<!-- desc:start -->
Create one substantive draft OKF concept on the configured preview branch. The server verifies its expected branch and fast-forwards to the hub before writing, verifies the branch again before commit/push, and fails the call (leaving nothing behind) if the concept cannot be committed and pushed. It controls status and generated provenance, and rejects caller-supplied verified/trust fields. Use after searching/reading nearby concepts so the new page is specific, linked, and non-duplicative. The body must be >=120 words and include at least one depth heading: # Overview, # Definition, # Schema, # Endpoints, # API, # Steps, # Examples, or # Citations. Write concrete Markdown with relevant headings, examples, caveats, and bundle-relative links such as [Users](/tables/users.md); do not create placeholders or generic filler. Returns the created cid and path; rejects thin bodies, invalid ids, path escapes, and existing files. When the server enforces the hive publication profile, governed types (ADR, Decision, Plan, Architecture, Contract, Runbook, Epic) must pass x-hive-governance in `extra`; x-hive-subject-id, x-hive-owner-repo, x-hive-authority, x-hive-implementation, x-hive-applicability and x-hive-hive are optional but validated when supplied, and the result's `warnings` names the recommended ones you omitted (x-hive-subject-id, x-hive-owner-repo, x-hive-authority; a successor should reuse the x-hive-subject-id of the concept it supersedes). x-hive-origin is assigned when a human accepts the draft and must not be supplied. Every invalid field is reported in one error and nothing is written.
<!-- desc:end -->

## init_bundle

Initialize (or re-initialize) a bundle root via MCP — writes `index.md` with `okf_version`. Idempotent.

- **MCP:** `init_bundle(bundle, okf_version='0.3') -> {initialized, path, git?}`

<!-- desc:start -->
Initialize a registered OKF bundle root in the preview lane by writing root index.md with okf_version after verifying the expected write branch and fast-forwarding to the hub. Fails the call, restoring the previous index.md, if the write cannot be committed and pushed. Creates the directory if needed and rewrites index.md if it already exists, so use it before authoring a new bundle or when intentionally resetting the root index metadata. Example: init_bundle(bundle='wiki').
<!-- desc:end -->

## list_bundles

List every bundle name registered on this server process, alphabetically sorted (not
registration order). The registered name is not necessarily the bundle's conceptual name —
a bare `PATH` CLI argument registers under its directory basename (so a container mounting a
bundle at `/bundle` registers it as `bundle`), while an explicit `NAME=PATH` argument names it
independently. Call this when you don't already know which `bundle` value the other tools
expect.

- **MCP:** `list_bundles() -> [{bundle, path, available, reason}, ...]` (`available` is false with a `reason` such as `path does not exist` when a registered member cannot be read; every read tool on such a member raises `bundle '<name>' is unavailable: <reason>`)

<!-- desc:start -->
List every bundle name registered on this server, alphabetically sorted (not registration order), the only valid values for the 'bundle' argument every other tool requires. Call this first if you don't already know the registered name — it is not always the same as the corpus's conceptual name (e.g. a server may register a bundle as 'bundle' if that is its mount directory's basename). Example: list_bundles().
<!-- desc:end -->

## sync_status

Git provenance for a served bundle. Reports the stable or preview lane, write mode, served
and upstream revisions, branch, dirty state, and reconciliation relationship.

- **MCP:** `sync_status(bundle) -> object`

<!-- sync-status-base-keys: bundle,path,lane,write_mode,expected_write_branch,git_commit,tracked -->
<!-- sync-status-git-keys: repo,sha,served_sha,upstream_ref,upstream_sha,reconciliation,branch,detached,dirty -->

Every response contains `bundle`, resolved `path`, `lane`, `write_mode`,
`expected_write_branch` (string or null), `git_commit` (boolean), and `tracked`. `git_commit` is a
deprecated compatibility alias for the effective draft-write setting; new consumers use
`write_mode`. When `tracked` is false, those seven keys are the complete response.

When `tracked` is true, the response always also contains `repo`, `sha`, `served_sha`,
`upstream_ref`, `upstream_sha`, `reconciliation`, `branch`, `detached`, and `dirty`.
`served_sha` is the canonical served revision; `sha` is its deprecated compatibility alias and
has the identical string-or-null value. `repo` is the resolved Git top level and `upstream_ref`
is the configured remote branch ref. `upstream_sha` is null when that ref cannot resolve.
`reconciliation` is `in-sync`, `ahead`, `behind`, `diverged`, or `unknown`. `branch` is null and
`detached` is true for a valid detached HEAD; both can be null when HEAD itself cannot resolve.
`dirty` is boolean when Git status succeeds and null otherwise.

<!-- desc:start -->
Report a bundle's authority lane and git reconciliation state. Every response includes bundle, path, lane, write_mode, expected_write_branch, the deprecated git_commit compatibility alias, and tracked. A tracked checkout also includes repo, served_sha, its deprecated sha alias, upstream_ref/upstream_sha, reconciliation, branch, detached, and dirty; unavailable Git values are null. Reconciliation is in-sync, ahead, behind, diverged, or unknown. Returns tracked=false with no Git-only keys outside a repository.
<!-- desc:end -->

## Build commands (CLI only)

The CLI builds thin stubs fast (`okf new`) and regenerates indexes; for rich, MCP-mediated authoring use `create_concept`. The `okf-author` skill runs the create/update → link → validate → index loop, and `okf-search` runs read-only progressive context (see [Authoring](/guides/authoring.md)).

| Command | Purpose |
|---|---|
| `okf init <dir>` | Scaffold a bundle: root `index.md` with `okf_version`. |
| `okf new <bundle> <type> <id>` | Create a concept from a type template. |
| `okf index regen <bundle>` | Regenerate per-directory `index.md` (type-grouped). |
| `okf code index <workspace> <bundle>` | Index source code into compact OKF `CodeSummary` and `CodeModule` concepts for Python, Java, Scala, Rust, Go, Kotlin, Perl, C#, PHP, TypeScript, JavaScript, and HTML; supports `--profile compact|full`, `--repo`, `--include`, `--exclude`, and `--include-tests`; requires `okf-kit[treesitter]`. Syntax-derived dependency and reverse-dependent impact notes are candidates, not semantic proof. |
| `okf agent install <claude-code|codex>` | Install or refresh `okf-search`, `okf-author`, and `okf-code` skills (`--scope project|user`, `--dry-run`; `--update` is accepted for compatibility). Skill-only: no subagents, hooks, MCP config, or plugins. |

Exit codes: `0` for success (including no search hits and validation with warnings/info only);
`1` only when `validate` fails its selected gate (generic conformance errors, or any conformance/
publication error when `--profile` is selected); `2` for CLI argument, not-found, invalid cursor/
filter, existing-path, and I/O errors. `--help` exits `0`. MCP tools return their documented
values or protocol errors; these process exit codes do not apply to individual MCP calls.
