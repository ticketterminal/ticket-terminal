"""The server's own live read of Jira status/priority — independent of any
Claude Code session (which is how this data got refreshed before). Config
comes from the Settings page (data/settings.json, see settings_store.py) if
set, else JIRA_BASE_URL / JIRA_EMAIL / JIRA_API_TOKEN / JIRA_PROJECT_KEY in the
environment (see .env.example) as a scriptable fallback; if neither is set,
sync is simply unavailable and the rest of the app works fine without it.
Config is re-read on every call (not cached at import) so a Settings-page save
takes effect immediately, no server restart needed.
"""
import datetime
import os
import re
from pathlib import Path

import requests
from dotenv import load_dotenv

import auto_categorize
import content
import content_tags
import db
import settings_store
import workspaces

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")


def _adf_to_text(node) -> str:
    """Jira API v3 returns `description` as Atlassian Document Format — a
    nested JSON tree, not plain text. Preserve its readable block structure."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    node_type = node.get("type", "")
    if node_type == "text":
        return node.get("text", "")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "rule":
        return "\n---\n"

    children = node.get("content", []) or []
    if node_type in {"bulletList", "orderedList"}:
        start = int((node.get("attrs") or {}).get("order", 1))
        lines = []
        for index, child in enumerate(children):
            item = _adf_to_text(child).strip()
            prefix = "- " if node_type == "bulletList" else f"{start + index}. "
            item_lines = item.splitlines() or [""]
            lines.append(prefix + item_lines[0])
            lines.extend("  " + line for line in item_lines[1:])
        return "\n".join(lines) + "\n\n"

    text = "".join(_adf_to_text(child) for child in children)
    if node_type in {"paragraph", "heading", "codeBlock", "blockquote", "panel"}:
        return text.strip() + "\n\n" if text.strip() else ""
    if node_type == "doc":
        text = "\n".join(line.rstrip() for line in text.splitlines())
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def _text_to_adf(text: str) -> dict:
    """Turn the board's plain-text comment editor into Jira API v3's ADF.

    A paragraph per line preserves intentional line breaks without trying to
    invent formatting the local editor does not expose.
    """
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", **({"content": [{"type": "text", "text": line}]} if line else {})}
            for line in text.split("\n")
        ],
    }


def _parse_issue_links(fields) -> list[dict]:
    """Jira's issuelinks: each entry names the relationship from ONE side only — the side
    this issue is on decides whether to read `outwardIssue`/type.outward ("blocks") or
    `inwardIssue`/type.inward ("is blocked by"). A link missing both (deleted/inaccessible
    issue on the other end) is skipped rather than guessed at."""
    links = []
    for link in fields.get("issuelinks") or []:
        link_type = link.get("type") or {}
        if "outwardIssue" in link:
            other, label = link["outwardIssue"], link_type.get("outward", "relates to")
        elif "inwardIssue" in link:
            other, label = link["inwardIssue"], link_type.get("inward", "relates to")
        else:
            continue
        other_key = other.get("key")
        if not other_key:
            continue
        links.append({
            "key": other_key,
            "label": label,
            "summary": (other.get("fields") or {}).get("summary", ""),
        })
    return links


def get_config():
    jira = settings_store.read()["jira"]
    return {
        "base_url": (jira.get("baseUrl") or os.environ.get("JIRA_BASE_URL", "")).rstrip("/"),
        "email": jira.get("email") or os.environ.get("JIRA_EMAIL", ""),
        "api_token": jira.get("apiToken") or os.environ.get("JIRA_API_TOKEN", ""),
        "project": jira.get("projectKey") or os.environ.get("JIRA_PROJECT_KEY", "PROJ"),
        "sync_limit": _sync_limit(jira),
    }


DEFAULT_SYNC_LIMIT = 50


def _sync_limit(jira: dict) -> int:
    """How many tickets one discovery call pulls — the Settings page's syncLimit if set, else
    JIRA_SYNC_LIMIT, else DEFAULT_SYNC_LIMIT. Never lets a bad/blank value (an empty field, a
    typo) break discovery; it just falls back rather than raising."""
    raw = jira.get("syncLimit") or os.environ.get("JIRA_SYNC_LIMIT", "")
    try:
        value = int(raw)
        return value if value > 0 else DEFAULT_SYNC_LIMIT
    except (TypeError, ValueError):
        return DEFAULT_SYNC_LIMIT


def configured() -> bool:
    c = get_config()
    return bool(c["base_url"] and c["email"] and c["api_token"])


def create_ticket(summary: str, description: str = "", issue_type: str = "Task") -> dict:
    """Create a real Jira issue and return the board-facing minimum representation."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page")
    c = get_config()
    fields = {
        "project": {"key": c["project"]},
        "summary": summary,
        "issuetype": {"name": issue_type or "Task"},
    }
    if description:
        fields["description"] = _text_to_adf(description)
    resp = requests.post(
        f"{c['base_url']}/rest/api/3/issue", json={"fields": fields},
        auth=(c["email"], c["api_token"]), timeout=15,
    )
    resp.raise_for_status()
    created = resp.json()
    key = created.get("key")
    if not key:
        raise RuntimeError("Jira created the issue but did not return its key")
    return {
        "key": key, "summary": summary, "description": description,
        "url": f"{c['base_url']}/browse/{key}", "issueType": issue_type or "Task",
        "jiraStatus": "Backlog", "jiraPriority": "Medium", "source": "jira",
        "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "categories": [], "contentTags": [], "reviewed": False,
    }


