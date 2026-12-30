"""Local work-management-platform server.

Serves the board UI and a REST API backed by one workspace's db.json (see db.py
and workspaces.py — which workspace depends on the request's ?w=), plus a
WebSocket endpoint that opens a real PTY running `claude`, bridged to an
xterm.js terminal in the browser — this is the part a sandboxed Artifact page
could never do.

SECURITY: bind to 127.0.0.1 only (see the __main__ block). This process can
spawn a real shell with the user's own permissions; it must never be reachable
from the network. No auth is added on top of that for v1 — localhost-only IS
the security boundary, by design, not an oversight.

WMP_HOST overrides the bind address, default unchanged. The one legitimate use
is Docker: a container's own 127.0.0.1 is a namespace Docker's -p/ports proxy
can't reach, so the Dockerfile/compose setup binds this to 0.0.0.0 *inside* the
container and moves the real boundary to the host-side publish instead
(`-p 127.0.0.1:4173:4173`, never a bare `-p 4173:4173`) — see the README's
Docker section. Outside a container, leave this unset.
"""
import asyncio
import datetime
import functools
import hashlib
import json
import mimetypes
import os
import pty
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Body, FastAPI, WebSocket, WebSocketException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect

import agent_launch
import agent_activity
import change_requests
import content
import category_management
import cost_analysis
import codex_sessions
import diagram_gen
import host_bridge_client
import pty_io
import spend_ledger
import terminal_draft
import ticket_draft
import db
import jira_sync
import memory_analysis
import manager_summary
import notion_sync
import settings_store
import workflow_insights
import workspaces
import workspace_agent

BASE_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = BASE_DIR / "public"
DEFAULT_WORKDIR = memory_analysis.DEFAULT_WORKDIR  # one WMP_DEFAULT_WORKDIR, read once
TRACKER_SYNC_INTERVAL_SECONDS = 600  # 10 minutes, for every configured tracker (Jira, Notion) — see .env.example
# A live CLI redraws its PTY continuously while it is thinking, running tools,
# or streaming a response, then goes completely quiet at the prompt.  Keep the
# UI's "working" signal alive across a couple of missed browser polls without
# equating the much longer-lived process itself with active work.
AGENT_ACTIVITY_WINDOW_SECONDS = 3.0
IDLE_REAPER_INTERVAL_SECONDS = 60

app = FastAPI()


def sessions_dir() -> Path:
    """Terminal transcripts belong to one board — see workspaces.py."""
    return workspaces.root() / "sessions"


def _workspace_opening_prompt(ticket_snapshot: list[dict] | None = None) -> str:
    """The board-agent contract. Ticket data is present only after explicit UI opt-in."""
    memory_path = memory_analysis.memory_dir_info()["path"]
    lines = [
        "You are the Ticket Terminal workspace agent. This conversation may span several tickets, "
        "an epic, architecture/productivity analysis, or work that is not a ticket yet.",
        f"The version-controlled shared memory repository is the source of truth and is available at {memory_path}. "
        "Use it when relevant and say which memories or skills materially informed the work.",
        "Do not assume you can see the board's tickets unless a ticket snapshot appears below.",
        "When the conversation becomes concrete tracked work, suggest (never automatically create) a ticket and "
        "finish that response with exactly: TICKET_PROPOSAL: {\"summary\":\"short title\",\"description\":\"context, why, and acceptance outcome\",\"type\":\"Task\"}",
    ]
    tickets = list(ticket_snapshot or [])[:100]
    if tickets:
        lines.append("The user explicitly shared this current filtered ticket snapshot:")
        for ticket in tickets:
            key = str(ticket.get("key") or "")[:80]
            summary = str(ticket.get("summary") or "")[:300]
            status = str(ticket.get("status") or "")[:80]
            lines.append(f"- {key} [{status}]: {summary}")
    else:
        lines.append("No ticket snapshot was shared. Ask before reasoning about the board's ticket set.")
    return "\n".join(lines)


# ---------- workspaces: which board is this request talking about ----------

