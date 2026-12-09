from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from .policy import PolicyContext, authorize
from .store import SCHEMA_VERSION, Store, utc_now


def message_trace(store: Store, context: PolicyContext, message_id: str) -> dict:
    if not store.db_path.is_file():
        raise ValueError("No runtime database to trace")
    try:
        with closing(sqlite3.connect(store.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")  # One snapshot even if delivery finishes during the read.
            return read_trace(conn, store, context, message_id)
    except sqlite3.Error as exc:
        raise ValueError(f"Could not read message trace: {exc}") from exc


def authorize_message_read(conn, store, context, row, version=SCHEMA_VERSION):
    own_handoff = (
        version >= 15
        and context.actor == row["sender"]
        and context.actor in store.config.roles
        and conn.execute(
            "SELECT 1 FROM wake_requests WHERE message_id=? AND delivery_actor IS NOT NULL", (row["id"],)
        ).fetchone()
    )
    if not own_handoff:
        authorize(store.config, context, "inbox.list", role=row["recipient"])


def read_trace(conn: sqlite3.Connection, store: Store, context: PolicyContext, message_id: str) -> dict:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError(f"Database schema version {version} is newer than supported {SCHEMA_VERSION}")
    row = conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown message: {message_id}")
    authorize_message_read(conn, store, context, row, version)
    keys = (
        "id",
        "sender",
        "recipient",
        "summary",
        "state",
        "related_to",
        "supersedes",
        "correlation_key",
        "result_status",
    )
    message = {key: value for key, value in dict(row).items() if key in keys}
    events = [
        {
            "at": event["created_at"],
            "type": event["type"],
            "actor": event["actor"],
            "details": json.loads(event["payload_json"]),
        }
        for event in conn.execute(
            """SELECT * FROM events WHERE ref_id=? AND
               (type LIKE 'message.%' OR type LIKE 'review.%' OR type IN ('delivery.feedback_queued','delivery.pickup_reconciled')) ORDER BY id""",
            (message_id,),
        )
    ]
    wake = receipt = None
    if version >= 11:
        wake = conn.execute("SELECT * FROM wake_requests WHERE message_id=?", (message_id,)).fetchone()
        receipt = conn.execute(
            "SELECT reply_id, skipped FROM completion_receipts WHERE task_id=?", (message_id,)
        ).fetchone()

    attempts = []
    now = utc_now()
    recorded = 0
    for item in conn.execute("SELECT * FROM notifications WHERE message_id=? ORDER BY id", (message_id,)):
        number = item["attempt"] if version >= 12 else None
        outcome = item["state"]
        finished = item["created_at"]
        if number is not None:
            recorded += 1
        if outcome == "attempting":
            leased = wake and wake["attempts"] == number and wake["lease"] and wake["due"] > now
            outcome = "in_progress" if leased else "outcome_unknown"
            finished = None
        attempts.append(
            {
                "attempt": number,
                "role": item["role"],
                "method": item["method"],
                "started_at": item["started_at"] if version >= 12 else None,
                "finished_at": finished,
                "outcome": outcome,
                "failure_code": item["failure_code"] if version >= 12 else None,
                "details": item["details"],
            }
        )
    return {
        "message": message,
        "events": events,
        "wake_attempts": attempts,
        "wake_request": {key: wake[key] for key in ("attempts", "due", "last_error")} if wake else None,
        "untraced_attempts": wake["attempts"] - recorded if wake else 0,
        "completion": dict(receipt) if receipt else None,
    }


def format_message_trace(trace: dict) -> str:
    msg = trace["message"]
    lines = [f"{msg['id']}  {msg['sender']} -> {msg['recipient']}  {msg['state']}  {msg['summary']}"]
    for field in ("related_to", "supersedes", "correlation_key", "result_status"):
        if msg.get(field):
            lines.append(f"  {field}={msg[field]}")
    if trace["completion"]:
        for key, value in trace["completion"].items():
            if value:
                lines.append(f"  {key}={value}")
    lines.append("Task events")
    for event in trace["events"]:
        details = json.dumps(event["details"], ensure_ascii=False, sort_keys=True) if event["details"] else ""
        lines.append(f"  {event['at']}  {event['type']}  {event['actor'] or '-'}  {details}".rstrip())
    lines.append("Wake attempts")
    for attempt in trace["wake_attempts"]:
        number = f"#{attempt['attempt']}" if attempt["attempt"] is not None else "notification"
        lines.append(
            f"  {number}  {attempt['role']}  {attempt['method']}  {attempt['outcome']}  "
            f"started={attempt['started_at'] or '-'}  finished={attempt['finished_at'] or '-'}"
        )
        if attempt["failure_code"] or attempt["details"]:
            lines.append(f"    {attempt['failure_code'] or ''} {attempt['details'] or ''}".rstrip())
    if trace["untraced_attempts"]:
        lines.append(f"  {trace['untraced_attempts']} earlier attempt(s) have no per-message detail")
    elif not trace["wake_attempts"]:
        lines.append("  No recorded attempts")
    wake = trace["wake_request"]
    if wake:
        if wake["last_error"] and (
            not trace["wake_attempts"] or wake["last_error"] != trace["wake_attempts"][-1]["details"]
        ):
            lines.append(f"  Last wake error: {wake['last_error']}")
        if wake["due"]:
            lines.append(f"  wake eligible at or after {wake['due']} while the task is pending")
    return "\n".join(lines)