def invalidate_cache():
    """Call after a Settings-page save — a new Jira instance/project can have
    a different workflow, so the cached status list (see
    get_workflow_statuses) can't be trusted across a config change."""
    _workflow_statuses_cache.pop(workspaces.current(), None)
    _assignable_users_cache.pop(workspaces.current(), None)


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _newest_tracked_created_at(data):
    latest = None
    for t in data["jiraTickets"].values():
        if (t.get("source") or "jira") != "jira":
            continue
        raw = t.get("createdAt")
        if not raw:
            continue
        try:
            dt = datetime.datetime.fromisoformat(raw)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        if latest is None or dt > latest:
            latest = dt
    return latest


def discover_new_tickets(db) -> dict:
    """Import untracked issues created or updated in the Jira discovery window.

    Moving an issue into the configured project changes its key and updated timestamp while
    preserving its creation date. Include recent updates and finish every incremental search
    page before importing, so tracked issues cannot fill the first page and hide moved ones.
    The first import still takes one page of the newest issues. New tickets get a best-effort
    category guess via auto_categorize.classify_many() — one batched call for every newly
    found ticket, not one CLI call each (that was the actual cost of "Test connection" taking
    a long time to import even 50 tickets) — but stay marked reviewed:false with the usual
    "new" badge regardless of whether the guess landed; a guess is not the same as human
    review. If classification fails for any reason every ticket still gets imported with empty
    categories, same as before this existed; a bad or missing guess must never block the
    import itself.

    A 6-hour safety margin on the cutoff means this can occasionally re-see
    an already-tracked ticket; the "already tracked" check below just skips
    those, so erring toward a wider window is harmless, unlike erring narrow
    and silently missing one."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()

    data = db.read()
    newest = _newest_tracked_created_at(data)
    # Nothing tracked yet (a brand-new workspace, before any original import) means there is no
    # cutoff to be incremental from — pull the newest page of the project (current work, not
    # ancient history) instead of bailing out with zero tickets forever.
    jql = f'project = {c["project"]} ORDER BY created DESC'
    if newest is not None:
        cutoff = (newest - datetime.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M")
        jql = f'project = {c["project"]} AND (created > "{cutoff}" OR updated > "{cutoff}") ORDER BY updated ASC, key ASC'

    query = {
        "jql": jql,
        "fields": ["summary", "description", "status", "priority", "reporter", "assignee", "created", "updated", "issuetype", "parent", "issuelinks"],
        "maxResults": c["sync_limit"],
    }
    issues_by_key = {}
    seen_tokens = set()
    while True:
        resp = requests.post(
            f"{c['base_url']}/rest/api/3/search/jql",
            json=query.copy(),
            auth=(c["email"], c["api_token"]),
            timeout=15,
        )
        resp.raise_for_status()
        page = resp.json()
        for issue in page.get("issues", []):
            issues_by_key[issue["key"]] = issue
        token = page.get("nextPageToken")
        if newest is None or not token or page.get("isLast"):
            break
        if token in seen_tokens:
            raise RuntimeError("Jira returned a repeated issue search page token")
        seen_tokens.add(token)
        query["nextPageToken"] = token

    new_issues = [issue for key, issue in issues_by_key.items() if key not in data["jiraTickets"]]
    classify_candidates = [
        {"key": issue["key"], "summary": issue.get("fields", {}).get("summary", ""),
         "description": _adf_to_text(issue.get("fields", {}).get("description"))}
        for issue in new_issues
    ]
    try:
        guesses = auto_categorize.classify_many(classify_candidates) if classify_candidates else {}
    except Exception:
        # Same "never block the import" guarantee classify() used to give per-ticket — a
        # broken/unauthenticated CLI just means every ticket lands uncategorized, not unimported.
        guesses = {}

    added = []
    for issue in new_issues:
        key = issue["key"]
        fields = issue.get("fields", {})
        summary = fields.get("summary", "")
        description = _adf_to_text(fields.get("description"))
        guess = guesses.get(key, [])
        db.update_ticket(key, {
            "key": key,
            "summary": summary,
            "description": description,
            "url": f"{c['base_url']}/browse/{key}",
            "issueType": (fields.get("issuetype") or {}).get("name", "Task"),
            "jiraStatus": (fields.get("status") or {}).get("name", ""),
            "jiraPriority": (fields.get("priority") or {}).get("name", ""),
            "reporter": (fields.get("reporter") or {}).get("displayName", ""),
            "assigneeAccountId": (fields.get("assignee") or {}).get("accountId", ""),
            "assigneeName": (fields.get("assignee") or {}).get("displayName", ""),
            "parentKey": (fields.get("parent") or {}).get("key") or "",
            "linkedIssues": _parse_issue_links(fields),
            "categories": guess,
            "suggestedCategories": guess,
            "team": "",
            "status": "pending",
            "reviewed": False,
            "createdAt": fields.get("created", ""),
            "updatedAt": fields.get("updated", ""),
        })
        added.append(key)

    return {"found": len(issues_by_key), "added": added}


def sync_all_tickets(db) -> dict:
    """Refresh Jira fields and content tags for every tracked ticket.

    Categories/team/notes remain human-owned. Tags are regenerated only when
    the Jira title or description hash changes, so periodic refreshes do not
    repeatedly spend model tokens on unchanged content.
    """
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()

    added = discover_new_tickets(db)["added"]

    data = db.read()
    keys = list(data["jiraTickets"].keys())
    changed_keys = []
    tag_candidates = []
    category_terms = []
    for category in content.read_categories():
        category_terms.extend([category.get("id", ""), category.get("name", "")])

    for batch in _chunks(keys, 50):
        jql = "key in (%s)" % ",".join(batch)
        resp = requests.post(
            # Atlassian retired the old /rest/api/3/search (410 Gone, confirmed
            # live 2026-09-06) in favor of this one — same request/response shape.
            f"{c['base_url']}/rest/api/3/search/jql",
            json={"jql": jql, "fields": ["summary", "description", "status", "priority", "assignee", "parent", "issuelinks"], "maxResults": len(batch)},
            auth=(c["email"], c["api_token"]),
            timeout=15,
        )
        resp.raise_for_status()
        for issue in resp.json().get("issues", []):
            key = issue["key"]
            fields = issue.get("fields", {})
            status_name = (fields.get("status") or {}).get("name")
            priority_name = (fields.get("priority") or {}).get("name")
            assignee_field = fields.get("assignee") or {}
            assignee_account_id = assignee_field.get("accountId", "")
            assignee_name = assignee_field.get("displayName", "")
            parent_key = (fields.get("parent") or {}).get("key") or ""
            linked_issues = _parse_issue_links(fields)
            ticket = data["jiraTickets"].get(key, {})
            summary = fields.get("summary") or ticket.get("summary", "")
            description = _adf_to_text(fields.get("description"))
            tag_source_hash = content_tags.source_hash(summary, description, category_terms)
            patch = {}
            if summary != ticket.get("summary", ""):
                patch["summary"] = summary
            if description != ticket.get("description", ""):
                patch["description"] = description
            if status_name and status_name != ticket.get("jiraStatus"):
                patch["jiraStatus"] = status_name
            if priority_name and priority_name != ticket.get("jiraPriority"):
                patch["jiraPriority"] = priority_name
            if assignee_account_id != (ticket.get("assigneeAccountId") or ""):
                patch["assigneeAccountId"] = assignee_account_id
                patch["assigneeName"] = assignee_name
            if parent_key != (ticket.get("parentKey") or ""):
                patch["parentKey"] = parent_key
            if linked_issues != (ticket.get("linkedIssues") or []):
                patch["linkedIssues"] = linked_issues
            if patch:
                db.update_ticket(key, patch)
                changed_keys.append(key)

            if tag_source_hash != ticket.get("contentTagSourceHash") or not ticket.get("contentTags"):
                tag_candidates.append({
                    "key": key,
                    "summary": summary,
                    "description": description,
                    "sourceHash": tag_source_hash,
                    "excludedTags": category_terms,
                })

    tagged = []
    tag_error = None
    if tag_candidates:
        try:
            generated = content_tags.generate(tag_candidates)
            for candidate in tag_candidates:
                tags = generated.get(candidate["key"])
                if not tags:
                    continue
                db.update_ticket(candidate["key"], {
                    "contentTags": tags,
                    "contentTagSourceHash": candidate["sourceHash"],
                })
                tagged.append(candidate["key"])
        except Exception as error:
            # Jira status/priority refresh still succeeds. Existing tags and
            # hashes remain unchanged so the next refresh retries generation.
            tag_error = str(error)

    return {
        "checked": len(keys), "updated": len(changed_keys), "changed": changed_keys,
        "added": added, "tagged": tagged, "tagError": tag_error,
    }


def set_priority(key: str, priority_name: str):
    """Push a priority change from the board back to the real Jira issue.
    Verified live 2026-09-06: PUT /rest/api/3/issue/{key} with
    {"fields": {"priority": {"name": ...}}} returns 204 on success."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.put(
        f"{c['base_url']}/rest/api/3/issue/{key}",
        json={"fields": {"priority": {"name": priority_name}}},
        auth=(c["email"], c["api_token"]),
        timeout=15,
    )
    resp.raise_for_status()