class WorkspaceMiddleware:
    """Pin every request (and every WebSocket, for its whole life) to the
    workspace named by `?w=<slug>`; no `w` means the default workspace.

    Deliberately a raw ASGI middleware rather than `@app.middleware("http")`:
    BaseHTTPMiddleware runs the endpoint in a separate task, and it does not
    cover WebSockets at all — but a terminal WebSocket is exactly the
    long-lived, concurrently-open-with-another-workspace case this whole
    mechanism exists for. A raw middleware wraps the endpoint in the same
    context, so the ContextVar is set for the endpoint, for anything it
    `create_task`s, and for anything it hands to `asyncio.to_thread`.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        asked = parse_qs(scope.get("query_string", b"").decode()).get("w", [""])[0]
        try:
            slug = workspaces.resolve(asked)
        except workspaces.UnknownWorkspace:
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            response = JSONResponse({"ok": False, "error": "no such workspace"}, status_code=404)
            return await response(scope, receive, send)
        with workspaces.use(slug):
            await self.app(scope, receive, send)


app.add_middleware(WorkspaceMiddleware)


@app.on_event("startup")
async def _migrate_workspaces():
    """Idempotent, and a no-op on an install that has already been moved (or
    has nothing to move) — see workspaces.migrate_if_needed."""
    await asyncio.to_thread(workspaces.migrate_if_needed)


def _workspace_summary(entry: dict) -> dict:
    slug = entry["slug"]
    with workspaces.use(slug):
        try:
            ticket_count = len(db.read()["jiraTickets"])
        except Exception:
            ticket_count = 0
        connected = jira_sync.configured() or notion_sync.configured()
    return {
        "slug": slug,
        "name": entry.get("name") or slug,
        "createdAt": entry.get("createdAt") or "",
        "connected": connected,
        "ticketCount": ticket_count,
        "lastSyncAt": entry.get("lastSyncAt") or "",
        "syncing": sync_lock_for(slug).locked(),
    }


@app.get("/api/workspaces")
def get_workspaces():
    """The picker's whole data source. There is deliberately no merged view
    anywhere: workspaces are switched between, never combined."""
    registry = workspaces.read_registry()
    return {
        "ok": True,
        "defaultWorkspace": registry["defaultWorkspace"],
        "active": workspaces.current(),
        "workspaces": [_workspace_summary(w) for w in registry["workspaces"]],
    }


@app.post("/api/workspaces")
def post_workspace(body: dict = Body(...)):
    try:
        entry = workspaces.create(body.get("slug", ""), body.get("name", ""))
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    return {"ok": True, "workspace": _workspace_summary(entry)}


def _is_stale(last_sync_at: str) -> bool:
    if not last_sync_at:
        return True
    try:
        when = datetime.datetime.fromisoformat(last_sync_at)
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    age = (datetime.datetime.now(datetime.timezone.utc) - when).total_seconds()
    return age >= TRACKER_SYNC_INTERVAL_SECONDS


@app.post("/api/workspaces/{slug}/sync-if-stale")
async def workspace_sync_if_stale(slug: str):
    """Called when the board switches to a workspace. Starts a sync only if
    that workspace has not synced within TRACKER_SYNC_INTERVAL_SECONDS —
    otherwise flipping back and forth would restart an hour-long sync every
    time. Returns immediately either way and NEVER awaits the sync: the stored
    board renders now and the refresh lands when it lands."""
    try:
        target = workspaces.resolve(slug)
    except workspaces.UnknownWorkspace:
        return JSONResponse({"ok": False, "error": "no such workspace"}, status_code=404)
    last_sync_at = workspaces.get_last_sync_at(target)
    if sync_lock_for(target).locked() or not _is_stale(last_sync_at):
        return {"ok": True, "syncStarted": False, "lastSyncAt": last_sync_at}

    async def run_sync():
        with workspaces.use(target):
            try:
                result = await asyncio.to_thread(sync_trackers)
                for name, error in (result.get("errors") or {}).items():
                    print(f"[{name}-sync] {target}: {error}")
            except Exception as error:
                print(f"[tracker-sync] {target}: {error}")

    asyncio.create_task(run_sync())
    return {"ok": True, "syncStarted": True, "lastSyncAt": last_sync_at}


# Registry of background processes, keyed "<slug>|<provider>|<ticketKey>": two
# workspaces can both hold a ticket called DATAFLINT-7652, and a session open in
# each of them must stay alive at once — that is the whole point of running one
# server rather than two copies of it.
# {process_key: {'proc': Popen, 'master_fd': int, 'lock': Lock}}
# Processes stay alive even after WebSocket closes, so users can reconnect to them.
running_processes = {}
processes_lock = threading.Lock()
_idle_reaper_task = None
_change_request_scan_cache: dict[tuple[str, str, str], tuple[tuple | None, list[dict]]] = {}
_change_request_scan_lock = threading.Lock()
_change_request_response_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_ticket_cost_response_cache: dict[str, tuple[tuple, dict]] = {}
_ticket_cost_response_lock = threading.Lock()


def process_key_for(key: str, provider: str, slug: str | None = None) -> str:
    return f"{slug or workspaces.current()}|{provider}|{key}"


def _file_signature(path: Path) -> tuple[str, int, int] | None:
    """Cheap cache key for workspace JSON snapshots read by hot polling endpoints."""
    try:
        stat = path.stat()
        return str(path), stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def _ticket_cost_snapshot_signature() -> tuple:
    return (
        _file_signature(db.db_path()),
        _file_signature(content.data_dir() / "spend-ledger.json"),
    )


def _idle_timeout_minutes() -> int:
    try:
        return max(0, min(10_080, int(settings_store.read().get("agentIdleTimeoutMinutes") or 0)))
    except (TypeError, ValueError):
        return 0


def reap_idle_processes(now: float | None = None) -> list[str]:
    """Stop detached agent CLIs after the workspace's optional idle timeout.

    Connected terminals are never reaped.  The clock starts when the browser detaches and is
    extended by genuine prompt/output activity, so enabling this cannot kill an agent that is
    visibly working merely because its process itself is old.
    """
    now = time.monotonic() if now is None else now
    candidates: list[tuple[str, dict]] = []
    with processes_lock:
        for registry_key, info in list(running_processes.items()):
            slug = registry_key.split("|", 1)[0]
            with workspaces.use(slug):
                timeout = _idle_timeout_minutes() * 60
            if not timeout or info.get("ws") is not None:
                continue
            last_activity = max(
                info.get("started_at") or 0, info.get("detached_at") or 0,
                info.get("last_input_at") or 0, info.get("last_output_at") or 0,
            )
            if last_activity and now - last_activity >= timeout:
                candidates.append((registry_key, running_processes.pop(registry_key)))
    stopped = []
    for registry_key, info in candidates:
        slug = registry_key.split("|", 1)[0]
        with workspaces.use(slug):
            _terminate_process(registry_key, info, "idle-timeout")
        stopped.append(_wire_process_key(registry_key))
    return stopped


async def _idle_reaper_loop():
    while True:
        await asyncio.sleep(IDLE_REAPER_INTERVAL_SECONDS)
        await asyncio.to_thread(reap_idle_processes)


@app.on_event("startup")
async def _start_idle_reaper():
    global _idle_reaper_task
    _idle_reaper_task = asyncio.create_task(_idle_reaper_loop())


@app.on_event("shutdown")
async def _stop_idle_reaper():
    global _idle_reaper_task
    if _idle_reaper_task:
        _idle_reaper_task.cancel()
        _idle_reaper_task = None


# The ticket trackers this board can mirror. Each module exposes the same
# configured()/sync_all_tickets(db) pair; a ticket's `source` field (absent =
# "jira", the original) says which one a status/priority edit pushes back to.
TRACKERS = {"jira": jira_sync, "notion": notion_sync}


def ticket_source(ticket: dict) -> str:
    return ticket.get("source") or "jira"


# One lock per workspace, so a sync that takes an hour on a big board never
# blocks a two-second one next door.
_sync_locks: dict[str, threading.Lock] = {}
_sync_locks_guard = threading.Lock()


def sync_lock_for(slug: str | None = None) -> threading.Lock:
    slug = slug or workspaces.current()
    with _sync_locks_guard:
        return _sync_locks.setdefault(slug, threading.Lock())


def sync_trackers() -> dict:
    """Run every configured tracker's sync and merge the per-tracker results
    into one summary for the Refresh button. A failure in one tracker never
    blocks the other — it's reported under `errors` instead. Only one sync
    runs at a time: a first import can take minutes (a model call per new
    ticket), and the Refresh button landing on top of the 10-minute timer
    would otherwise double every one of those calls."""
    slug = workspaces.current()
    lock = sync_lock_for(slug)
    if not lock.acquire(blocking=False):
        return {"synced": [], "errors": {"sync": "a sync is already running — try again in a minute"}, "busy": True}
    try:
        return _sync_trackers_locked()
    finally:
        # Recorded success or failure alike: a failed sync still counts as
        # "recently attempted", so a broken tracker cannot re-trigger a full
        # sync on every switch back to its workspace.
        workspaces.set_last_sync_at(slug)
        lock.release()


def _sync_trackers_locked() -> dict:
    merged = {"synced": [], "errors": {}, "checked": 0, "updated": 0, "changed": [], "added": [],
              "categorized": [], "tagged": [], "tagError": None, "categoryError": None,
              "truncated": False, "mappingProblems": [], "sprints": []}
    for name, module in TRACKERS.items():
        if not module.configured():
            continue
        try:
            result = module.sync_all_tickets(db)
        except Exception as e:
            merged["errors"][name] = str(e)
            continue
        merged["synced"].append(name)
        merged["checked"] += result.get("checked", 0)
        merged["updated"] += result.get("updated", 0)
        for field in ("changed", "added", "categorized", "tagged"):
            merged[field].extend(result.get(field) or [])
        for field in ("tagError", "categoryError"):
            if result.get(field):
                merged[field] = ((merged[field] + " · ") if merged[field] else "") + f"{name}: {result[field]}"
        if result.get("truncated"):
            merged["truncated"] = True
        merged["mappingProblems"].extend(result.get("mappingProblems") or [])
        if result.get("sprints"):
            merged["sprints"] = result["sprints"]  # so the board's Refresh can roll its sprint selector over
    return merged


@app.on_event("startup")
async def _start_background_tracker_sync():
    async def loop_forever():
        while True:
            await asyncio.sleep(TRACKER_SYNC_INTERVAL_SECONDS)
            # The timer syncs the DEFAULT workspace and nothing else. Every
            # other workspace syncs when you switch to it, if it is stale —
            # see POST /api/workspaces/{slug}/sync-if-stale. The server never
            # needs to know which workspace a browser happens to be showing.
            try:
                with workspaces.use(workspaces.default_slug()):
                    result = await asyncio.to_thread(sync_trackers)
                for name, error in result["errors"].items():
                    print(f"[{name}-sync] background sync failed: {error}")
            except Exception as e:
                print(f"[tracker-sync] background sync failed: {e}")
    asyncio.create_task(loop_forever())


# ---------- REST: tickets / people / team options ----------

@app.get("/api/tickets")
def get_tickets():
    return db.read()["jiraTickets"]


@app.get("/api/workspace-agent")
def get_workspace_agent():
    record = workspace_agent.read()
    history = workspace_agent.history()
    for row in history:
        if not row["title"]:
            row["title"] = _workspace_session_title(row["key"], row["provider"])
    return {
        "ok": True,
        "history": history,
        "sessions": {provider: record.get(provider + "SessionId") if not record.get(provider + "DeletedAt") else None
                     for provider in ("claude", "codex")},
        "trackers": [name for name, tracker in TRACKERS.items() if tracker.configured()],
        "ticketContextShared": bool(record.get("ticketContextShared")),
        "ticketContextCount": int(record.get("ticketContextCount") or 0),
    }


@app.post("/api/workspace-agent/context")
def set_workspace_agent_context(body: dict = Body(...), session: str = workspace_agent.KEY):
    """Prepare the next explicit context injection; ticket access is opt-in, never implicit."""
    share = bool(body.get("shareTickets"))
    snapshot = body.get("tickets") if share and isinstance(body.get("tickets"), list) else []
    snapshot = [row for row in snapshot[:100] if isinstance(row, dict)]
    prompt = _workspace_opening_prompt(snapshot)
    record = workspace_agent.update({
        "openingPrompt": prompt,
        "ticketContextShared": share,
        "ticketContextCount": len(snapshot),
        "ticketContextUpdatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }, session)
    if record is None:
        return {"ok": False, "error": "Workspace session is no longer available."}
    return {"ok": True, "prompt": prompt, "ticketCount": len(snapshot)}


@app.post("/api/workspace-agent/sessions")
def new_workspace_agent_session(body: dict = Body(...)):
    provider = body.get("provider")
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    return {"ok": True, "session": workspace_agent.create(provider, datetime.datetime.now(datetime.timezone.utc).isoformat())}


@app.post("/api/workspace-agent/sessions/{key}/save")
def save_workspace_agent_session(key: str, provider: str):
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    record = workspace_agent.read(key, provider)
    if record is None or (key == workspace_agent.KEY and not (
        record.get(provider + "SessionId") or (provider == "codex" and record.get("codexSessionMarker"))
    )):
        return {"ok": False, "error": "Workspace session is no longer available."}
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    patch = {workspace_agent.session_field(key, provider, "savedAt"): now}
    return {"ok": workspace_agent.update(patch, key, provider) is not None}


@app.patch("/api/workspace-agent/sessions/{key}")
def rename_workspace_agent_session(key: str, provider: str, body: dict = Body(...)):
    title = body.get("title")
    if provider not in ("claude", "codex") or not isinstance(title, str):
        return {"ok": False, "error": "Invalid session name."}
    title = " ".join(title.split())
    if not title or len(title) > 100:
        return {"ok": False, "error": "Enter a session name between 1 and 100 characters."}
    if not _workspace_session_available(key, provider):
        return {"ok": False, "error": "Workspace session is no longer available."}
    field = workspace_agent.session_field(key, provider, "title")
    record = workspace_agent.update({field: title}, key, provider)
    return {"ok": record is not None, "title": title}


def _workspace_session_available(key, provider):
    record = workspace_agent.read(key, provider)
    return record is not None and (key != workspace_agent.KEY or bool(
        record.get(provider + "SessionId") or (provider == "codex" and record.get("codexSessionMarker"))
    ))


def _proposal_from_transcript(path: Path | None) -> dict | None:
    """Find the newest structured proposal in provider JSONL without asking another LLM."""
    if not path or not path.exists():
        return None
    try:
        raw = path.read_bytes()[-2_000_000:].decode("utf-8", errors="ignore")
    except OSError:
        return None
    strings = []

    def collect(value):
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for line in raw.splitlines():
        try:
            collect(json.loads(line))
        except ValueError:
            strings.append(line)
    decoder = json.JSONDecoder()
    proposals = []
    for text in strings:
        offset = 0
        marker = "TICKET_PROPOSAL:"
        while True:
            index = text.find(marker, offset)
            if index < 0:
                break
            try:
                value, used = decoder.raw_decode(text[index + len(marker):].lstrip())
                if isinstance(value, dict) and str(value.get("summary") or "").strip():
                    proposals.append({
                        "summary": str(value["summary"]).strip()[:255],
                        "description": str(value.get("description") or "").strip()[:12000],
                        "type": str(value.get("type") or "Task").strip()[:80],
                    })
                offset = index + len(marker) + used
            except (ValueError, TypeError):
                offset = index + len(marker)
    return proposals[-1] if proposals else None


def _workspace_agent_log(provider: str, record: dict | None = None) -> Path | None:
    if record is None:
        record = workspace_agent.read()
    session_id = record.get(provider + "SessionId")
    if not session_id:
        return None
    if provider == "claude":
        return memory_analysis.claude_project_dir(DEFAULT_WORKDIR) / f"{session_id}.jsonl"
    return memory_analysis.codex_transcript_path(session_id)


@functools.lru_cache(maxsize=128)
def _suggest_workspace_title(path, provider, signature):
    return agent_activity.suggest_workspace_title(path, provider)


def _workspace_session_title(key, provider, record=None):
    if record is None:
        record = workspace_agent.read(key, provider)
    if record is None:
        return None
    field = workspace_agent.session_field(key, provider, "title")
    if record.get(field):
        return record[field]
    log = _workspace_agent_log(provider, record)
    signature = _path_signature(log)
    if signature is None:
        return None
    try:
        title = _suggest_workspace_title(log, provider, signature)
    except OSError:
        return None
    if title:
        saved = workspace_agent.update({field: title}, key, provider, unless_set=field)
        return saved.get(field) if saved else None
    return None


@app.get("/api/workspace-agent/proposal")
def get_workspace_agent_proposal(provider: str = "claude"):
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    return {"ok": True, "proposal": _proposal_from_transcript(_workspace_agent_log(provider))}


@app.post("/api/workspace-agent/ticket-draft")
def create_workspace_agent_ticket_draft(provider: str = "claude", session: str = workspace_agent.KEY):
    """Synthesize a draft server-side; never inject a prompt into the interactive PTY."""
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    record = _resolve_workspace_session(provider, session)
    if record is None:
        return {"ok": False, "error": "Workspace session is no longer available."}
    log_path = _workspace_agent_log(provider, record)
    if not record.get(provider + "SessionId") or (session != workspace_agent.KEY and (not log_path or not log_path.is_file())):
        return {"ok": False, "error": "Send a message in this session before creating a ticket."}
    return _draft_workspace_ticket(provider, log_path, require_message=session != workspace_agent.KEY)


def _resolve_workspace_session(provider: str, key: str):
    record = workspace_agent.read(key, provider)
    if record is None:
        return None
    if provider == "codex" and not record.get("codexSessionId") and record.get("codexSessionMarker"):
        session_id = codex_sessions.find_session(record["codexSessionMarker"], DEFAULT_WORKDIR)
        if session_id:
            record = workspace_agent.update({"codexSessionId": session_id}, key, provider)
    return record


def _draft_workspace_ticket(provider, log_path, require_message=False):
    ticket = {"key": workspace_agent.KEY, "summary": "Workspace conversation",
              "description": "Cross-ticket planning and analysis"}
    try:
        story = agent_activity.read_story(log_path, provider, ticket)
        evidence = agent_activity.read_manager_evidence(log_path, provider, ticket)
        evidence["conversation"] = [
            message for message in evidence.get("conversation", [])
            if "You are the Ticket Terminal workspace agent" not in str(message.get("text") or "")
        ]
        if require_message and not any(message["role"] == "user" for message in evidence["conversation"]):
            return {"ok": False, "error": "Send a message in this session before creating a ticket."}
        return {"ok": True, "draft": ticket_draft.generate(story, evidence)}
    except Exception as error:
        return {"ok": False, "error": str(error)}


@app.post("/api/workspace-agent/tickets")
def create_workspace_agent_ticket(body: dict = Body(...)):
    """Create through the tracker API and optionally promote the workspace conversation."""
    with _workspace_promotion_lock:
        return _create_workspace_agent_ticket(body)


_workspace_promotion_lock = threading.Lock()


def _create_workspace_agent_ticket(body: dict):
    summary = str(body.get("summary") or "").strip()
    description = str(body.get("description") or "").strip()
    issue_type = str(body.get("type") or "Task").strip()
    source = str(body.get("source") or "").strip().lower()
    if not summary:
        return {"ok": False, "error": "ticket title cannot be empty"}
    tracker = TRACKERS.get(source)
    if tracker is None or not tracker.configured():
        return {"ok": False, "error": source + " is not configured"}
    provider = body.get("provider")
    session_key = body.get("session", workspace_agent.KEY)
    if not isinstance(session_key, str):
        return {"ok": False, "error": "Invalid workspace session."}
    move = body.get("moveConversation") and provider in ("claude", "codex")
    try:
        record = _resolve_workspace_session(provider, session_key) if move else None
        if move and "session" in body and not (record and record.get(provider + "SessionId")):
            return {"ok": False, "error": "This workspace conversation is no longer available to move."}
        ticket = tracker.create_ticket(summary, description, issue_type)
        db.update_ticket(ticket["key"], ticket)
        moved = False
        if record:
            patch = {}
            session_field = provider + "SessionId"
            if record.get(session_field):
                patch[session_field] = record[session_field]
            if provider == "codex" and record.get("codexSessionMarker"):
                patch["codexSessionMarker"] = record["codexSessionMarker"]
            if patch:
                promotion_contexts = ticket.get("agentPromotionContexts") if isinstance(ticket.get("agentPromotionContexts"), dict) else {}
                promotion_contexts = {**promotion_contexts, provider: {
                    "key": ticket["key"], "summary": ticket.get("summary") or summary,
                    "description": ticket.get("description") or description,
                    "url": ticket.get("url") or "", "source": source,
                }}
                patch["agentPromotionContexts"] = promotion_contexts
                db.update_ticket(ticket["key"], patch)
                clear = {session_field: None}
                if provider == "codex" and "codexSessionMarker" in patch:
                    clear["codexSessionMarker"] = None
                if session_key != workspace_agent.KEY:
                    clear["promotedTo"] = ticket["key"]
                workspace_agent.update(clear, session_key, provider)
                old_key = process_key_for(session_key, provider)
                new_key = process_key_for(ticket["key"], provider)
                with processes_lock:
                    process = running_processes.pop(old_key, None)
                    if process:
                        running_processes[new_key] = process
                moved = True
        return {"ok": True, "ticket": db.read()["jiraTickets"][ticket["key"]],
                "conversationMoved": moved, "provider": provider if moved else None}
    except Exception as error:
        return {"ok": False, "error": str(error)}


@app.patch("/api/tickets/{key}")
def patch_ticket(key: str, patch: dict = Body(...)):
    return db.update_ticket(key, patch)


@app.post("/api/tickets/{key}/notes")
def post_note(key: str, body: dict = Body(...)):
    return db.add_note(key, body.get("text", ""))


def _ticket_comment_target(key: str):
    ticket = db.read()["jiraTickets"].get(key)
    if ticket is None:
        return None, None, None
    source = ticket_source(ticket)
    return ticket, source, TRACKERS.get(source)


@app.get("/api/tickets/{key}/comments")
def get_ticket_comments(key: str):
    ticket, source, tracker = _ticket_comment_target(key)
    if ticket is None:
        return {"ok": False, "error": "no such ticket"}
    if tracker is None:
        return {"ok": False, "tracker": source, "error": "unsupported ticket source"}
    try:
        comments = tracker.get_comments(ticket if source == "notion" else key)
        return {"ok": True, "tracker": source, "comments": comments}
    except Exception as e:
        return {"ok": False, "tracker": source, "error": str(e)}


@app.post("/api/tickets/{key}/comments")
def add_ticket_comment(key: str, body: dict = Body(...)):
    ticket, source, tracker = _ticket_comment_target(key)
    if ticket is None:
        return {"ok": False, "error": "no such ticket"}
    if tracker is None:
        return {"ok": False, "tracker": source, "error": "unsupported ticket source"}
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "tracker": source, "error": "comment cannot be empty"}
    try:
        comment = tracker.add_comment(ticket if source == "notion" else key, text)
        return {"ok": True, "tracker": source, "comment": comment}
    except Exception as e:
        return {"ok": False, "tracker": source, "error": str(e)}


@app.patch("/api/tickets/{key}/comments/{comment_id}")
def update_ticket_comment(key: str, comment_id: str, body: dict = Body(...)):
    ticket, source, tracker = _ticket_comment_target(key)
    if ticket is None:
        return {"ok": False, "error": "no such ticket"}
    if tracker is None:
        return {"ok": False, "tracker": source, "error": "unsupported ticket source"}
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "tracker": source, "error": "comment cannot be empty"}
    try:
        comment = tracker.update_comment(ticket if source == "notion" else key, comment_id, text)
        return {"ok": True, "tracker": source, "comment": comment}
    except Exception as e:
        return {"ok": False, "tracker": source, "error": str(e)}


@app.get("/api/people")
def get_people():
    return db.read()["people"]


@app.put("/api/people/{person_id}")
def put_person(person_id: str, body: dict = Body(...)):
    return db.upsert_person(person_id, body)


@app.get("/api/team-options")
def get_team_options():
    return db.read()["teamOptions"]


@app.put("/api/team-options")
def put_team_options(body: dict = Body(...)):
    return db.set_team_options(body.get("options", []))


@app.get("/api/categories")
def get_categories():
    """Board lanes + their knowledge-base doc lists — see content.py for the
    real-data/gitignored-with-example-fallback pattern (same as db.py)."""
    return content.read_categories()


@app.put("/api/categories")
def put_categories(categories: list = Body(...), revision: str | None = None):
    """Written from the Settings page. The frontend sends the whole current
    array back (same pattern PUT /api/team-options already uses) — content.py
    rejects an empty/duplicate id or empty name before writing."""
    try:
        return {"ok": True, "categories": category_management.update_categories(categories, revision)}
    except ValueError as e:
        return {"ok": False, "error": str(e)}


def category_action(fn, *args):
    try:
        return {"ok": True, "data": fn(*args)}
    except (ValueError, TypeError) as error:
        return {"ok": False, "error": str(error)}


@app.post("/api/categories/{category_id}/diagram")
def generate_category_diagram(category_id: str):
    """Drafts (or redrafts) one overarching Mermaid diagram for a category's whole subject
    from all of its linked memories at once — see diagram_gen.generate_category_diagram. Not
    part of category_management's revision-tracked edits; see content.set_category_diagram."""
    try:
        categories = content.read_categories()
        cat = next((c for c in categories if c.get("id") == category_id), None)
        if cat is None:
            return {"ok": False, "error": "no such category"}
        graph_nodes = {n["id"]: n for n in memory_analysis.read_graph()["nodes"]}
        memories = []
        for memory_id in cat.get("memories") or []:
            body = memory_analysis.read_doc(memory_id)
            if body is None:
                continue
            memories.append({"id": memory_id, "description": graph_nodes.get(memory_id, {}).get("description", ""), "body": body})
        if not memories:
            return {"ok": False, "error": "this category has no linked memories to diagram"}
        mermaid = diagram_gen.generate_category_diagram(cat.get("name", category_id), memories)
        if mermaid is None:
            return {"ok": False, "error": "diagram generation failed (claude not authenticated, timed out, or returned nothing usable)"}
        diagram = {"mermaid": mermaid, "generatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        content.set_category_diagram(category_id, diagram)
        return {"ok": True, "diagram": diagram}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/category-management")
def category_status():
    return category_action(category_management.status)


@app.put("/api/category-management/profile")
def category_profile(body: dict = Body(...)):
    return category_action(category_management.profile, body)


@app.post("/api/category-management/scan")
def category_scan():
    return category_action(category_management.start_scan)


@app.post("/api/category-management/reviews/{review_id}")
def category_decision(review_id: str, body: dict = Body(...)):
    return category_action(category_management.decide, review_id, body)


@app.post("/api/category-management/restore/{version}")
def category_restore(version: str):
    return category_action(category_management.restore, version)


@app.on_event("startup")
async def start_category_scanner():
    """Scheduled category scans run for the DEFAULT workspace only, matching
    the tracker-sync timer: a scan spends model tokens, and the server has no
    way to know which board anyone is looking at. Another workspace's scans
    are on-demand from its own Settings page, where they run in that
    workspace's context (see category_management.start_scan)."""
    def in_default(fn):
        with workspaces.use(workspaces.default_slug()):
            return fn()

    await asyncio.to_thread(in_default, category_management.status)

    async def category_loop():
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(in_default, category_management.maybe_scan)
            except Exception as error:
                print(f"[category-scan] {error}")
    app.state.category_scan_task = asyncio.create_task(category_loop())


@app.on_event("shutdown")
async def stop_category_scanner():
    task = getattr(app.state, "category_scan_task", None)
    if task:
        task.cancel()


@app.get("/api/docs/{doc_id}")
def get_doc(doc_id: str):
    doc = content.read_doc(doc_id)
    if doc is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, **doc}


