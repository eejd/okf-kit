"""Read-only HTML views of the governing set.

Shared by the MCP HTTP process (``/governance/...`` custom routes) and the
local ``okf serve`` web server, so both render the same resolver output.
Every interpolated value is HTML-escaped.
"""

from __future__ import annotations

import html
from typing import Any

from okf_kit.core.currency import utc_now
from okf_kit.core.governance import GovernanceError, GovernanceStore

INDEX_PATH = "/governance/repositories"
_PAGE_LIMIT = 100

_STYLE = """
body{font:16px/1.45 system-ui,sans-serif;margin:0;padding:1rem;color:#1b1b1b;background:#fafafa}
main{max-width:64rem;margin:0 auto}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:1.5rem}
table{border-collapse:collapse;width:100%;display:block;overflow-x:auto}
th,td{border-bottom:1px solid #ddd;padding:.4rem .5rem;text-align:left;vertical-align:top}
code{word-break:break-all}.muted{color:#666}.warn{color:#8a4b00}
nav a{margin-right:1rem}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main><nav><a href=\"{INDEX_PATH}\">Repositories</a></nav>{body}</main></body></html>"
    )


def _history_link(history: bool) -> str:
    if history:
        return '<p class="muted">Showing historical and superseded items. <a href="?">Show current only</a>.</p>'
    return '<p class="muted">Showing current items. <a href="?history=1">Include history</a>.</p>'


def _status_for(error: GovernanceError) -> int:
    if error.code in {"registry-unavailable", "registry-invalid"}:
        return 503
    if error.code in {"unknown-repository", "not-governing-repository", "ambiguous-repository"}:
        return 404
    return 400


def _error_page(title: str, error: GovernanceError) -> tuple[int, str]:
    body = f"<h1>{_e(title)}</h1><p class=\"warn\">{_e(error.code)}: {_e(str(error))}</p>"
    return _status_for(error), _page(title, body)


def index_response(store: GovernanceStore, *, history: bool = False) -> tuple[int, str]:
    """Repository index: every registered row and its governing link."""
    try:
        model = store.model()
    except GovernanceError as exc:
        return _error_page("Governing repositories", exc)
    rows = []
    for repo in model.registry.repositories:
        upstream = _e(repo.upstream) if repo.upstream else "&mdash;"
        if repo.treatment == "historical":
            name = f"<span class=\"muted\">{_e(repo.repo)}</span>"
        else:
            name = f"<a href=\"{INDEX_PATH}/{_e(repo.repo)}{'?history=1' if history else ''}\">{_e(repo.repo)}</a>"
        rows.append(
            "<tr>"
            f"<td>{name}</td><td>{_e(repo.ownership)}</td><td>{upstream}</td>"
            f"<td>{_e(repo.visibility)}</td><td>{_e(repo.treatment)}</td>"
            f"<td><code>{_e(repo.frozen_sha[:12]) if repo.frozen_sha else '-'}</code></td>"
            "</tr>"
        )
    body = (
        "<h1>Governing repositories</h1>"
        f"{_history_link(history)}"
        f"<p class=\"muted\">Registry revision <code>{_e(model.revision[:16])}</code>, "
        f"{len(model.registry.repositories)} repositories.</p>"
        "<table><thead><tr><th>Repository</th><th>Ownership</th><th>Upstream</th>"
        "<th>Visibility</th><th>Treatment</th><th>Frozen</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
    return 200, _page("Governing repositories", body)


def _all_pages(store: GovernanceStore, repo: str, history: bool) -> dict[str, Any]:
    now = utc_now()
    first = store.governing_set(repo, include_history=history, now=now, limit=_PAGE_LIMIT)
    items = list(first["items"])
    cursor = first["next_cursor"]
    while cursor is not None:
        page = store.governing_set(
            repo, cursor=cursor, include_history=history, now=now, limit=_PAGE_LIMIT
        )
        items.extend(page["items"])
        cursor = page["next_cursor"]
    first["items"] = items
    return first


def _item_row(item: dict[str, Any]) -> str:
    currency = item.get("currency") or {}
    state = currency.get("state", "unknown")
    reason = currency.get("reason")
    origin = (item.get("source") or {}).get("origin")
    if isinstance(origin, dict):
        upstream = (
            f"<code>{_e(origin.get('repo'))}:{_e(origin.get('path'))}</code>"
            f"<br><span class=\"muted\">@ {_e(str(origin.get('commit'))[:12])}</span>"
        )
    else:
        upstream = "&mdash;"
    trust = item.get("trust") or {}
    trust_text = ", ".join(f"{k}={v}" for k, v in trust.items() if v is not None) or "&mdash;"
    return (
        "<tr>"
        f"<td><code>{_e(item['id'])}</code></td>"
        f"<td>{_e(item['summary'])}</td>"
        f"<td>{_e(item['scope'])}</td><td>{_e(item.get('class'))}</td>"
        f"<td>{_e(state)}{'<br><span class=\"muted\">' + _e(reason) + '</span>' if reason else ''}</td>"
        f"<td>{trust_text}</td><td>{upstream}</td>"
        "</tr>"
    )


def repository_response(store: GovernanceStore, repo: str, *, history: bool = False) -> tuple[int, str]:
    """Per-repository governing set: current by default, history opt-in."""
    title = f"Governing set: {repo}"
    try:
        result = _all_pages(store, repo, history)
    except GovernanceError as exc:
        return _error_page(title, exc)
    conflicts = "".join(
        f"<li><code>{_e(c['ids'][0])}</code> conflicts with <code>{_e(c['ids'][1])}</code></li>"
        for c in result["conflicts"]
    )
    unavailable = "".join(
        f"<li><code>{_e(u['id'])}</code>: {_e(u['reason'])}</li>" for u in result["unavailable_members"]
    )
    rows = "".join(_item_row(item) for item in result["items"])
    body = (
        f"<h1>{_e(title)}</h1>"
        f"{_history_link(history)}"
        f"<p class=\"muted\">Revision <code>{_e(result['revision'][:16])}</code>, "
        f"{result['total']} applicable, {result['non_current_hidden']} non-current hidden, "
        f"{result['conditional_total']} conditional bindings not matched for startup.</p>"
        f"<p class=\"muted\">Next change deadline: {_e(result['next_deadline'] or 'none')}</p>"
        "<h2>Governing items</h2>"
        "<table><thead><tr><th>Id</th><th>Summary</th><th>Scope</th><th>Class</th>"
        "<th>Currency</th><th>Trust</th><th>Upstream source</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )
    if conflicts:
        body += f"<h2>Conflicts</h2><ul>{conflicts}</ul>"
    if unavailable:
        body += f"<h2>Unavailable members</h2><ul>{unavailable}</ul>"
    return 200, _page(title, body)


__all__ = ["INDEX_PATH", "index_response", "repository_response"]
