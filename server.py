"""Gmail MCP server.

A local MCP server that exposes Gmail send/reply/attachments/scheduled-send
tools, authenticated via OAuth. Tokens are persisted to ~/.gmail-mcp/.

Run with:  python server.py
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from mcp.server.fastmcp import FastMCP


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",  # needed to read threads for reply
]

SCRIPT_DIR = Path(__file__).resolve().parent
LEGACY_DIR = Path.home() / ".gmail-mcp"
# Default storage is the script's own folder so the whole project is portable.
# GMAIL_MCP_DIR overrides this if you want tokens elsewhere (e.g. multiple accounts).
CONFIG_DIR = Path(os.environ.get("GMAIL_MCP_DIR", str(SCRIPT_DIR)))
CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def _resolve_path(filename: str) -> Path:
    """Look in CONFIG_DIR first, then fall back to ~/.gmail-mcp for old setups."""
    primary = CONFIG_DIR / filename
    if primary.exists():
        return primary
    legacy = LEGACY_DIR / filename
    if legacy.exists():
        return legacy
    return primary  # return the primary path even if missing, for write-side use


CREDENTIALS_PATH = _resolve_path("credentials.json")
TOKEN_PATH = _resolve_path("token.json")
DB_PATH = CONFIG_DIR / "schedule.db"


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_creds_lock = threading.Lock()
_cached_creds: Credentials | None = None


def _load_credentials() -> Credentials:
    """Return valid Google credentials, running the OAuth flow if needed."""
    global _cached_creds
    with _creds_lock:
        creds = _cached_creds
        if creds is None and TOKEN_PATH.exists():
            creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)

        if creds and creds.valid:
            _cached_creds = creds
            return creds

        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_PATH.exists():
                raise RuntimeError(
                    f"OAuth client file not found at {CREDENTIALS_PATH}. "
                    "Download it from Google Cloud Console (OAuth client of type "
                    "'Desktop app') and save it there."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_PATH), SCOPES
            )
            creds = flow.run_local_server(port=0)

        TOKEN_PATH.write_text(creds.to_json())
        _cached_creds = creds
        return creds


def _service():
    return build("gmail", "v1", credentials=_load_credentials(), cache_discovery=False)


# ---------------------------------------------------------------------------
# Email building / sending
# ---------------------------------------------------------------------------

def _build_message(
    *,
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    html: bool = False,
    attachments: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> dict:
    msg = EmailMessage()
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references

    if html:
        msg.set_content("This message requires an HTML-capable mail client.")
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)

    for path_str in attachments or []:
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Attachment not found: {path}")
        ctype, encoding = mimetypes.guess_type(str(path))
        if ctype is None or encoding is not None:
            ctype = "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        with path.open("rb") as fh:
            data = fh.read()
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)

    raw = base64.urlsafe_b64encode(bytes(msg)).decode()
    return {"raw": raw}


def _gmail_send(message: dict, thread_id: str | None = None) -> dict:
    if thread_id:
        message = {**message, "threadId": thread_id}
    return (
        _service()
        .users()
        .messages()
        .send(userId="me", body=message)
        .execute()
    )


# ---------------------------------------------------------------------------
# Schedule storage (SQLite)
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled (
            id TEXT PRIMARY KEY,
            send_at_epoch INTEGER NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            sent_message_id TEXT,
            created_at INTEGER NOT NULL
        )
        """
    )
    return conn


def _enqueue_scheduled(send_at_epoch: int, payload: dict) -> str:
    sid = uuid.uuid4().hex[:12]
    now = int(time.time())
    with _db_lock, _db() as conn:
        conn.execute(
            "INSERT INTO scheduled (id, send_at_epoch, payload, created_at) VALUES (?, ?, ?, ?)",
            (sid, send_at_epoch, json.dumps(payload), now),
        )
    return sid


def _list_scheduled(include_done: bool = False) -> list[dict]:
    with _db_lock, _db() as conn:
        if include_done:
            rows = conn.execute("SELECT * FROM scheduled ORDER BY send_at_epoch").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM scheduled WHERE status = 'pending' ORDER BY send_at_epoch"
            ).fetchall()
    out = []
    for r in rows:
        payload = json.loads(r["payload"])
        out.append(
            {
                "id": r["id"],
                "send_at": datetime.fromtimestamp(r["send_at_epoch"], tz=timezone.utc).isoformat(),
                "status": r["status"],
                "to": payload.get("to"),
                "subject": payload.get("subject"),
                "error": r["error"],
                "sent_message_id": r["sent_message_id"],
            }
        )
    return out