def _normalize_comment(comment: dict) -> dict:
    author = comment.get("author") or {}
    return {
        "id": str(comment.get("id") or ""),
        "body": _adf_to_text(comment.get("body")),
        "author": author.get("displayName") or "Jira user",
        "createdAt": comment.get("created") or "",
        "updatedAt": comment.get("updated") or "",
        # Jira decides this from project permissions at write time. The REST
        # response does not expose a reliable per-comment editable flag.
        "editable": True,
    }


def get_comments(key: str) -> list[dict]:
    """Read every comment currently visible to the configured Jira user."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    comments, start_at = [], 0
    while True:
        resp = requests.get(
            f"{c['base_url']}/rest/api/3/issue/{key}/comment",
            params={"startAt": start_at, "maxResults": 100},
            auth=(c["email"], c["api_token"]), timeout=15,
        )
        resp.raise_for_status()
        page = resp.json()
        batch = page.get("comments") or []
        comments.extend(_normalize_comment(item) for item in batch)
        start_at += len(batch)
        if not batch or start_at >= int(page.get("total", start_at)):
            break
    return comments


def add_comment(key: str, text: str) -> dict:
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.post(
        f"{c['base_url']}/rest/api/3/issue/{key}/comment",
        json={"body": _text_to_adf(text)}, auth=(c["email"], c["api_token"]), timeout=15,
    )
    resp.raise_for_status()
    return _normalize_comment(resp.json())


def update_comment(key: str, comment_id: str, text: str) -> dict:
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.put(
        f"{c['base_url']}/rest/api/3/issue/{key}/comment/{comment_id}",
        json={"body": _text_to_adf(text)}, auth=(c["email"], c["api_token"]), timeout=15,
    )
    resp.raise_for_status()
    return _normalize_comment(resp.json())


def set_assignee(key: str, account_id: str):
    """Push an assignee change from the board back to the real Jira issue.
    Same PUT /rest/api/3/issue/{key} shape set_priority already uses; an
    empty account_id clears the assignee — Jira Cloud's documented way to
    unassign an issue is a null assignee field, not a special sentinel id."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.put(
        f"{c['base_url']}/rest/api/3/issue/{key}",
        json={"fields": {"assignee": {"accountId": account_id} if account_id else None}},
        auth=(c["email"], c["api_token"]),
        timeout=15,
    )
    resp.raise_for_status()