@app.get("/api/config")
def get_config():
    """The few org-specific values the frontend needs but shouldn't hardcode."""
    return {
        "jiraBaseUrl": jira_sync.get_config()["base_url"],
        "jiraConfigured": jira_sync.configured(),
        "notionConfigured": notion_sync.configured(),
    }


@app.get("/api/settings")
def get_settings():
    """Effective config the Settings page displays — merges this workspace's settings.json
    over the .env fallback (see jira_sync.get_config / memory_analysis.
    memory_dir_info for the precedence rule). The Jira API token is never
    round-tripped back to the browser once saved — only whether one is set and
    a last-4-chars preview, matching the usual write-only-secret pattern."""
    jira = jira_sync.get_config()
    token = jira["api_token"]
    notion = notion_sync.get_config()
    mem_info = memory_analysis.memory_dir_info()
    return {
        "jira": {
            "baseUrl": jira["base_url"],
            "email": jira["email"],
            "projectKey": jira["project"],
            "syncLimit": jira["sync_limit"],
            "apiTokenSet": bool(token),
            "apiTokenPreview": _secret_preview(token),
        },
        "notion": {
            "clientId": notion["client_id"],
            "clientSecretSet": bool(notion["client_secret"]),
            "clientSecretPreview": _secret_preview(notion["client_secret"]),
            "redirectUri": notion["redirect_uri"],
            "connected": bool(notion["access_token"]),
            "authMode": notion["auth_mode"],
            "workspaceName": notion["workspace_name"],
            "accessTokenPreview": _secret_preview(notion["access_token"]),
            "databaseId": notion["database_id"],
            "statusProperty": notion["status_property"],
            "priorityProperty": notion["priority_property"],
            "lastOauthError": notion_sync.last_oauth_error,
        },
        "memoryDir": str(mem_info["path"]),
        "memoryDirSource": mem_info["source"],
        "agentIdleTimeoutMinutes": _idle_timeout_minutes(),
    }