def _cancel_scheduled(sid: str) -> bool:
    with _db_lock, _db() as conn:
        cur = conn.execute(
            "UPDATE scheduled SET status='cancelled' WHERE id=? AND status='pending'",
            (sid,),
        )
        return cur.rowcount > 0


def _scheduler_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            now = int(time.time())
            with _db_lock, _db() as conn:
                due = conn.execute(
                    "SELECT id, payload FROM scheduled WHERE status='pending' AND send_at_epoch <= ?",
                    (now,),
                ).fetchall()
            for row in due:
                sid = row["id"]
                payload = json.loads(row["payload"])
                try:
                    msg = _build_message(**payload)
                    result = _gmail_send(msg)
                    with _db_lock, _db() as conn:
                        conn.execute(
                            "UPDATE scheduled SET status='sent', sent_message_id=? WHERE id=?",
                            (result.get("id"), sid),
                        )
                except Exception as e:  # noqa: BLE001
                    with _db_lock, _db() as conn:
                        conn.execute(
                            "UPDATE scheduled SET status='failed', error=? WHERE id=?",
                            (str(e), sid),
                        )
        except Exception:
            # Don't let a transient failure kill the scheduler thread.
            pass
        stop_event.wait(20)


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("gmail-send")


@mcp.tool()
def send_email(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    html: bool = False,
) -> dict:
    """Send an email immediately from the authenticated Gmail account.

    `body` is treated as plain text unless `html=true`.
    """
    message = _build_message(
        to=to, subject=subject, body=body, cc=cc, bcc=bcc, html=html
    )
    result = _gmail_send(message)
    return {"id": result.get("id"), "threadId": result.get("threadId")}


@mcp.tool()
def send_with_attachments(
    to: str,
    subject: str,
    body: str,
    attachment_paths: list[str],
    cc: str = "",
    bcc: str = "",
    html: bool = False,
) -> dict:
    """Send an email with one or more file attachments.

    `attachment_paths` is a list of absolute paths on disk.
    """
    message = _build_message(
        to=to,
        subject=subject,
        body=body,
        cc=cc,
        bcc=bcc,
        html=html,
        attachments=attachment_paths,
    )
    result = _gmail_send(message)
    return {"id": result.get("id"), "threadId": result.get("threadId")}


@mcp.tool()
def reply_to_thread(
    thread_id: str,
    body: str,
    html: bool = False,
    attachment_paths: list[str] | None = None,
) -> dict:
    """Reply within an existing Gmail thread, preserving threading.

    Look up `thread_id` via the Gmail connector's `search_threads`/`get_thread`,
    or from a previous send result.
    """
    svc = _service()
    thread = svc.users().threads().get(userId="me", id=thread_id, format="metadata").execute()
    messages = thread.get("messages", [])
    if not messages:
        raise RuntimeError(f"Thread {thread_id} has no messages.")
    last = messages[-1]
    headers = {h["name"].lower(): h["value"] for h in last.get("payload", {}).get("headers", [])}
    to = headers.get("reply-to") or headers.get("from", "")
    subject = headers.get("subject", "")
    if subject and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    msg_id = headers.get("message-id")
    references = headers.get("references", "")
    new_refs = (references + " " + msg_id).strip() if msg_id else references

    message = _build_message(
        to=to,
        subject=subject,
        body=body,
        html=html,
        attachments=attachment_paths,
        in_reply_to=msg_id,
        references=new_refs or None,
    )
    result = _gmail_send(message, thread_id=thread_id)
    return {"id": result.get("id"), "threadId": result.get("threadId")}


@mcp.tool()
def schedule_send(
    to: str,
    subject: str,
    body: str,
    send_at: str,
    cc: str = "",
    bcc: str = "",
    html: bool = False,
    attachment_paths: list[str] | None = None,
) -> dict:
    """Queue an email to send at `send_at` (ISO 8601, include offset, e.g. 2026-05-08T09:00:00+07:00).

    The MCP server must be running at the scheduled time for delivery to fire.
    """
    dt = datetime.fromisoformat(send_at)
    if dt.tzinfo is None:
        raise ValueError("send_at must include a timezone offset, e.g. 2026-05-08T09:00:00+07:00")
    epoch = int(dt.timestamp())
    payload = {
        "to": to,
        "subject": subject,
        "body": body,
        "cc": cc,
        "bcc": bcc,
        "html": html,
        "attachments": attachment_paths or [],
    }
    sid = _enqueue_scheduled(epoch, payload)
    return {"id": sid, "send_at": dt.astimezone(timezone.utc).isoformat()}