# Keyed by workspace slug, same reasoning as _workflow_statuses_cache: a
# different workspace is a different Jira project with a different roster.
_assignable_users_cache: dict[str, list[dict]] = {}


def _known_team_names() -> set[str]:
    """Real people who've actually shown up as a reporter or an assignee on
    an already-synced ticket — used to narrow the raw Jira "assignable
    users" list (below) down to this board's actual team. On a permissive
    permission scheme (e.g. a Service Desk project where any licensed user
    can be assigned) that raw list is effectively the whole company —
    service accounts, automation bots, and everyone else included — not a
    useful dropdown. Reporters/assignees are stored by displayName only (the
    old `reporter` field never captured an accountId either), so the match
    below is by exact name, not id."""
    names = set()
    for ticket in db.read()["jiraTickets"].values():
        if ticket.get("reporter"):
            names.add(ticket["reporter"])
        if ticket.get("assigneeName"):
            names.add(ticket["assigneeName"])
    return names


def get_assignable_users() -> list[dict]:
    """Who Jira will actually let you set as one of this project's issues'
    assignee, narrowed to names this board has actually seen (see
    _known_team_names) — on a wide-open permission scheme the raw Jira list
    is effectively every user in the company, not "the team". Falls back to
    the unnarrowed list on a brand-new board with no synced history yet, so
    the dropdown is never empty just because nothing narrowed it.

    Cached per workspace like get_workflow_statuses: the roster doesn't
    change within a session, and a newly added teammate just won't appear in
    the dropdown until the next Settings-page save (which calls
    invalidate_cache()) or server restart — same trade-off already accepted
    for the status list."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    slug = workspaces.current()
    if slug not in _assignable_users_cache:
        c = get_config()
        resp = requests.get(
            f"{c['base_url']}/rest/api/3/user/assignable/search",
            params={"project": c["project"], "maxResults": 200},
            auth=(c["email"], c["api_token"]),
            timeout=15,
        )
        resp.raise_for_status()
        candidates = [
            {"accountId": u["accountId"], "displayName": u.get("displayName", u["accountId"])}
            for u in resp.json()
        ]
        known = _known_team_names()
        narrowed = [u for u in candidates if u["displayName"] in known]
        _assignable_users_cache[slug] = narrowed or candidates
    return _assignable_users_cache[slug]


def get_transitions(key: str) -> list[dict]:
    """The workflow moves (e.g. Backlog -> In Progress) actually available on
    this issue right now — Jira only allows moving along edges its own
    workflow defines, so this can't be a fixed status list."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.get(
        f"{c['base_url']}/rest/api/3/issue/{key}/transitions",
        auth=(c["email"], c["api_token"]),
        timeout=15,
    )
    resp.raise_for_status()
    return [
        {"id": t["id"], "name": t["to"]["name"]}
        for t in resp.json().get("transitions", [])
    ]


