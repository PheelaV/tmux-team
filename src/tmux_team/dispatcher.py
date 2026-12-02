"""Return team handoffs to the Codex conversation which requested the work."""

from __future__ import annotations

import os
import shlex
import sqlite3
from pathlib import Path
from uuid import UUID, uuid4

from .app_server import AppServerClient, AppServerError, AppServerInvalidRequest


def dispatcher_target(thread: str, endpoint: str | None = None) -> tuple[str, str]:
    thread = str(UUID(thread))
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    return thread, endpoint or f"unix://{home / 'app-server-control' / 'app-server-control.sock'}"


def bind_dispatcher(conn, target, *, replace=False):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT thread, endpoint FROM dispatcher").fetchone()
        if old and tuple(old) != target:
            if not replace:
                raise ValueError("runtime already has a different dispatcher; use operator bind-dispatcher to rebind")
            # An explicit rebind changes future routing. Never replay old decisions
            # to a different conversation or silently discard an ambiguous receipt.
            conn.execute(
                "UPDATE dispatch_notices SET state='superseded' WHERE state IN ('pending','relay_pending','relay_received')"
            )
        conn.execute("INSERT OR REPLACE INTO dispatcher VALUES (1, ?, ?)", target)


def record_dispatch_notice(conn, config, milestone) -> str | None:
    kind = milestone["kind"]
    if milestone["actor"] not in ("operator", "orchestrator"):
        return None
    if kind not in ("blocker", "decision", "improvement") and not (
        kind in ("complete", "completion") and milestone["scope"] == "team"
    ):
        return None
    target = conn.execute("SELECT thread, endpoint FROM dispatcher").fetchone()
    notice_id = str(uuid4())
    text = f"tmux-team {kind} [{notice_id}] from {config.project_root or config.name}\n{milestone['summary'][:1000]}\n"
    if milestone["body"]:
        text += milestone["body"][:1200] + "\n"
    if milestone["ref_id"]:
        text += f"Reference: {milestone['ref_id'][:400]}\n"
    text += "Surface this handoff to the operator. Decisions and approvals remain with their named owners."
    via_relay = target and target["endpoint"] == "relay"
    if not via_relay and kind in ("blocker", "decision") and config.config_path and "orchestrator" in config.roles:
        reply = shlex.join(
            [
                "tmux-team",
                "--config",
                str(config.config_path),
                "--actor",
                "operator",
                "send",
                "--from",
                "operator",
                "--to",
                "orchestrator",
                "--correlation-key",
                notice_id,
            ]
        )
        text += f" After the operator answers, relay their decision using {reply} with --summary and --body."
    conn.execute(
        """INSERT INTO dispatch_notices(id, created_at, thread, endpoint, text, kind, state)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            notice_id,
            milestone["created_at"],
            *(target or (None, None)),
            text,
            kind,
            "relay_pending" if via_relay else "pending" if target else "unbound",
        ),
    )
    return notice_id


def dispatch_status(conn, notice_id):
    row = conn.execute("SELECT * FROM dispatch_notices WHERE id=?", (notice_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown dispatcher notice {notice_id}")
    detail = row["receipt"] or row["error"] or ""
    return f"dispatcher: {row['state']} notice={notice_id} {detail}".rstrip()


def dispatch_problems(conn):
    return [
        f"Dispatcher handoffs: {row['count']} {row['state']} (see operator show)"
        for row in conn.execute(
            """SELECT state, COUNT(*) AS count FROM dispatch_notices
               WHERE state IN ('pending','uncertain','unbound','relay_pending','relay_received') GROUP BY state"""
        )
    ]


def deliver_notice(conn: sqlite3.Connection, notice_id: str) -> str:
    row = conn.execute("SELECT * FROM dispatch_notices WHERE id=?", (notice_id,)).fetchone()
    if row is None or row["state"] not in ("pending", "uncertain"):
        return dispatch_status(conn, notice_id)
    state = row["state"]
    try:
        with AppServerClient(row["endpoint"], timeout=3) as client:
            client.initialize()
            client.read_thread(row["thread"])
            if state == "uncertain":
                # The previous process may have lost the receipt after submitting.
                # Reconcile positive evidence only. A missing item could already
                # have moved out of the recent history window.
                receipt = client.find_queued_submission(row["thread"], notice_id)
                if not receipt:
                    page = client.request("thread/turns/list", {"threadId": row["thread"], "limit": 5})
                    receipt = next(
                        (
                            t["id"]
                            for t in page["data"]
                            for item in t["items"]
                            if item.get("type") == "userMessage" and item.get("clientId") == notice_id
                        ),
                        None,
                    )
                if not receipt:
                    return dispatch_status(conn, notice_id)
            else:
                with conn:
                    claimed = conn.execute(
                        "UPDATE dispatch_notices SET state='uncertain', error=NULL WHERE id=? AND state='pending'",
                        (notice_id,),
                    ).rowcount
                if not claimed:
                    return dispatch_status(conn, notice_id)
                state = "uncertain"
                try:
                    receipt = client.queue_message(row["thread"], row["text"], notice_id).submission_id
                except AppServerInvalidRequest as exc:
                    with conn:
                        conn.execute(
                            """UPDATE dispatch_notices SET state=CASE WHEN EXISTS (
                                  SELECT 1 FROM dispatcher d WHERE d.thread=dispatch_notices.thread
                                  AND d.endpoint=dispatch_notices.endpoint) THEN 'pending' ELSE 'superseded' END,
                                  error=?, retry_at=NULL WHERE id=? AND state='uncertain'""",
                            (str(exc)[:500], notice_id),
                        )
                    return dispatch_status(conn, notice_id)
            with conn:
                conn.execute(
                    "UPDATE dispatch_notices SET state='queued', receipt=?, error=NULL WHERE id=? AND state='uncertain'",
                    (receipt, notice_id),
                )
    except (OSError, AppServerError, ValueError, KeyError) as exc:
        with conn:
            conn.execute(
                """UPDATE dispatch_notices SET error=?, retry_at=CASE WHEN ? THEN
                   unixepoch() + CASE WHEN retry_at IS NULL THEN 5 ELSE 60 END END WHERE id=? AND state=?""",
                (str(exc)[:500], isinstance(exc, PermissionError) and state == "pending", notice_id, state),
            )
    return dispatch_status(conn, notice_id)


def retry_dispatches(conn, *, between_ticks=False):
    rows = conn.execute(
        """SELECT id FROM dispatch_notices JOIN dispatcher USING(thread, endpoint)
           WHERE state IN ('pending','uncertain') AND (NOT ? OR (state='pending' AND retry_at<=unixepoch()))
           ORDER BY created_at, dispatch_notices.rowid""",
        (between_ticks,),
    ).fetchall()
    return [deliver_notice(conn, row["id"]) for row in rows]
