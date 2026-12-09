"""Deliver native role-to-role handoffs from the team control plane."""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

from .service import TeamService
from .store import Store, message_transaction, role_notify_method, utc_now

PICKUP_SECONDS = 300
POLL_SECONDS = 2


def heartbeat(conn):
    cutoff = (datetime.now(UTC) - timedelta(seconds=10)).isoformat(timespec="seconds")
    if not conn.execute("SELECT 1 FROM native_delivery WHERE heartbeat>=?", (cutoff,)).fetchone():
        with conn:
            conn.execute("INSERT OR REPLACE INTO native_delivery VALUES(1,?)", (utc_now(),))


def report_unpicked(store, conn):
    """Commit one return message and its wake together, rechecking pickup under the write lock."""
    cutoff = (datetime.now(UTC) - timedelta(seconds=PICKUP_SECONDS)).isoformat(timespec="seconds")
    query = """SELECT m.*, w.last_error, r.state AS role_state FROM messages m
        JOIN wake_requests w ON w.message_id=m.id JOIN roles r ON r.name=m.recipient
        WHERE w.delivery_actor IS NOT NULL AND w.feedback_id IS NULL AND m.message_kind!='delivery_notice'
        AND m.state IN ('queued','notified','retrying')
        AND (r.state!='active' OR (w.lease IS NULL AND w.last_error IS NOT NULL AND (w.attempts>=2 OR w.due IS NULL))
             OR (w.last_error IS NULL AND w.due IS NULL AND w.last_attempt<=?))
        ORDER BY m.created_at LIMIT 32"""
    if not conn.execute(query, (cutoff,)).fetchone():
        return
    with message_transaction(conn) as exports:
        for row in conn.execute(query, (cutoff,)).fetchall():
            reason = row["last_error"] or f"No pickup within {PICKUP_SECONDS // 60} minutes of the wake."
            if row["role_state"] != "active":
                reason = f"The recipient is {row['role_state']}."
            notice = store.create_message(
                conn,
                sender="tmux-team:delivery",
                recipient=row["sender"],
                priority="high",
                summary=f"Check handoff to {row['recipient']}: {row['summary']}",
                body=f"{reason}\nTrace the original assignment with tmux-team trace {row['id']}. "
                "Check its current state before retrying, reassigning or escalating. "
                "If a result or accepted handoff resolves the pickup, complete this notice with "
                "--resolved-by MESSAGE to record the evidence.",
                related_to=row["id"],
                message_kind="delivery_notice",
                wake_method="app-server-turn",
                after_commit=exports,
            )
            conn.execute("UPDATE wake_requests SET feedback_id=? WHERE message_id=?", (notice.id, row["id"]))
            conn.execute("UPDATE wake_requests SET delivery_actor=? WHERE message_id=?", (notice.sender, notice.id))
            store.record_event(
                conn,
                "delivery.feedback_queued",
                notice.sender,
                row["id"],
                {"notice": notice.id, "reason": reason},
                after_commit=exports,
            )


def delivery_tick(service, conn):
    heartbeat(conn)
    report_unpicked(service.store, conn)
    next_wake = conn.execute(
        """SELECT w.message_id FROM wake_requests w JOIN messages m ON m.id=w.message_id
           JOIN roles r ON r.name=m.recipient WHERE w.delivery_actor IS NOT NULL AND w.due<=?
           AND m.state IN ('queued','notified','retrying') AND r.state='active'
           ORDER BY w.due,w.message_id LIMIT 1""",
        (utc_now(),),
    ).fetchone()
    if next_wake:
        service.deliver_wake(conn, next_wake["message_id"])
    return next_wake is not None


def run_delivery(store: Store):
    service = TeamService(store)
    with closing(store.connect(initialize_roles=False)) as conn:
        # Adopt outstanding native handoffs on the first start after an upgrade.
        # Keep the existing retry time, lease, and evidence of successful submission.
        native_roles = {row["name"] for row in store.list_roles(conn) if role_notify_method(row) == "app-server-turn"}
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("""SELECT m.id,m.sender,m.recipient FROM messages m
                    JOIN wake_requests w ON w.message_id=m.id WHERE w.delivery_actor IS NULL
                    AND w.method IN ('auto','app-server-turn') AND m.state IN ('queued','notified','retrying')""").fetchall():
                if row["sender"] in native_roles and row["recipient"] in native_roles:
                    conn.execute(
                        "UPDATE wake_requests SET delivery_actor=? WHERE message_id=?", (row["sender"], row["id"])
                    )
        while True:
            try:
                if delivery_tick(service, conn):
                    continue
            except (OSError, sqlite3.OperationalError) as exc:
                conn.rollback()
                logging.getLogger(__name__).warning("Native delivery retrying: %s", exc)
            time.sleep(POLL_SECONDS)