# Keyed by workspace slug: a different workspace is a different Jira instance
# and project, so its workflow is a different list.
_workflow_statuses_cache: dict[str, list[dict]] = {}


def get_workflow_statuses(sample_key: str) -> list[dict]:
    """The full status dropdown for the board's status-select — same list of
    {id, name} for every ticket in this project (verified live 2026-09-06:
    identical 6 statuses/ids on 5 real tickets sitting in 5 different
    statuses, i.e. this project's workflow allows moving from any status to
    any other), so it's fetched once from whichever tracked ticket is handy
    and cached, instead of hitting Jira again for every row's select. If a
    future workflow change makes this untrue, a stale entry just fails the
    POST with Jira's own error (surfaced + reverted in the UI) rather than
    silently doing the wrong thing. Cache is cleared on a Settings-page save —
    see invalidate_cache()."""
    slug = workspaces.current()
    if slug not in _workflow_statuses_cache:
        _workflow_statuses_cache[slug] = get_transitions(sample_key)
    return _workflow_statuses_cache[slug]


def transition_issue(key: str, transition_id: str):
    """Move an issue along one of the edges get_transitions() returned."""
    if not configured():
        raise RuntimeError("Jira sync not configured — set it up on the Settings page, or copy .env.example to .env")
    c = get_config()
    resp = requests.post(
        f"{c['base_url']}/rest/api/3/issue/{key}/transitions",
        json={"transition": {"id": transition_id}},
        auth=(c["email"], c["api_token"]),
        timeout=15,
    )
    resp.raise_for_status()
