"""Canonical CLI/MCP tool descriptions shared by both presentation layers."""

SEARCH_DESC = (
    "Discover OKF concepts without loading full bodies. Searches title, description, body, "
    "tags, and type, then returns ranked hits with cid/title/type/snippet/score. Use this "
    "before read_concept when you do not already know the concept id, and narrow with "
    "type[], tag[], or exact metadata facets when the bundle is large. Returns a page with "
    "schema_version, results, total, non_current_hidden, and an opaque next_cursor bound to "
    "the query, filters, bundle revision, and history view. Hits whose currency is not current "
    "(superseded, withdrawn, historical, expired, in-progress, invalid) are hidden by default "
    "and counted in non_current_hidden; set include_history=true to return them. Set "
    "response_version='legacy' while migrating pre-0.3 list clients; legacy results are NON-GOVERNING: they are not currency-filtered and must not be used to resolve governing knowledge. "
    "Empty query lists concepts after filters. "
    "Example: search(bundle='analytics', query='customer churn', type=['Metric','Table'])."
)

READ_DESC = (
    "Read a concept by id, or progressively load its linked neighborhood. depth=0 returns "
    "only that concept's raw frontmatter plus Markdown body. depth=1..N returns the seed in "
    "full plus neighbors in the selected outgoing, incoming, or both direction in deterministic "
    "BFS order within token_budget; a trailing marker names omitted neighbors. Start at depth=0, "
    "then increase depth only when the answer needs surrounding context. Example: "
    "read_concept(bundle='analytics', concept_id='metrics/churn', depth=1)."
)

VALIDATE_DESC = (
    "Validate an OKF bundle against v0.3 conformance (SPEC §11). Returns "
    "{conformant, publishable, profile, errors, publication_errors, warnings, info}. Generic OKF "
    "conformance stays permissive; an optional server publication profile adds publishability "
    "checks without changing conformance. Errors such as missing frontmatter, invalid "
    "frontmatter, or empty type block conformance. Warnings such as missing title/description, "
    "invalid cids, and broken links are non-blocking. Info includes extension keys, nested "
    "sub-bundle markers, okf_version state, and empty bundles. Use after authoring and before "
    "publishing or CI. Example: validate(bundle='analytics')."
)

GRAPH_DESC = (
    "Traverse graph edges without loading concept bodies. Returns typed incoming, outgoing, "
    "or bidirectional edges for one concept, including cross-bundle okf:// relations when the "
    "target bundle, including a multi-level bundle id, is registered. Filter by relation when "
    "only governs, implements, depends-on, evidence-for, supersedes, related, or ordinary "
    "Markdown links matter. Other registered members that are unavailable are skipped and "
    "reported in unavailable_members with incomplete=true; the requested bundle itself must be "
    "available or the call errors."
)

CREATE_DESC = (
    "Create one substantive draft OKF concept on the configured preview branch. The server "
    "verifies its expected branch and fast-forwards to the hub before writing, verifies the "
    "branch again before commit/push, and fails the call (leaving nothing behind) if the "
    "concept cannot be committed and pushed. It controls status "
    "and generated provenance, and rejects caller-supplied verified/trust fields. Use after "
    "searching/reading nearby concepts so the new page is specific, linked, and non-duplicative. "
    "The body must be >=120 words and include at least one depth heading: # Overview, "
    "# Definition, # Schema, # Endpoints, # API, # Steps, # Examples, or # Citations. Write "
    "concrete Markdown with relevant headings, examples, caveats, and bundle-relative links such "
    "as [Users](/tables/users.md); do not create placeholders or generic filler. Returns the "
    "created cid and path; rejects thin bodies, invalid ids, path escapes, and existing files. "
    "When the server enforces the hive publication profile, governed types (ADR, Decision, Plan, "
    "Architecture, Contract, Runbook, Epic) must pass x-hive-governance in `extra`; "
    "x-hive-subject-id, x-hive-owner-repo, x-hive-authority, x-hive-implementation, "
    "x-hive-applicability and x-hive-hive are optional but validated when supplied, and the "
    "result's `warnings` names the recommended ones you omitted (x-hive-subject-id, "
    "x-hive-owner-repo, x-hive-authority; a successor should reuse the x-hive-subject-id of the "
    "concept it supersedes). x-hive-origin is assigned when a human "
    "accepts the draft and must not be supplied. Every invalid field is reported in one error and "
    "nothing is written."
)

INIT_DESC = (
    "Initialize a registered OKF bundle root in the preview lane by writing root index.md with "
    "okf_version after verifying the expected write branch and fast-forwarding to the hub. Fails "
    "the call, restoring the previous index.md, if the write cannot be committed and pushed. "
    "Creates the directory if needed and "
    "rewrites index.md if it already exists, so use it before authoring a new bundle or when "
    "intentionally resetting the root index metadata. Example: init_bundle(bundle='wiki')."
)

LIST_BUNDLES_DESC = (
    "List every bundle name registered on this server, alphabetically sorted (not registration "
    "order), the only valid values for the 'bundle' argument every other tool requires. Call "
    "this first if you don't already know the registered name — it is not always the same as "
    "the corpus's conceptual name (e.g. a server may register a bundle as 'bundle' if that is "
    "its mount directory's basename). Example: list_bundles()."
)

SYNC_STATUS_DESC = (
    "Report a bundle's authority lane and git reconciliation state. Every response includes "
    "bundle, path, lane, write_mode, expected_write_branch, the deprecated git_commit "
    "compatibility alias, and tracked. A tracked checkout also includes repo, served_sha, its "
    "deprecated sha alias, upstream_ref/upstream_sha, reconciliation, branch, detached, and "
    "dirty; unavailable Git values are null. Reconciliation is in-sync, ahead, behind, "
    "diverged, or unknown. Returns tracked=false with no Git-only keys outside a repository."
)

GOVERNING_SET_DESC = (
    "Resolve the governing set for one canonical repository (owner/name). Returns "
    "schema_version, repository, revision, mode (startup without paths, query with paths), "
    "items sorted by canonical URI with id, summary, scope, class, currency, trust, digest and "
    "source, total, next_cursor bound to revision and query, conditional_total, conflicts and "
    "unavailable_members. Only current items are returned unless include_history=true. "
    "Unknown or ambiguous repositories, invalid selectors and an unavailable registry are errors."
)

READ_GOVERNING_SOURCE_DESC = (
    "Return the original upstream bytes for a registered upstream-owned governing pointer, with "
    "upstream repository, commit, digest and capture time. Only registered pointers are readable; "
    "arbitrary paths, URLs, symlinks and digest mismatches fail explicitly."
)