@mcp.tool()
def list_scheduled(include_done: bool = False) -> list[dict]:
    """List scheduled emails. Pass include_done=true to include sent/cancelled/failed."""
    return _list_scheduled(include_done=include_done)


@mcp.tool()
def cancel_scheduled(schedule_id: str) -> dict:
    """Cancel a pending scheduled email by its id."""
    ok = _cancel_scheduled(schedule_id)
    return {"cancelled": ok}


@mcp.tool()
def whoami() -> dict:
    """Return the authenticated Gmail address (and trigger first-time OAuth)."""
    profile = _service().users().getProfile(userId="me").execute()
    return {"emailAddress": profile.get("emailAddress")}


# ---------------------------------------------------------------------------
# Labels & search
# ---------------------------------------------------------------------------

def _fetch_labels(svc) -> list[dict]:
    return svc.users().labels().list(userId="me").execute().get("labels", [])


def _resolve_label_ids(
    svc,
    label_names: list[str],
    *,
    create_missing: bool = False,
) -> list[str]:
    """Map user-friendly label names to Gmail label IDs.

    System labels (INBOX, STARRED, IMPORTANT, UNREAD, SPAM, TRASH, ...) are matched
    case-insensitively against their canonical IDs. User labels are matched on the
    `name` field. If `create_missing=True`, any user label that doesn't exist yet
    is created.
    """
    labels = _fetch_labels(svc)
    by_id_lower = {lbl["id"].lower(): lbl for lbl in labels}
    by_name = {lbl["name"]: lbl for lbl in labels}
    by_name_lower = {lbl["name"].lower(): lbl for lbl in labels}

    ids: list[str] = []
    for raw in label_names:
        name = raw.strip()
        if not name:
            continue
        # System label like "INBOX" or "starred"
        if name.lower() in by_id_lower and by_id_lower[name.lower()].get("type") == "system":
            ids.append(by_id_lower[name.lower()]["id"])
            continue
        # Exact-name match first, then case-insensitive
        match = by_name.get(name) or by_name_lower.get(name.lower())
        if match is not None:
            ids.append(match["id"])
            continue
        if not create_missing:
            raise ValueError(
                f"Label '{name}' not found. Pass create_missing=True to auto-create user labels."
            )
        created = (
            svc.users()
            .labels()
            .create(
                userId="me",
                body={
                    "name": name,
                    "labelListVisibility": "labelShow",
                    "messageListVisibility": "show",
                },
            )
            .execute()
        )
        ids.append(created["id"])
        # Refresh local maps so subsequent names in this call see the new label
        by_name[created["name"]] = created
        by_name_lower[created["name"].lower()] = created
    return ids


@mcp.tool()
def search_threads(query: str, max_results: int = 10) -> list[dict]:
    """Search Gmail threads using Gmail's search syntax.

    Examples of `query`:
      - `from:tella`
      - `from:noreply@tella.com newer_than:30d`
      - `subject:"weekly update" is:unread`

    Returns a list of `{id, snippet, subject, from, date}` for each matching thread.
    """
    svc = _service()
    resp = (
        svc.users()
        .threads()
        .list(userId="me", q=query, maxResults=max(1, min(int(max_results), 100)))
        .execute()
    )
    out: list[dict] = []
    for t in resp.get("threads", []):
        tid = t["id"]
        full = svc.users().threads().get(userId="me", id=tid, format="metadata").execute()
        msgs = full.get("messages", [])
        if not msgs:
            continue
        first = msgs[0]
        headers = {h["name"].lower(): h["value"] for h in first.get("payload", {}).get("headers", [])}
        out.append(
            {
                "id": tid,
                "snippet": full.get("snippet", "")[:200],
                "subject": headers.get("subject", ""),
                "from": headers.get("from", ""),
                "date": headers.get("date", ""),
                "messageCount": len(msgs),
                "labelIds": first.get("labelIds", []),
            }
        )
    return out


@mcp.tool()
def list_labels() -> list[dict]:
    """List all Gmail labels (system + user) with their IDs and types."""
    labels = _fetch_labels(_service())
    return [
        {"id": lbl["id"], "name": lbl["name"], "type": lbl.get("type", "user")}
        for lbl in labels
    ]