def _secret_preview(secret: str) -> str:
    return ("••••" + secret[-4:]) if len(secret) >= 4 else ("set" if secret else "")


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    """Partial update — an omitted/blank jira.apiToken leaves the stored token
    unchanged (see settings_store.update). Clears the cached Jira workflow-
    status list since a new instance/project can have a different workflow.

    Sending notion.sprintActiveMarker is the user answering "which status
    means the sprint is running?" themselves, so it is recorded as confirmed
    and inference stops overwriting it; sending it blank clears both fields
    and hands the question back to inference."""
    body = dict(body or {})
    if "agentIdleTimeoutMinutes" in body:
        try:
            body["agentIdleTimeoutMinutes"] = max(0, min(10_080, int(body["agentIdleTimeoutMinutes"] or 0)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "idle timeout must be a number of minutes"}
    notion_patch = body.get("notion") or {}
    notion_patch.pop("sprintActiveMarkerSource", None)  # server-owned flag: only the marker branch below may set it
    settings_store.update(body)
    if "sprintActiveMarker" in notion_patch:
        marker = (notion_patch.get("sprintActiveMarker") or "").strip()
        settings_store.set_section_fields("notion", {
            "sprintActiveMarker": marker,
            "sprintActiveMarkerSource": "confirmed" if marker else "",
        })
    jira_sync.invalidate_cache()
    notion_sync.invalidate_cache()
    return {"ok": True}


# ---------- Notion: OAuth handshake + database picker ----------

@app.get("/api/notion/oauth/start")
def notion_oauth_start():
    """Browser navigates here (a plain link, not fetch) and gets bounced to
    Notion's consent screen; Notion sends it back to /oauth/callback below."""
    try:
        return RedirectResponse(notion_sync.build_authorize_url(), status_code=302)
    except Exception as e:
        notion_sync.last_oauth_error = str(e)
        return RedirectResponse("/#/settings", status_code=302)


@app.get("/api/notion/oauth/callback")
def notion_oauth_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    """Notion's redirect target. Validates the CSRF state we issued, swaps the
    one-time code for a workspace token, and lands the user back on Settings —
    which re-reads /api/settings and shows the connected workspace (or the
    error stashed in notion_sync.last_oauth_error)."""
    origin = notion_sync.consume_oauth_state(state) if not error else None
    if error:
        notion_sync.last_oauth_error = error_description or error
    elif origin is None:
        notion_sync.last_oauth_error = "OAuth state didn't match (expired or replayed) — click Connect with Notion again"
    elif not workspaces.exists(origin):
        notion_sync.last_oauth_error = "the workspace this connection was started from no longer exists"
    else:
        # Notion's callback carries no ?w=, so the middleware resolved this
        # request to the default workspace. Store into the one the flow
        # actually began in, or connecting from a second workspace would
        # overwrite the default's token.
        try:
            with workspaces.use(origin):
                notion_sync.exchange_code(code)
            notion_sync.last_oauth_error = None
        except Exception as e:
            notion_sync.last_oauth_error = str(e)
    return RedirectResponse(_settings_hash(origin), status_code=302)


def _settings_hash(slug: str | None) -> str:
    """Back to the Settings page OF THE WORKSPACE the flow began in."""
    if not slug or slug == workspaces.default_slug():
        return "/#/settings"
    return "/#/w/" + slug + "/settings"


@app.post("/api/notion/token")
def notion_set_token(body: dict = Body(...)):
    """The primary, no-OAuth path: a personal internal-integration secret.
    Validated before being stored, so a bad paste leaves any existing
    connection untouched."""
    token = (body.get("token") or "").strip()
    if not token:
        return {"ok": False, "error": "paste an integration token"}
    try:
        notion_sync.set_internal_token(token)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/notion/disconnect")
def notion_disconnect():
    notion_sync.disconnect()
    notion_sync.last_oauth_error = None
    return {"ok": True}


@app.get("/api/notion/databases")
def notion_databases():
    if not notion_sync.connected():
        return {"ok": False, "error": "not connected"}
    try:
        return {"ok": True, "databases": notion_sync.list_databases()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/notion/options")
def notion_options():
    """Status/priority choices for Notion tickets' selects + the column list
    for the Settings page's mapping pickers."""
    if not notion_sync.configured():
        return {"ok": False, "error": "not configured"}
    try:
        return {"ok": True, **notion_sync.get_options()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/sync-notion")
def sync_notion():
    if not notion_sync.configured():
        return {"ok": False, "error": "not configured — connect Notion and pick a database on the Settings page"}
    lock = sync_lock_for()
    if not lock.acquire(blocking=False):
        return {"ok": False, "error": "a sync is already running — try again in a minute"}
    try:
        return {"ok": True, **notion_sync.sync_all_tickets(db)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        lock.release()


@app.post("/api/sync")
def sync_all():
    """What the board's Refresh button calls: every configured tracker at once."""
    result = sync_trackers()
    if result.get("busy"):
        return {"ok": False, "error": result["errors"]["sync"]}
    if not result["synced"] and not result["errors"]:
        return {"ok": False, "error": "no tracker configured — set up Jira or Notion on the Settings page"}
    if not result["synced"]:
        return {"ok": False, "error": " · ".join(f"{k}: {v}" for k, v in result["errors"].items())}
    return {"ok": True, **result}


@app.post("/api/sync-jira")
def sync_jira():
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    lock = sync_lock_for()
    if not lock.acquire(blocking=False):
        return {"ok": False, "error": "a sync is already running — try again in a minute"}
    try:
        result = jira_sync.sync_all_tickets(db)
        return {"ok": True, **result}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        lock.release()


@app.patch("/api/tickets/{key}/jira-priority")
def patch_jira_priority(key: str, body: dict = Body(...)):
    priority = body.get("priority", "")
    ticket = db.read()["jiraTickets"].get(key, {})
    if ticket_source(ticket) == "notion":
        try:
            notion_sync.set_priority(ticket, priority)
            db.update_ticket(key, {"jiraPriority": priority})
            return {"ok": True, "jiraPriority": priority}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    try:
        jira_sync.set_priority(key, priority)
        db.update_ticket(key, {"jiraPriority": priority})
        return {"ok": True, "jiraPriority": priority}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.patch("/api/tickets/{key}/jira-assignee")
def patch_jira_assignee(key: str, body: dict = Body(...)):
    account_id = body.get("accountId", "")
    display_name = body.get("displayName", "")
    ticket = db.read()["jiraTickets"].get(key, {})
    if ticket_source(ticket) == "notion":
        return {"ok": False, "error": "assignee editing isn't available for Notion-sourced tickets yet"}
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    try:
        jira_sync.set_assignee(key, account_id)
        db.update_ticket(key, {"assigneeAccountId": account_id, "assigneeName": display_name})
        return {"ok": True, "assigneeAccountId": account_id, "assigneeName": display_name}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/jira-assignable-users")
def get_jira_assignable_users():
    """The one shared assignee-option list every Jira ticket's assignee
    <select> renders from — see jira_sync.get_assignable_users for why this
    is cached instead of a per-ticket GET. Every candidate carries a `hidden`
    flag from the board's own curated allowlist (Settings -> "Jira assignees
    shown") — still returned here rather than filtered out, so the Settings
    page can show (and let you reverse) a hidden entry; it's the ticket
    row's <select> that actually excludes hidden ones from its options."""
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    try:
        hidden = set(db.read().get("hiddenAssignees", []))
        users = jira_sync.get_assignable_users()
        return {"ok": True, "users": [dict(u, hidden=u["accountId"] in hidden) for u in users]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/hidden-assignees")
def get_hidden_assignees():
    return {"ids": db.read().get("hiddenAssignees", [])}


@app.put("/api/hidden-assignees")
def put_hidden_assignees(body: dict = Body(...)):
    return {"ids": db.set_hidden_assignees(body.get("ids", []))}


@app.get("/api/jira-statuses")
def get_jira_statuses():
    """The one shared status list every ticket's status <select> renders from
    — see jira_sync.get_workflow_statuses for why this is safe to cache
    instead of a per-ticket GET."""
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    try:
        keys = [k for k, t in db.read()["jiraTickets"].items() if ticket_source(t) == "jira"]
        if not keys:
            return {"ok": True, "statuses": []}
        return {"ok": True, "statuses": jira_sync.get_workflow_statuses(keys[0])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/ticket-costs")
def get_ticket_costs(refresh: bool = False):
    """Per-session cost from the real codeburn CLI, keyed by claudeSessionId — see
    cost_analysis.get_session_costs for why this shells out instead of reimplementing
    codeburn's pricing logic."""
    try:
        workspace = workspaces.current()
        if not refresh:
            signature = _ticket_cost_snapshot_signature()
            with _ticket_cost_response_lock:
                cached = _ticket_cost_response_cache.get(workspace)
                if cached and cached[0] == signature:
                    return cached[1]
        tickets = db.read()["jiraTickets"]
        scanned = False
        if refresh:
            costs, scanned = cost_analysis.get_session_costs_cached(_ticket_transcript_signature(tickets))
            spend_ledger.sync_from_costs(tickets, costs)
        else:
            # Board loads are reads over the durable snapshot.  Only real transcript
            # activity (the browser calls ?refresh=true) or the explicit Insights refresh
            # launches codeburn.
            costs = {str(row.get("sessionId")): row for row in spend_ledger.read_entries()
                     if row.get("sessionId")}
        ticket_costs = {}
        for key, ticket in tickets.items():
            for provider in ("claude", "codex"):
                sid = ticket.get(provider + "SessionId")
                if provider == "codex" and not sid and ticket.get("codexSessionMarker"):
                    sid = codex_sessions.find_session(ticket["codexSessionMarker"], (ticket.get("workDir") if os.path.isdir(ticket.get("workDir") or "") else DEFAULT_WORKDIR))
                    if sid:
                        db.update_ticket(key, {"codexSessionId": sid})
                if sid and sid in costs:
                    ticket_costs[provider + ":" + key] = {**costs[sid], "provider": provider}
        result = {"ok": True, "costs": ticket_costs, "scanned": scanned}
        # A refresh can rewrite the ledger; capture the resulting signature so both old
        # tabs and new activity-driven clients get an O(1) read on the next board poll.
        cached_result = {**result, "scanned": False}
        with _ticket_cost_response_lock:
            _ticket_cost_response_cache[workspace] = (_ticket_cost_snapshot_signature(), cached_result)
        return result
    except FileNotFoundError:
        return {"ok": False, "error": "codeburn is not installed (npm install -g codeburn)"}
    except subprocess.CalledProcessError as e:
        return {"ok": False, "error": "codeburn exited with an error: " + (e.stderr or str(e))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/memory-graph")
def get_memory_graph():
    """The real memory corpus as a graph — see memory_analysis.read_graph."""
    try:
        return {"ok": True, **memory_analysis.read_graph()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/memory-graph/{memory_id}")
def get_memory_doc(memory_id: str):
    content = memory_analysis.read_doc(memory_id)
    if content is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "content": content}


@app.put("/api/memory-graph/{memory_id}")
def put_memory_doc(memory_id: str, body: dict = Body(...)):
    try:
        memory_analysis.write_doc(memory_id, body.get("content", ""))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/memory-graph/{memory_id}/diagram")
def generate_memory_diagram(memory_id: str):
    """Drafts (or redrafts) a ```mermaid diagram for this memory's body via `claude -p` — see
    diagram_gen.generate. Splices the result into the doc and writes it back, same as a normal
    PUT, so the frontend can treat the response identically to /api/memory-graph/{id}'s GET."""
    try:
        body = memory_analysis.read_doc(memory_id)
        if body is None:
            return {"ok": False, "error": "not found"}
        mem_type = next((n["type"] for n in memory_analysis.read_graph()["nodes"] if n["id"] == memory_id), "")
        diagram = diagram_gen.generate(body, mem_type)
        if diagram is None:
            return {"ok": False, "error": "diagram generation failed (claude not authenticated, timed out, or returned nothing usable)"}
        new_body = memory_analysis.splice_diagram(body, diagram)
        memory_analysis.write_doc(memory_id, new_body)
        return {"ok": True, "content": new_body}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/ticket-memory-usage")
def get_ticket_memory_usage():
    """Per-ticket memory access, keyed by both the raw sessionId and "<provider>:<ticketKey>"
    for claude/codex tickets alike — see memory_analysis.all_ticket_memory_usage for why this
    only counts a direct file reference (a Grep/Glob sweep isn't attributed to one file, so is
    deliberately left out rather than approximated)."""
    try:
        tickets = db.read()["jiraTickets"]
        return {"ok": True, "usage": memory_analysis.all_ticket_memory_usage(tickets, DEFAULT_WORKDIR)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/agent-activity/{key}")
def get_agent_activity(key: str, provider: str = "claude", limit: int = 100):
    """Structured tool history for one ticket terminal, from durable JSONL."""
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider", "events": []}
    is_workspace = key == workspace_agent.KEY or key.startswith(workspace_agent.KEY + "-")
    record = _resolve_workspace_session(provider, key) if is_workspace else None
    if is_workspace and record is None:
        return {"ok": False, "error": "Workspace session is no longer available.", "events": []}
    ticket = ({**record, "key": key, "summary": "Workspace conversation",
               "description": "Cross-ticket planning and analysis"}
              if is_workspace else db.read()["jiraTickets"].get(key))
    if ticket is None:
        return {"ok": False, "error": "no such ticket", "events": []}
    session_id = ticket.get(provider + "SessionId")
    if not session_id:
        summary = agent_activity.summarize_activity([], ticket)
        summary["story"] = agent_activity.read_story(None, provider, ticket)
        return {"ok": True, "events": [], "summary": summary, "sessionId": None}
    if provider == "claude":
        cwd = ticket.get("workDir") or DEFAULT_WORKDIR
        if not os.path.isdir(cwd):
            cwd = DEFAULT_WORKDIR
        log_path = memory_analysis.claude_project_dir(cwd) / f"{session_id}.jsonl"
    else:
        log_path = memory_analysis.codex_transcript_path(session_id)
    try:
        events = agent_activity.read_activity(log_path, provider, memory_analysis.memory_dir_info()["path"], limit)
        summary = agent_activity.summarize_activity(events, ticket)
        summary["story"] = agent_activity.read_story(log_path, provider, ticket)
        return {"ok": True, "events": events, "summary": summary, "sessionId": session_id}
    except Exception as e:
        return {"ok": False, "error": str(e), "events": [], "sessionId": session_id}


@app.get("/api/workspace-agent/stats")
def get_workspace_agent_stats(provider: str = "claude", session: str = workspace_agent.KEY):
    """Live cost and memory use for the board-level session, cached by transcript revision."""
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    record = _resolve_workspace_session(provider, session)
    if record is None:
        return {"ok": False, "error": "Workspace session is no longer available."}
    session_id = record.get(provider + "SessionId")
    if not session_id:
        return {"ok": True, "sessionId": None, "cost": None, "memory": {}}
    log_path = _workspace_agent_log(provider, record)
    title = _workspace_session_title(session, provider, record)
    try:
        costs, scanned = cost_analysis.get_session_costs_cached(
            _ticket_transcript_signature(db.read()["jiraTickets"]) +
            ((session, provider, session_id, _path_signature(log_path)),)
        )
        if provider == "claude":
            usage = memory_analysis.session_memory_usage(DEFAULT_WORKDIR, session_id)
        else:
            usage = memory_analysis.codex_session_memory_usage(session_id)
        return {"ok": True, "sessionId": session_id, "title": title, "cost": costs.get(session_id),
                "memory": usage, "scanned": scanned}
    except FileNotFoundError:
        return {"ok": True, "sessionId": session_id, "title": title, "cost": None, "memory": {},
                "warning": "codeburn is not installed"}
    except Exception as error:
        return {"ok": False, "error": str(error), "sessionId": session_id, "title": title, "memory": {}}


def _ticket_session_log(ticket: dict, provider: str):
    session_id = ticket.get(provider + "SessionId")
    if not session_id:
        return None
    if provider == "claude":
        cwd = ticket.get("workDir") or DEFAULT_WORKDIR
        if not os.path.isdir(cwd):
            cwd = DEFAULT_WORKDIR
        return memory_analysis.claude_project_dir(cwd) / f"{session_id}.jsonl"
    return memory_analysis.codex_transcript_path(session_id)


def _path_signature(path: Path | None) -> tuple[int, int] | None:
    try:
        stat = path.stat() if path else None
        return (stat.st_size, stat.st_mtime_ns) if stat else None
    except OSError:
        return None


def _ticket_transcript_signature(tickets: dict) -> tuple:
    """Cheap invalidation key for the codeburn cache: only TT-linked transcripts."""
    return tuple(sorted(
        (key, provider, str(ticket.get(provider + "SessionId") or ""),
         _path_signature(_ticket_session_log(ticket, provider)))
        for key, ticket in tickets.items()
        for provider in ("claude", "codex")
        if ticket.get(provider + "SessionId")
    ))


def _manager_summary_signature(ticket: dict, provider: str, log_path: Path | None) -> str:
    if log_path and log_path.exists():
        stat = log_path.stat()
        transcript = f"{stat.st_size}:{stat.st_mtime_ns}"
    else:
        transcript = "no-transcript"
    source = json.dumps({
        "provider": provider, "sessionId": ticket.get(provider + "SessionId"),
        "promptVersion": manager_summary.PROMPT_VERSION,
        "summary": ticket.get("summary"), "description": ticket.get("description"),
        "transcript": transcript,
    }, sort_keys=True, default=str)
    return hashlib.sha256(source.encode()).hexdigest()


@app.post("/api/manager-summary/{key}")
def generate_manager_summary(key: str, provider: str = "claude", refresh: bool = False):
    """Generate once per transcript revision and persist the architectural brief."""
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "unknown provider"}
    ticket = db.read()["jiraTickets"].get(key)
    if ticket is None:
        return {"ok": False, "error": "no such ticket"}
    log_path = _ticket_session_log(ticket, provider)
    signature = _manager_summary_signature(ticket, provider, log_path)
    stored = ticket.get("managerSummaries") if isinstance(ticket.get("managerSummaries"), dict) else {}
    cached = stored.get(provider) if isinstance(stored.get(provider), dict) else {}
    if not refresh and cached.get("signature") == signature and isinstance(cached.get("brief"), dict):
        return {"ok": True, "brief": cached["brief"], "cached": True}
    try:
        events = agent_activity.read_activity(log_path, provider, memory_analysis.memory_dir_info()["path"], 100)
        evidence = agent_activity.read_manager_evidence(log_path, provider, ticket)
        brief = manager_summary.generate(ticket, evidence, events)
        stored = {**stored, provider: {
            "signature": signature, "brief": brief,
            "generatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }}
        db.update_ticket(key, {"managerSummaries": stored})
        return {"ok": True, "brief": brief, "cached": False}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _refresh_ticket_change_requests(key: str):
    """Discover and durably materialize PR/MR links from structured sessions.

    This is an explicit POST because discovery can add records to the ticket.
    Once materialized, a link survives restarts and transcript-tail limits.
    """
    ticket = db.read()["jiraTickets"].get(key)
    if ticket is None:
        return {"ok": False, "error": "no such ticket", "changeRequests": []}
    stored = ticket.get("changeRequests") if isinstance(ticket.get("changeRequests"), list) else []
    legacy = [{"url": ticket["mrLink"], "source": "legacy-manual"}] if ticket.get("mrLink") else []
    discovered = []
    try:
        for provider in ("claude", "codex"):
            log_path = _ticket_session_log(ticket, provider)
            signature = (
                str(ticket.get(provider + "SessionId") or ""),
                str(log_path or ""),
                _path_signature(log_path),
            )
            cache_key = (workspaces.current(), key, provider)
            with _change_request_scan_lock:
                cached = _change_request_scan_cache.get(cache_key)
            if cached and cached[0] == signature:
                provider_links = cached[1]
            else:
                provider_links = change_requests.read_change_requests(log_path, provider)
                with _change_request_scan_lock:
                    _change_request_scan_cache[cache_key] = (signature, provider_links)
            discovered.extend(provider_links)
        merged = change_requests.merge_change_requests(stored, legacy, discovered)
        if merged != stored:
            db.update_ticket(key, {"changeRequests": merged})
        return {"ok": True, "changeRequests": merged}
    except Exception as e:
        return {"ok": False, "error": str(e), "changeRequests": change_requests.merge_change_requests(stored, legacy)}


@app.post("/api/tickets/{key}/change-requests/refresh")
def refresh_ticket_change_requests(key: str):
    """Coalesce duplicate expanded-row/tab polling before it reparses db.json.

    Transcript-level caching inside the helper guarantees the actual session scan only runs
    after size/mtime changes. This short response cache also protects the server from older
    already-open browser tabs that still carry the former four-second timer.
    """
    cache_key = (workspaces.current(), key)
    now = time.monotonic()
    with _change_request_scan_lock:
        cached = _change_request_response_cache.get(cache_key)
        if cached and now - cached[0] < 10:
            return cached[1]
    result = _refresh_ticket_change_requests(key)
    with _change_request_scan_lock:
        _change_request_response_cache[cache_key] = (time.monotonic(), result)
    return result


@app.post("/api/insights/refresh")
def refresh_insights():
    """Explicitly refresh the durable cost snapshot and lifetime diagnostics.

    Date-window changes never call this: they remain cheap reads over spend-ledger.json.
    """
    try:
        tickets = db.read()["jiraTickets"]
        result = spend_ledger.sync_from_costs(tickets)
        workflow_insights.clear_diagnostic_cache()
        return {"ok": True, **result}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/insights")
def get_insights(start: str | None = None, end: str | None = None):
    """Cost/performance/caching dashboard data — see workflow_insights.compute_insights. Pure
    computation over the spend ledger + codeburn + existing memory-usage stats; never calls an
    LLM."""
    try:
        tickets = db.read()["jiraTickets"]
        live_entries = _live_spend_entries()
        return {"ok": True, "data": workflow_insights.compute_insights(
            tickets, DEFAULT_WORKDIR, live_entries, start=start, end=end,
        )}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/memory-graph/stats")
def get_memory_graph_stats():
    """Per-memory metadata: which categories reference it, how many tickets read it."""
    try:
        tickets = db.read()["jiraTickets"]
        graph = memory_analysis.read_graph()
        usage = memory_analysis.all_ticket_memory_usage(tickets, DEFAULT_WORKDIR)

        stats = {}
        for node in graph["nodes"]:
            mid = node["id"]
            stats[mid] = {"referencedBy": [], "readByTickets": 0}

        # Find categories that reference each memory
        # This would need CATEGORIES from the frontend — for now, just count ticket reads
        for session_usage in usage.values():
            for mid in session_usage:
                if mid in stats:
                    stats[mid]["readByTickets"] += 1

        return {"ok": True, "stats": stats}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/tickets/{key}/jira-transition")
def post_jira_transition(key: str, body: dict = Body(...)):
    transition_id = body.get("transitionId", "")
    status_name = body.get("statusName", "")
    ticket = db.read()["jiraTickets"].get(key, {})
    if ticket_source(ticket) == "notion":
        # Notion has no workflow edges — any status option is reachable directly.
        try:
            notion_sync.set_status(ticket, status_name)
            db.update_ticket(key, {"jiraStatus": status_name})
            return {"ok": True, "jiraStatus": status_name}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if not jira_sync.configured():
        return {"ok": False, "error": "not configured — copy .env.example to .env and fill it in"}
    try:
        jira_sync.transition_issue(key, transition_id)
        db.update_ticket(key, {"jiraStatus": status_name})
        return {"ok": True, "jiraStatus": status_name}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- Terminal: real PTY running `claude`, bridged over a WebSocket ----------
#
# Spawning itself has two paths: local (pty.openpty()+Popen, right here in this
# process — always available, what a native/non-Docker install always uses) and
# bridged (server/host_bridge.py, running on the real host, handing back a real
# host PTY's fd over a Unix socket via server/host_bridge_client.py — opt-in via
# WMP_HOST_BRIDGE_SOCKET, for a Dockerized server that still wants claude/codex to
# run as genuine host processes). _resolve_agent/_spawn_agent below are the only
# two places that branch between them; everything downstream (running_processes,
# the read/write/resize loop, reconnect, cost ledger) treats the result the same
# either way, since host_bridge_client.HostProcessHandle implements the same
# four methods (.poll/.terminate/.kill/.wait) actually used anywhere on `proc`.


def _resolve_agent(provider: str):
    """(path, bridged) — bridged is True when WMP_HOST_BRIDGE_SOCKET is configured
    and reachable, in which case `path` is the HOST's own resolved binary, not
    anything in this container's filesystem."""
    if host_bridge_client.available():
        return host_bridge_client.resolve(provider), True
    return agent_launch.agent_executable(provider), False


@functools.lru_cache(maxsize=None)
def _codex_supports_no_daemon(executable: str) -> bool:
    """Whether this resolved codex binary's own --help still lists --no-daemon.

    Older codex releases need the flag (their app-server daemon's startup
    health check shells out to `ps`, missing in plenty of minimal/container
    environments) but newer releases dropped it entirely and hard-error with
    "unexpected argument '--no-daemon' found" if it's passed regardless of
    where codex is running. Checking the actual binary — once per path, since
    a running server's resolved codex doesn't change version mid-process —
    is the only way to get this right for both an old codex baked into the
    Docker image and whatever version a native install happens to have."""
    try:
        result = subprocess.run([executable, "--help"], capture_output=True, text=True, timeout=5)
        return "--no-daemon" in result.stdout
    except Exception:
        return False


def _spawn_agent(cmd: list[str], cwd: str, bridged: bool):
    """(master_fd, proc) for a freshly started agent CLI — bridged spawns it on
    the host via host_bridge_client, local opens a PTY right here.

    No silent fallback when bridged: `cmd[0]` is already the HOST's resolved
    path (from _resolve_agent) by the time this is called, which generally
    doesn't exist inside this container's own filesystem — spawning it locally
    would either fail confusingly or (worse) silently run a same-named but
    different local binary. If the bridge drops out between resolve and spawn,
    that's a real, reportable failure, not something to paper over."""
    if bridged:
        master_fd, proc = host_bridge_client.spawn(cmd, cwd)
        if master_fd is None:
            raise RuntimeError("the host bridge (WMP_HOST_BRIDGE_SOCKET) stopped responding between resolving and starting " + cmd[0])
        return master_fd, proc
    master_fd, slave_fd = pty.openpty()
    agent_launch.set_winsize(master_fd, 30, 100)
    try:
        proc = subprocess.Popen(
            cmd, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            cwd=cwd, preexec_fn=agent_launch.pty_child_preexec, env=agent_launch.build_child_env(),
        )
    except Exception:
        os.close(master_fd)
        raise
    finally:
        os.close(slave_fd)
    return master_fd, proc


def _claude_session_exists(cwd: str, session_id: str) -> bool:
    """Whether Claude Code actually wrote a resumable transcript for this
    session id. A stored claudeSessionId can point to nothing real — e.g. the
    env-var bug (fixed 2026-09-06) that silently disabled transcript
    persistence for a while — so this is checked before ever trying --resume,
    rather than letting `claude` fail with "No conversation found" and
    leaving the ticket permanently stuck on a dead id."""
    project_dir = memory_analysis.claude_project_dir(cwd)
    return (project_dir / f"{session_id}.jsonl").exists()


@app.get("/api/terminal-providers")
def get_terminal_providers():
    return {"providers": [p for p in ("claude", "codex") if _resolve_agent(p)[0]]}


def _wire_process_key(process_key: str) -> str:
    """The browser never sees a slug in a process key — its request is already
    scoped to one workspace (`?w=`), so it keeps talking the workspace-relative
    "<key>" / "codex:<key>" shape it always has."""
    _, provider, key = process_key.split("|", 2)
    return key if provider == "claude" else provider + ":" + key


def _process_key_from_wire(wire_key: str) -> str | None:
    """Decode the browser's `TICKET` / `codex:TICKET` form into a registry key
    scoped to THIS request's workspace.

    The workspace is always taken from `?w=`, never from the key. An earlier
    version passed a key already containing "|" straight through as "already
    fully qualified", which let a request scoped to one workspace name — and
    so kill — a process belonging to another. No ticket key contains "|", so
    one that does is not a key this endpoint should act on."""
    if "|" in wire_key:
        return None
    provider, _, key = wire_key.partition(":")
    if not key:
        provider, key = "claude", wire_key
    if provider not in ("claude", "codex") or not key:
        return None
    return process_key_for(key, provider)


@app.get("/api/running-processes")
def get_running_processes():
    """Ticket keys with background processes running IN THIS WORKSPACE. A
    session in another workspace stays alive but is deliberately invisible
    here — workspaces are never merged into one view. ``working`` is narrower:
    it contains only sessions whose PTY has produced output very recently, so
    an agent sitting idle at its prompt does not look busy."""
    prefix = workspaces.current() + "|"
    now = time.monotonic()
    with processes_lock:
        keys = [k for k in running_processes if k.startswith(prefix)]
        working = [
            k for k in keys
            if now - running_processes[k].get("last_output_at", float("-inf"))
            <= AGENT_ACTIVITY_WINDOW_SECONDS
        ]
        activity = {_wire_process_key(k): running_processes[k].get("activity_revision", 0) for k in keys}
    return {
        "ok": True,
        "running": [_wire_process_key(k) for k in keys],
        "working": [_wire_process_key(k) for k in working],
        "activity": activity,
    }


def _live_spend_entries() -> list[dict]:
    """Same shape as a spend-ledger entry, for every ticket with a background process
    currently running in this workspace. The ledger only gets an entry once a session
    actually closes (see _terminate_process and terminal_ws's exit branch below) — nothing
    prompts anyone to click Stop, so most real work sits in still-open sessions the ledger
    has never seen. Best-effort: skips a process if codeburn has no row for its session yet
    (very first few seconds of a brand-new session) rather than raising."""
    prefix = workspaces.current() + "|"
    with processes_lock:
        keys = [k for k in running_processes if k.startswith(prefix)]
    if not keys:
        return []
    # Fresh activity snapshots are materialized by /api/ticket-costs?refresh=true.
    # Reading Insights must not launch a full codeburn scan of the workstation.
    costs = {str(row.get("sessionId")): row for row in spend_ledger.read_entries()
             if row.get("sessionId")}
    tickets = db.read()["jiraTickets"]
    entries = []
    for registry_key in keys:
        _, provider, ticket_key = registry_key.split("|", 2)
        ticket = tickets.get(ticket_key)
        session_id = ticket.get(provider + "SessionId") if ticket else None
        row = costs.get(session_id) if session_id else None
        if not ticket or not row:
            continue
        entries.append({
            "ticketKey": ticket_key, "provider": provider, "sessionId": session_id,
            "models": row.get("models", []), "cost": row.get("cost", 0),
            "calls": row.get("calls", 0), "turns": row.get("turns", 0),
            "inputTokens": row.get("inputTokens", 0), "outputTokens": row.get("outputTokens", 0),
            "cacheReadTokens": row.get("cacheReadTokens", 0), "cacheWriteTokens": row.get("cacheWriteTokens", 0),
            "startedAt": row.get("startedAt"), "endedAt": row.get("endedAt"),
            "durationMs": row.get("durationMs"),
            "categories": ticket.get("categories") or [], "priority": ticket.get("jiraPriority") or "",
        })
    return entries


def _terminate_process(registry_key: str, proc_info: dict, close_reason: str) -> None:
    """Stop a tracked background process and record its final cost — shared by
    an explicit Stop click and a handoff to the real app (see handoff_session).
    `close_reason` is what distinguishes the two in the spend ledger."""
    try:
        proc_info["proc"].terminate()
        proc_info["proc"].wait(timeout=2)
    except Exception:
        try:
            proc_info["proc"].kill()
        except Exception:
            pass
    try:
        os.close(proc_info["master_fd"])
    except OSError:
        pass
    # Only a bridged HostProcessHandle has this — releases its control
    # connection (and the bridge's thread serving it) now that the session is
    # actually over, rather than leaving it open forever.
    close = getattr(proc_info["proc"], "close", None)
    if close:
        close()
    # This is a genuine, explicit "this session is over" moment (unlike a websocket
    # disconnect, which can just be a collapsed tab reconnecting later) — record its final
    # cost now, before the session id might get rotated out from under this ticket later.
    _, provider, ticket_key = registry_key.split("|", 2)
    ticket = db.read()["jiraTickets"].get(ticket_key)
    if ticket:
        spend_ledger.append_entry(ticket_key, provider, ticket.get(provider + "SessionId"), ticket, close_reason)


@app.post("/api/running-processes/{key}/kill")
def kill_background_process(key: str):
    """Terminate a background process for a ticket."""
    with processes_lock:
        registry_key = _process_key_from_wire(key)
        proc_info = running_processes.pop(registry_key, None) if registry_key else None
    if not proc_info:
        return {"ok": False, "error": "no process running for this ticket"}
    _terminate_process(registry_key, proc_info, "stopped")
    return {"ok": True}


@app.post("/api/workspace-agent/sessions/{key}/recover")
async def recover_workspace_agent_session(key: str, provider: str):
    """Release a stuck terminal only when its conversation can be resumed."""
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "Unknown provider."}
    record = await asyncio.to_thread(_resolve_workspace_session, provider, key)
    transcript = _workspace_agent_log(provider, record) if record is not None else None
    if not transcript or not transcript.is_file():
        return {"ok": False, "error": "This session has no saved conversation to recover."}

    registry_key = process_key_for(key, provider)
    with processes_lock:
        process = running_processes.pop(registry_key, None)
    await _release_workspace_terminal(registry_key, process, "recovered")
    return {"ok": True}


def _remove_workspace_session(key, provider, registry_key):
    with _workspace_promotion_lock, processes_lock:
        if not _workspace_session_available(key, provider):
            return False, None
        field = workspace_agent.session_field(key, provider, "deletedAt")
        workspace_agent.update({field: datetime.datetime.now(datetime.timezone.utc).isoformat()}, key, provider)
        return True, running_processes.pop(registry_key, None)


@app.delete("/api/workspace-agent/sessions/{key}")
async def delete_workspace_agent_session(key: str, provider: str):
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "Unknown provider."}
    registry_key = process_key_for(key, provider)
    removed, process = await asyncio.to_thread(_remove_workspace_session, key, provider, registry_key)
    if not removed:
        return {"ok": False, "error": "Workspace session is no longer available."}
    await _release_workspace_terminal(registry_key, process, "deleted")
    return {"ok": True}


async def _release_workspace_terminal(registry_key, process, reason):
    if process:
        reader = process.get("reader_task")
        if reader:
            reader.cancel()
        try:
            await asyncio.to_thread(_terminate_process, registry_key, process, reason)
        finally:
            socket = process.get("ws")
            if socket:
                try:
                    await socket.close()
                except (RuntimeError, OSError):
                    pass


@app.post("/api/tickets/{key}/handoff")
async def handoff_session(key: str, provider: str = "claude"):
    """Hand a ticket's session off to the real Claude/Codex app for deep work
    at full fidelity (images, diffs, everything the embedded plain-text
    terminal can't do) — Ticket Terminal reimplements none of that, it just
    releases its own hold and gets the user there. Never raises: worst case
    is nothing to hand off.

    The two providers are NOT symmetric here, verified live (2026-09-18):
    - codex's `app` command opens the real ChatGPT desktop app, which shares
      the same on-disk/daemon session store the CLI uses (`codex agents`
      calls it "the shared local app-server daemon") — safe to come back
      from, hence the codexHandedOffAt note in terminal_ws for the one real
      gap (no scriptable way to release it first).
    - claude has no such shared store for its desktop app: `claude://resume`
      FORKS a one-time copy into the app's own storage under a `local_<id>`
      name that isn't a valid `--resume` id (confirmed: the CLI rejects it
      outright, "not a UUID and does not match any session title"). So this
      is one-way by construction — the original session is simply never
      touched, which is why there's nothing to track or release on return.
    """
    try:
        if provider not in ("claude", "codex"):
            return {"ok": False, "error": "unknown provider"}
        jira_tickets = db.read()["jiraTickets"]
        if key not in jira_tickets:
            return {"ok": False, "error": "no such ticket"}
        ticket = jira_tickets[key]
        cwd = ticket.get("workDir") or DEFAULT_WORKDIR
        if not os.path.isdir(cwd):
            cwd = DEFAULT_WORKDIR
        executable, bridged = _resolve_agent(provider)
        if not executable:
            return {"ok": False, "error": provider + " is not installed or is not on the server PATH."}

        registry_key = process_key_for(key, provider)
        with processes_lock:
            proc_info = running_processes.pop(registry_key, None)
        if proc_info:
            _terminate_process(registry_key, proc_info, "handed-off")

        if provider == "claude":
            session_id = ticket.get("claudeSessionId")
            if not session_id:
                return {"ok": False, "error": "no Claude session on this ticket yet — open it here first"}
            return {"ok": True, "url": "claude://resume?session=" + session_id}

        # codex: open the real Desktop app and let its own (cwd-scoped) resume
        # picker find the session. Fire-and-forget: it's a GUI launch, nothing
        # to await. Bridged: the desktop app only makes sense opened on the real
        # host, never inside this container, so this one always goes through the
        # bridge when it's configured — no local fallback.
        if bridged:
            ok, error = host_bridge_client.launch([executable, "app", cwd], cwd)
            if not ok:
                return {"ok": False, "error": error}
        else:
            subprocess.Popen([executable, "app", cwd], cwd=cwd)
        db.update_ticket(key, {"codexHandedOffAt": datetime.datetime.now(datetime.timezone.utc).isoformat()})
        return {"ok": True, "opened": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _load_transcript(key: str) -> bytes:
    """Load the entire session transcript for a ticket, or empty bytes if none exists."""
    log_path = sessions_dir() / f"{key}.log"
    if log_path.exists():
        return log_path.read_bytes()
    return b""


def _save_transcript(key: str, raw: bytes) -> tuple[str, bool]:
    """Append this session's raw output to one running log per ticket (not a new
    file per open — real conversational memory now lives in Claude's own resumable
    session; this is just a raw byte trail for forensics). Returns (path, is_first)
    so the caller can note it in the Activity Log only the first time it's created."""
    directory = sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / f"{key}.log"
    is_first = not log_path.exists()
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "ab") as f:
        f.write(f"\n\n===== session opened {stamp} =====\n\n".encode() + raw)
    return str(log_path), is_first


def _promotion_context_text(context: dict) -> str:
    description = str(context.get("description") or "").strip()[:5000]
    return (
        "[Ticket Terminal handoff]\n"
        f"This conversation is now tracked as {context.get('key')}: {context.get('summary')}.\n"
        + (f"Ticket description:\n{description}\n" if description else "")
        + (f"Tracker: {context.get('url')}\n" if context.get("url") else "")
        + "Continue this same conversation in the context of that ticket. The user's message follows this handoff context.\n\n"
    )


async def _inject_promotion_context(master_fd: int, key: str, provider: str, context: dict):
    """Pre-fill one handoff notice without submitting or spending another agent turn."""
    try:
        await asyncio.sleep(1.5)
        os.write(master_fd, terminal_draft.draft_bytes(_promotion_context_text(context)))
    except (OSError, asyncio.CancelledError):
        # If the PTY died during the transition, put the notice back so the next real
        # reconnect can deliver it rather than silently losing the ticket identity.
        ticket = db.read()["jiraTickets"].get(key)
        if ticket:
            contexts = ticket.get("agentPromotionContexts") if isinstance(ticket.get("agentPromotionContexts"), dict) else {}
            db.update_ticket(key, {"agentPromotionContexts": {**contexts, provider: context}})


@app.websocket("/ws/terminal/{key}")
async def terminal_ws(websocket: WebSocket, key: str, provider: str = "claude"):
    await websocket.accept()

    is_workspace_agent = key == workspace_agent.KEY or key.startswith(workspace_agent.KEY + "-")
    if provider not in ("claude", "codex") or (not is_workspace_agent and key not in db.read()["jiraTickets"]):
        await websocket.close(code=1008)
        return
    executable, bridged = await asyncio.to_thread(_resolve_agent, provider)
    if not executable:
        await websocket.send_text(provider + " is not installed or is not on the server PATH. Install it and sign in, then retry.")
        await websocket.close()
        return
    process_key = process_key_for(key, provider)
    log_key = key if provider == "claude" else key + ".codex"
    ticket = (workspace_agent.read(key, provider) if is_workspace_agent else db.read()["jiraTickets"][key])
    if ticket is None:
        await websocket.close(code=1008)
        return

    def update_session(patch):
        return workspace_agent.update(patch, key, provider) if is_workspace_agent else db.update_ticket(key, patch)
    cwd = ticket.get("workDir") or DEFAULT_WORKDIR
    if not os.path.isdir(cwd):
        cwd = DEFAULT_WORKDIR

    promotion_context = None
    if not is_workspace_agent:
        contexts = ticket.get("agentPromotionContexts") if isinstance(ticket.get("agentPromotionContexts"), dict) else {}
        promotion_context = contexts.get(provider)
        if promotion_context:
            remaining = {name: value for name, value in contexts.items() if name != provider}
            db.update_ticket(key, {"agentPromotionContexts": remaining})

    session_id = ticket.get(provider + "SessionId")
    marker = ticket.get("codexSessionMarker")
    if provider == "codex" and not session_id and marker:
        session_id = await asyncio.to_thread(codex_sessions.find_session, marker, cwd)
        if session_id:
            update_session({"codexSessionId": session_id})

    # A claude /handoff never needs a check here: it forks a one-time copy
    # into the Claude app's own storage (see handoff_session's docstring) and
    # never touches this ticket's real session — reconnecting is always as
    # safe as any other reconnect. Codex is different: its /handoff opens the
    # Desktop app, which Ticket Terminal has no handle on. Can't safely
    # release it, so just say so once, as the first line the user sees here.
    if provider == "codex" and ticket.get("codexHandedOffAt"):
        await websocket.send_text("\x1b[33mNote: this may still be open in the ChatGPT app — close it there first to avoid two sessions touching the same conversation.\x1b[0m\r\n")
        db.update_ticket(key, {"codexHandedOffAt": None})

    pending_draft = None
    is_new_session = False
    is_reconnect = False
    master_fd = None
    proc = None
    # A bridged session's real PTY device only exists on the host, so resizing
    # it is a request (HostProcessHandle.resize), not a local ioctl — this is
    # set alongside proc/master_fd in both the reconnect and new-process
    # branches below, to whichever of the two applies.
    resize = None

    stale_ws = None
    stale_reader_task = None

    transcript = bytearray()
    use_no_daemon = False
    if provider == "codex" and not bridged:
        with processes_lock:
            existing = running_processes.get(process_key)
            needs_launch = not existing or existing["proc"].poll() is not None
        if needs_launch:
            use_no_daemon = await asyncio.to_thread(_codex_supports_no_daemon, executable)

    async def read_pty():
        bytes_since_yield = 0
        while True:
            try:
                data = await pty_io.read_chunk(master_fd)
            except OSError:
                break
            if not data:
                break
            transcript.extend(data)
            # PTY output after a submitted prompt is the provider-neutral signal
            # that a terminal-backed agent is doing work. Startup/resize redraws
            # do not count: both CLIs emit those merely from being opened.
            with processes_lock:
                info = running_processes.get(process_key, {})
                if info.get("activity_armed"):
                    info["last_output_at"] = time.monotonic()
                    info["activity_revision"] = info.get("activity_revision", 0) + 1
            draft_bytes = terminal_draft.draft_when_ready(info, data)
            if draft_bytes:
                try:
                    os.write(master_fd, draft_bytes)
                except OSError:
                    pass
            try:
                await websocket.send_bytes(data)
            except Exception:
                break
            bytes_since_yield += len(data)
            if bytes_since_yield >= 65536:
                # A busy PTY and a writable socket can both complete immediately.
                bytes_since_yield = 0
                await asyncio.sleep(0)

        try:
            await websocket.close()
        except Exception:
            pass

    # Everything below — deciding reconnect-vs-new, capturing whoever owned this
    # process's PTY before us, and claiming that ownership for this connection
    # (registering our own reader_task/ws) — happens in one lock acquisition
    # with no `await` inside it. That matters: two connections for the same
    # ticket can arrive almost simultaneously (e.g. a rapid double page-reload
    # sends two reconnects within milliseconds), and if "check who owned it"
    # and "claim it for myself" were two separate critical sections with any
    # async work between them, both connections could look up nobody owning it
    # yet and both start reading — exactly the split-output race this is meant
    # to prevent. One uninterrupted critical section means whichever of the two
    # runs second always sees the first's claim and evicts it correctly.
    with processes_lock:
        if is_workspace_agent and workspace_agent.read(key, provider) is None:
            raise WebSocketException(code=1008)
        proc_info = running_processes.get(process_key)
        if proc_info and proc_info["proc"].poll() is None:
            # Process still alive — reconnect to its existing PTY for live streaming.
            # Deliberately NOT replaying the historical byte transcript here: raw PTY
            # captures accumulate hundreds of KB to MB of old escape sequences/redraws,
            # and dumping that in one blob corrupts xterm.js rendering. Full
            # conversational context survives regardless, in Claude's own .jsonl file.
            is_reconnect = True
            proc = proc_info["proc"]
            master_fd = proc_info["master_fd"]
            resize = proc_info.get("resize")
            stale_ws = proc_info.get("ws")
            stale_reader_task = proc_info.get("reader_task")
        else:
            if proc_info:
                # Process info exists but process is dead — clean it up
                running_processes.pop(process_key, None)
            # New process needed
            if provider == "claude":
                if session_id is None or not _claude_session_exists(cwd, session_id):
                    is_new_session = True
                    session_id = str(uuid.uuid4())
                    update_session({"claudeSessionId": session_id})
                agent_cmd = ["claude"]
                if os.environ.get("WMP_CLAUDE_CHROME") == "1":
                    agent_cmd.append("--chrome")
                agent_cmd.extend(["--session-id" if is_new_session else "--resume", session_id])
            elif session_id:
                # --no-daemon: see _codex_supports_no_daemon's docstring. Never needed
                # when bridged (that codex runs on a real host OS with a real `ps`);
                # otherwise only added if this resolved binary still accepts it —
                # a genuine native/non-Docker install takes this same local-spawn
                # path, not just the container's own bundled codex.
                agent_cmd = ["codex", "--no-daemon", "resume", session_id] if use_no_daemon else ["codex", "resume", session_id]
            else:
                marker = marker or "[Ticket Terminal " + str(uuid.uuid4()) + "]"
                update_session({"codexSessionMarker": marker})
                prompt = (marker + " " + (ticket.get("openingPrompt") or _workspace_opening_prompt())
                          if is_workspace_agent else
                          marker + " Work on " + key + ": " + ticket.get("summary", "") + "\n" + ticket.get("url", ""))
                pending_draft = prompt
                agent_cmd = ["codex", "--no-daemon"] if use_no_daemon else ["codex"]

            agent_cmd[0] = executable
            master_fd, proc = _spawn_agent(agent_cmd, cwd, bridged)
            resize = proc.resize if bridged else (lambda rows, cols, fd=master_fd: agent_launch.set_winsize(fd, rows, cols))

            # Register this process as running in the background
            running_processes[process_key] = {
                "proc": proc, "master_fd": master_fd, "resize": resize, "draft": pending_draft,
                "started_at": time.monotonic(), "activity_revision": 0,
            }

        # Claim ownership right here, atomically with the check above.
        reader_task = asyncio.create_task(read_pty())
        running_processes[process_key]["reader_task"] = reader_task
        running_processes[process_key]["ws"] = websocket
        running_processes[process_key]["detached_at"] = None

    if stale_reader_task is not None or stale_ws is not None:
        # A previous connection for this same ticket was still holding the PTY —
        # e.g. a stale browser tab, or one that dropped without a clean close
        # (laptop sleep, wifi blip), or simply lost the race above. Two readers
        # on the same master_fd would split PTY output between them
        # nondeterministically: this is exactly the "reconnected... but no
        # further output" bug, where the new viewer's bytes silently go to the
        # old, invisible connection instead. Evict it now that this connection
        # has already secured ownership, so only one reader ever owns the fd.
        if stale_reader_task is not None:
            stale_reader_task.cancel()
        if stale_ws is not None:
            try:
                await stale_ws.close()
            except Exception:
                pass

    if promotion_context:
        asyncio.create_task(_inject_promotion_context(master_fd, key, provider, promotion_context))

    if is_reconnect:
        try:
            await websocket.send_text("[Reconnected to background session]\r\n")
        except Exception:
            pass
    redraw_on_resize = is_reconnect

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            with processes_lock:
                if running_processes.get(process_key, {}).get("ws") is not websocket:
                    break
            text = msg.get("text")
            if text is None:
                continue
            payload = json.loads(text)
            kind = payload.get("type")
            if kind == "start":
                prompt = payload.get("prompt", "")
                if is_workspace_agent and not prompt:
                    prompt = ticket.get("openingPrompt") or _workspace_opening_prompt()
                if is_new_session:
                    async def feed():
                        await asyncio.sleep(1.5)
                        try:
                            with processes_lock:
                                info = running_processes.get(process_key)
                                if info:
                                    info["activity_armed"] = True
                                    info["last_input_at"] = time.monotonic()
                            os.write(master_fd, (prompt + "\n").encode())
                        except OSError:
                            pass
                    asyncio.create_task(feed())
            elif kind == "input":
                try:
                    input_data = payload.get("data", "")
                    if "\r" in input_data or "\n" in input_data:
                        with processes_lock:
                            info = running_processes.get(process_key)
                            if info:
                                info["activity_armed"] = True
                                info["last_input_at"] = time.monotonic()
                    os.write(master_fd, input_data.encode())
                except OSError:
                    pass
            elif kind == "resize":
                if resize:
                    rows = payload.get("rows", 30)
                    cols = payload.get("cols", 100)
                    if not (type(rows) is int and type(cols) is int and 2 <= rows <= 65534 and 2 <= cols <= 65534):
                        continue
                    if redraw_on_resize or payload.get("redraw") is True:
                        # Give the CLI time to observe a changed size before restoring
                        # the real dimensions. Back-to-back SIGWINCH can be coalesced.
                        resize(rows + 1, cols)
                        await asyncio.sleep(0.05)
                        with processes_lock:
                            if running_processes.get(process_key, {}).get("ws") is not websocket:
                                break
                        redraw_on_resize = False
                    resize(rows, cols)
    except WebSocketDisconnect:
        pass
    finally:
        reader_task.cancel()
        record_final_cost = False
        with processes_lock:
            proc_info = running_processes.get(process_key)
            if proc_info and proc_info.get("reader_task") is reader_task:
                proc_info["reader_task"] = None
                proc_info["ws"] = None
                proc_info["detached_at"] = time.monotonic()
                if proc.poll() is not None:
                    running_processes.pop(process_key, None)
                    record_final_cost = bool(session_id and not is_workspace_agent)

        def persist_session():
            if transcript:
                log_path, is_first = _save_transcript(log_key, bytes(transcript))
                if is_first and not is_workspace_agent:
                    db.add_note(key, f"{provider.title()} session log: {log_path}")
            if record_final_cost:
                current_ticket = db.read()["jiraTickets"].get(key)
                if current_ticket:
                    spend_ledger.append_entry(key, provider, session_id, current_ticket, "process-exited")

        if transcript or record_final_cost:
            await asyncio.to_thread(persist_session)


# ---------- Static frontend ----------

# board.js loads as `<script type="module">`, and browsers strictly enforce MIME
# type for module scripts (unlike classic scripts). Starlette's StaticFiles defers
# to the platform's mimetypes database for Content-Type, which isn't guaranteed to
# map .js correctly on every OS/Python build a contributor might run this on.
mimetypes.add_type("text/javascript", ".js")

app.mount("/static", StaticFiles(directory=str(PUBLIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(PUBLIC_DIR / "index.html"))


@app.get("/favicon.ico")
def favicon():
    # Browsers probe this exact root-level path regardless of index.html's own
    # <link rel="icon"> tags (which point at /static/assets/ for everything else).
    return FileResponse(str(PUBLIC_DIR / "favicon.ico"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("WMP_HOST", "127.0.0.1"), port=4173)