@mcp.tool()
def create_label(name: str) -> dict:
    """Create a new user label. Returns the label's id and name.

    If a label with this name already exists, returns the existing label.
    """
    svc = _service()
    for lbl in _fetch_labels(svc):
        if lbl["name"] == name:
            return {"id": lbl["id"], "name": lbl["name"], "existed": True}
    created = (
        svc.users()
        .labels()
        .create(
            userId="me",
            body={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        )
        .execute()
    )
    return {"id": created["id"], "name": created["name"], "existed": False}


@mcp.tool()
def apply_labels_to_thread(
    thread_id: str,
    label_names: list[str],
    create_missing: bool = True,
) -> dict:
    """Add one or more labels to a Gmail thread. Labels are referenced by name.

    If `create_missing=True` (default), any user label that doesn't exist yet is
    created automatically. System labels (INBOX, STARRED, UNREAD, ...) work too.
    """
    svc = _service()
    ids = _resolve_label_ids(svc, label_names, create_missing=create_missing)
    svc.users().threads().modify(
        userId="me", id=thread_id, body={"addLabelIds": ids}
    ).execute()
    return {"threadId": thread_id, "addedLabelIds": ids, "addedLabelNames": label_names}


@mcp.tool()
def remove_labels_from_thread(
    thread_id: str,
    label_names: list[str],
) -> dict:
    """Remove one or more labels from a Gmail thread (by name)."""
    svc = _service()
    ids = _resolve_label_ids(svc, label_names, create_missing=False)
    svc.users().threads().modify(
        userId="me", id=thread_id, body={"removeLabelIds": ids}
    ).execute()
    return {"threadId": thread_id, "removedLabelIds": ids, "removedLabelNames": label_names}


@mcp.tool()
def apply_labels_by_query(
    query: str,
    label_names: list[str],
    create_missing: bool = True,
    max_results: int = 50,
) -> dict:
    """Apply labels to every thread matching a Gmail search query.

    Useful for bulk tagging — e.g. `query="from:tella"`, `label_names=["sub"]` will
    tag every thread from Tella with the `sub` label, creating it if needed.
    """
    svc = _service()
    ids = _resolve_label_ids(svc, label_names, create_missing=create_missing)
    resp = (
        svc.users()
        .threads()
        .list(userId="me", q=query, maxResults=max(1, min(int(max_results), 500)))
        .execute()
    )
    threads = resp.get("threads", [])
    updated: list[str] = []
    for t in threads:
        svc.users().threads().modify(
            userId="me", id=t["id"], body={"addLabelIds": ids}
        ).execute()
        updated.append(t["id"])
    return {
        "query": query,
        "labelNames": label_names,
        "labelIds": ids,
        "threadsUpdated": len(updated),
        "threadIds": updated,
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def _log(msg: str) -> None:
    """Write a status line to stderr (stdout is reserved for the MCP protocol)."""
    print(msg, file=sys.stderr, flush=True)


def main() -> None:
    auth_only = "--auth-only" in sys.argv

    # In auth-only mode, force a fresh consent flow even if a token already
    # exists — handy when the previous token is stale (e.g. revoked client).
    if auth_only:
        for p in (CONFIG_DIR / "token.json", LEGACY_DIR / "token.json"):
            if p.exists():
                _log(f"[gmail-mcp] Removing stale token at {p}")
                try:
                    p.unlink()
                except OSError as e:  # noqa: BLE001
                    _log(f"[gmail-mcp] Could not remove {p}: {e}")

    # First-time OAuth: if there is no token yet, run the consent flow now so
    # the browser can pop up while a human is at the terminal. After this
    # completes once, every subsequent start is silent.
    needs_auth = auth_only or not TOKEN_PATH.exists()
    if needs_auth:
        _log("[gmail-mcp] Starting OAuth flow — a browser will open...")
        try:
            creds = _load_credentials()
            _log(f"[gmail-mcp] Authorized. Token saved to {CONFIG_DIR / 'token.json'}")
            try:
                profile = build(
                    "gmail", "v1", credentials=creds, cache_discovery=False
                ).users().getProfile(userId="me").execute()
                _log(f"[gmail-mcp] Signed in as {profile.get('emailAddress')}")
            except Exception:
                pass
        except Exception as e:  # noqa: BLE001
            _log(f"[gmail-mcp] OAuth failed: {e}")
            sys.exit(1)

    if auth_only:
        _log("[gmail-mcp] Auth-only run complete. Exiting.")
        return

    stop_event = threading.Event()
    t = threading.Thread(target=_scheduler_loop, args=(stop_event,), daemon=True)
    t.start()
    _log("[gmail-mcp] MCP server running on stdio. Waiting for client...")
    try:
        mcp.run()
    finally:
        stop_event.set()


if __name__ == "__main__":
    main()
