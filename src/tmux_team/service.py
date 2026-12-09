from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from .extensions.runner import HookDenied, HookError, HookRunner
from .policy import PolicyContext, authorize
from .store import (
    NATIVE_DELIVERY_STALE_SECONDS,
    AfterCommit,
    Message,
    Store,
    message_transaction,
    normalize_notify_method,
    normalize_priority,
    role_notify_method,
    utc_now,
)
from .trace import authorize_message_read


@dataclass(frozen=True)
class Outgoing:
    sender: str
    recipient: str
    priority: str
    summary: str
    body: str
    force: bool = False
    wake: bool = True
    notify_method: str = "auto"
    correlation_key: str | None = None
    related_to: str | None = None
    supersedes: str | None = None
    message_kind: str = "task"
    allow_duplicate: bool = False
    reviewer: str | None = None
    criterion: str | None = None
    review_seconds: int = 3600


@dataclass(frozen=True)
class NotificationResult:
    ok: bool
    details: str
    method: str
    failure_code: str | None = None


@dataclass(frozen=True)
class SendMessageResult:
    message: Message
    blocked: dict[str, str] | None = None
    notification: NotificationResult | None = None
    duplicates: tuple[sqlite3.Row, ...] = ()


@dataclass(frozen=True)
class CompleteMessageResult:
    message: sqlite3.Row
    reply: SendMessageResult | None = None
    reply_skipped: str | None = None


class TeamService:
    def __init__(self, store: Store, hook_runner: HookRunner | None = None, *, context: PolicyContext | None = None):
        self.store = store
        self.hook_runner = hook_runner or HookRunner(store.config)
        self.context = context or PolicyContext(mode=store.config.policy.mode)

    def prepare_message(self, conn, outgoing: Outgoing, actor: str | None, *, linked: bool = False) -> Outgoing:
        hooked = self.hook_runner.run(
            self.store, conn, "message.before_create", {"message": asdict(outgoing)}, actor=actor or outgoing.sender
        ).data["message"]
        values = {field.name: hooked.get(field.name, getattr(outgoing, field.name)) for field in fields(Outgoing)}
        for key in ("sender", "recipient", "summary", "priority"):
            values[key] = required_str(values, key)
        for key in ("correlation_key", "related_to", "supersedes"):
            values[key] = optional_str(values[key])
        values["body"] = str(values["body"] or "")
        values["priority"] = normalize_priority(values["priority"])
        values["wake"] = outgoing.wake and bool(values["wake"])
        prepared = Outgoing(**values)
        if (prepared.reviewer, prepared.criterion) != (outgoing.reviewer, outgoing.criterion):
            raise ValueError("A hook must preserve the issuer's review requirement")
        if linked:
            for key in ("sender", "recipient", "related_to", "message_kind", "correlation_key"):
                if getattr(prepared, key) != getattr(outgoing, key):
                    raise ValueError(f"A linked handoff must preserve {key}")
        else:
            authorize(
                self.store.config, self.context, "message.send", sender=prepared.sender, recipient=prepared.recipient
            )
        if prepared.reviewer is not None or prepared.criterion is not None:
            if prepared.message_kind != "task":
                raise ValueError("Only a task can require review")
            if (
                not isinstance(prepared.reviewer, str)
                or prepared.reviewer == prepared.recipient
                or prepared.reviewer not in self.store.config.roles
            ):
                raise ValueError("Choose an independent configured reviewer")
            if (
                not isinstance(prepared.criterion, str)
                or not prepared.criterion.strip()
                or not isinstance(prepared.review_seconds, int)
                or prepared.review_seconds <= 0
            ):
                raise ValueError("A reviewed task requires a criterion and positive review window")
            try:
                datetime.now(UTC) + timedelta(seconds=prepared.review_seconds)
            except OverflowError as exc:
                raise ValueError("Review window exceeds the supported timestamp range") from exc
            authorize(
                self.store.config, self.context, "message.send", sender=prepared.sender, recipient=prepared.reviewer
            )
        if self.store.get_role(conn, prepared.recipient) is None:
            raise KeyError(f"Unknown recipient role: {prepared.recipient}")
        return prepared

    def send_message(self, conn: sqlite3.Connection, *, actor: str | None = None, **values) -> SendMessageResult:
        prepared = self.prepare_message(conn, Outgoing(**values), actor)
        return self.send_prepared(conn, prepared, actor)

    def send_prepared(self, conn, prepared: Outgoing, actor: str | None) -> SendMessageResult:
        with message_transaction(conn) as exports:
            result = self.persist_message(conn, prepared, exports)
        return self.finish_send(conn, result, actor, allow_inactive=prepared.force or prepared.priority == "urgent")

    def persist_message(self, conn, prepared: Outgoing, exports: AfterCommit) -> SendMessageResult:
        sender = prepared.sender
        recipient = prepared.recipient
        priority = prepared.priority
        summary = prepared.summary
        role = self.store.get_role(conn, recipient)
        duplicates: tuple[sqlite3.Row, ...] = ()
        if not prepared.allow_duplicate:
            duplicates = tuple(
                self.store.find_duplicate_messages(
                    conn,
                    recipient=recipient,
                    summary=summary,
                    correlation_key=prepared.correlation_key,
                )
            )

        state = "queued"
        blocked = None
        if role["state"] != "active" and not prepared.force and priority != "urgent":
            state = f"blocked_by_role_{role['state']}"
            blocked = {"role": recipient, "state": role["state"]}

        message = self.store.create_message(
            conn,
            sender=sender,
            recipient=recipient,
            priority=priority,
            summary=summary,
            body=prepared.body,
            state=state,
            correlation_key=prepared.correlation_key,
            related_to=prepared.related_to,
            supersedes=prepared.supersedes,
            message_kind=prepared.message_kind,
            wake_method=prepared.notify_method if state == "queued" and prepared.wake else None,
            after_commit=exports,
        )
        if prepared.reviewer:
            conn.execute(
                "INSERT INTO review_requests VALUES(?,?,?,?)",
                (message.id, prepared.reviewer, prepared.criterion, prepared.review_seconds),
            )
        notification = None
        if (
            prepared.wake
            and prepared.sender in self.store.config.roles
            and role_notify_method(self.store.get_role(conn, prepared.sender)) == "app-server-turn"
            and role["state"] == "active"
            and (role_notify_method(role) if prepared.notify_method == "auto" else prepared.notify_method)
            == "app-server-turn"
            and (worker := conn.execute("SELECT heartbeat FROM native_delivery").fetchone())
        ):
            conn.execute(
                "UPDATE wake_requests SET delivery_actor=? WHERE message_id=?",
                (self.context.actor or prepared.sender, message.id),
            )
            cutoff = (datetime.now(UTC) - timedelta(seconds=NATIVE_DELIVERY_STALE_SECONDS)).isoformat(
                timespec="seconds"
            )
            healthy = worker["heartbeat"] >= cutoff
            details = "queued for native control-plane delivery"
            if not healthy:
                details += "; delivery process heartbeat is stale, inspect its tmux pane"
            notification = NotificationResult(healthy, details, "control-plane-queue")
        return SendMessageResult(message, blocked, notification, duplicates)

    def finish_send(
        self, conn, result: SendMessageResult, actor: str | None, *, allow_inactive: bool = False
    ) -> SendMessageResult:
        self.hook_runner.run(
            self.store,
            conn,
            "message.created",
            {
                "message": message_to_dict(result.message),
                "blocked": result.blocked,
                "duplicates": [row_to_dict(row) for row in result.duplicates],
            },
            actor=actor or result.message.sender,
        )
        if result.notification is not None:
            return result
        return replace(
            result, notification=self.deliver_wake(conn, result.message.id, actor=actor, initial=allow_inactive)
        )

    def deliver_wake(
        self, conn, message_id: str, *, actor=None, initial=False, retry=False
    ) -> NotificationResult | None:
        now = datetime.now(UTC).replace(microsecond=0)
        lease = secrets.token_hex(12)
        with conn:
            request = conn.execute(
                """UPDATE wake_requests SET attempts=attempts+1, last_attempt=?, due=?, lease=?
                   WHERE message_id=? AND due<=? AND EXISTS (
                     SELECT 1 FROM messages m JOIN roles r ON r.name=m.recipient
                     WHERE m.id=message_id AND m.state IN ('queued','notified','retrying')
                       AND (r.state='active' OR ?))
                   RETURNING method, attempts, delivery_actor""",
                (
                    now.isoformat(),
                    (now + timedelta(minutes=2)).isoformat(),
                    lease,
                    message_id,
                    now.isoformat(),
                    initial,
                ),
            ).fetchone()
            if request is None:
                return None
            role = conn.execute("SELECT recipient FROM messages WHERE id=?", (message_id,)).fetchone()[0]
            attempt_id = self.store.start_notification(conn, message_id, role, request["method"], request["attempts"])
        try:
            result = self.notify_role(
                conn,
                role,
                request["method"],
                actor=request["delivery_actor"] or actor,
                bound=True,
                retry=request["attempts"] > 1 or retry,
                attempt_id=attempt_id,
                native_delivery=request["delivery_actor"] is not None,
            )
        except HookDenied as exc:
            result = NotificationResult(False, str(exc), "manual", "hook_denied")
        except HookError as exc:
            result = NotificationResult(False, str(exc), "manual", "hook_error")
        except PermissionError as exc:
            result = NotificationResult(False, str(exc), "manual", "policy_denied")
        except ValueError as exc:
            result = NotificationResult(False, str(exc), "manual", "invalid_request")
        retryable = result.method in ("app-server-turn", "control-socket")
        delay = min(300, 5 * 2 ** min(6, request["attempts"] - 1))
        due = None
        if not result.ok and retryable:
            due = (datetime.now(UTC) + timedelta(seconds=delay)).replace(microsecond=0).isoformat()
        with conn:
            # Transport outcomes are recorded with their provider response. This also closes
            # attempts that terminated before reaching the transport, such as a denied hook.
            self.store.record_notification(
                conn,
                message_id,
                role,
                request["method"] if result.method == "manual" else result.method,
                "notified" if result.ok else "notify_failed",
                result.details,
                attempt_id=attempt_id,
                failure_code=None if result.ok else (result.failure_code or "delivery_failed"),
            )
            conn.execute(
                "UPDATE wake_requests SET due=?,lease=NULL,last_error=? WHERE message_id=? AND lease=?",
                (due, None if result.ok else result.details, message_id, lease),
            )
        return result

    def retry_wakes(self, conn, scope_role, notify_target=None, *, sender=None, permission_failures_only=False) -> None:
        rows = conn.execute(
            """SELECT w.message_id FROM wake_requests w JOIN messages m ON m.id=w.message_id
               JOIN roles r ON r.name=m.recipient WHERE w.due<=? AND r.state='active'
               AND m.state IN ('queued','notified','retrying')
               AND w.delivery_actor IS NULL
               AND (NOT ? OR EXISTS (
                 SELECT 1 FROM notifications n WHERE n.message_id=w.message_id AND n.attempt=w.attempts
                   AND n.failure_code='transport_permission_denied'
                   AND n.method IN ('app-server-turn','control-socket')))
               AND (? IS NULL OR m.sender=?)
               AND (? IS NULL OR m.recipient=? OR (m.sender=? AND m.recipient=?))
               ORDER BY w.due,w.message_id LIMIT 100""",
            (
                utc_now(),
                permission_failures_only,
                sender,
                sender,
                scope_role,
                scope_role,
                notify_target[0] if notify_target else None,
                notify_target[1] if notify_target else None,
            ),
        ).fetchall()
        for row in rows:
            self.deliver_wake(conn, row["message_id"], retry=True)

    def send_notice(
        self,
        conn: sqlite3.Connection,
        *,
        sender: str,
        recipient: str,
        summary: str,
        body: str,
        force: bool = False,
        wake: bool = True,
        notify_method: str = "auto",
        actor: str | None = None,
    ) -> SendMessageResult:
        authorize(self.store.config, self.context, "message.send", sender=sender, recipient=recipient)
        role = self.store.get_role(conn, recipient)
        if role is None:
            raise KeyError(f"Unknown recipient role: {recipient}")

        state = "completed"
        blocked = None
        if role["state"] != "active" and not force:
            state = f"blocked_by_role_{role['state']}"
            blocked = {"role": recipient, "state": role["state"]}

        message = self.store.create_message(
            conn,
            sender=sender,
            recipient=recipient,
            priority="low",
            summary=summary,
            body=body,
            state=state,
            message_kind="notice",
        )
        self.hook_runner.run(
            self.store,
            conn,
            "message.created",
            {"message": message_to_dict(message), "blocked": blocked, "notice": True},
            actor=actor or sender,
        )

        notification = None
        if state == "completed" and wake:
            ok, details = self.store.notify_role(
                conn,
                recipient,
                notify_method,
                notice_message_id=message.id,
                notice_summary=summary,
            )
            notification = NotificationResult(ok=ok, details=details, method=notify_method)
        return SendMessageResult(message=message, blocked=blocked, notification=notification)

    def claim_next(
        self,
        conn: sqlite3.Connection,
        role: str,
        claim_seconds: int,
        *,
        actor: str | None = None,
    ) -> sqlite3.Row | None:
        self.hook_runner.run(
            self.store,
            conn,
            "message.before_claim",
            {"role": role, "claim_seconds": claim_seconds},
            actor=actor or role,
        )
        row = self.store.claim_next(conn, role, claim_seconds)
        if row is not None:
            self.hook_runner.run(
                self.store,
                conn,
                "message.claimed",
                {"message": row_to_dict(row)},
                actor=actor or role,
            )
        return row

    def ack_message(
        self,
        conn: sqlite3.Connection,
        role: str,
        message_id: str,
        *,
        actor: str | None = None,
    ) -> sqlite3.Row:
        row = self.store.ack_message(conn, role, message_id)
        self.hook_runner.run(
            self.store,
            conn,
            "message.acknowledged",
            {"message": row_to_dict(row)},
            actor=actor or role,
        )
        return row

    def complete_message(self, conn, role, message_id, status, summary, *, actor=None):
        return self.complete_message_with_optional_reply(conn, role, message_id, status, summary, actor=actor).message

    def prepare_completion(self, conn, role, message_id, status, summary, actor):
        data = self.hook_runner.run(
            self.store,
            conn,
            "message.before_complete",
            {
                "message": {
                    "id": message_id,
                    "role": role,
                    "status": status,
                    "summary": summary,
                }
            },
            actor=actor or role,
        ).data
        message = data.get("message") or {}
        status = str(message.get("status") or status)
        summary = str(message.get("summary") if message.get("summary") is not None else summary)
        return status, summary

    def completion_receipt(self, conn, row, request) -> CompleteMessageResult | None:
        receipt = conn.execute("SELECT * FROM completion_receipts WHERE task_id=?", (row["id"],)).fetchone()
        if receipt is None:
            return None
        if receipt["request"] != request:
            raise ValueError("Completion conflicts with the recorded request")
        if row["state"] != "completed":
            # Another connection may have committed between the original read and receipt lookup.
            row = self.store._message_for_role(conn, row["recipient"], row["id"])
        reply = None
        if receipt["reply_id"]:
            saved = conn.execute("SELECT * FROM messages WHERE id=?", (receipt["reply_id"],)).fetchone()
            values = {f.name: saved[f.name] for f in fields(Message)}
            values["body_path"] = self.store.message_body_path(saved)
            blocked = None
            if saved["state"].startswith("blocked_by_role_"):
                blocked = {"role": saved["recipient"], "state": saved["state"].removeprefix("blocked_by_role_")}
            reply = SendMessageResult(Message(**values), blocked)
        return CompleteMessageResult(row, reply, receipt["skipped"])

    def complete_message_with_optional_reply(
        self,
        conn,
        role,
        message_id,
        status,
        summary,
        *,
        reply_to_sender=False,
        reply_wake=True,
        actor=None,
        allow_open_todos=False,
        resolved_by: str | None = None,
    ) -> CompleteMessageResult:
        options = [status, summary, reply_to_sender, reply_wake if reply_to_sender else False]
        if resolved_by is not None:
            options.append(resolved_by)
        arguments = json.dumps(options)
        request = hashlib.sha256(arguments.encode()).hexdigest()
        row = self.store._message_for_role(conn, role, message_id)
        prior = self.completion_receipt(conn, row, request)
        if prior:
            return prior
        status, summary = self.prepare_completion(conn, role, message_id, status, summary, actor)
        skipped = None
        prepared = None
        if reply_to_sender:
            if row["sender"] not in self.store.config.roles:
                skipped = f"sender {row['sender']!r} is not a managed role"
            elif is_completion_reply(self.store, conn, row):
                skipped = "message is already a completion reply"
            else:
                prepared = self.prepare_message(
                    conn,
                    Outgoing(
                        sender=role,
                        recipient=row["sender"],
                        priority="normal",
                        summary=f"{role} completed: {row['summary']}",
                        body=f"Completed message: {message_id}\nOriginal summary: {row['summary']}\nStatus: {status}\nResult: {summary}",
                        wake=reply_wake,
                        related_to=message_id,
                        message_kind="completion_notice",
                    ),
                    actor,
                    linked=True,
                )
        reply = None
        with message_transaction(conn) as exports:
            row = self.store._message_for_role(conn, role, message_id)
            prior = self.completion_receipt(conn, row, request)
            if prior:
                return prior
            if not allow_open_todos:
                open_todos = self.store.open_todo_count(conn, role=role, message_id=message_id)
                if open_todos:
                    raise ValueError(
                        f"Message {message_id} has {open_todos} open todo(s); "
                        "complete or supersede them, or pass --allow-open-todos"
                    )
            if conn.execute("SELECT 1 FROM review_requests WHERE task_id=?", (message_id,)).fetchone():
                latest = conn.execute(
                    "SELECT verdict FROM submissions WHERE task_id=? ORDER BY id DESC LIMIT 1", (message_id,)
                ).fetchone()
                if not latest or latest["verdict"] != "accept":
                    raise ValueError("Task requires acceptance of the current candidate")
            if conn.execute(
                "SELECT 1 FROM submissions WHERE review_message=? AND verdict IS NULL", (message_id,)
            ).fetchone():
                raise ValueError("Record a review decision for this assignment")
            row = self.store.complete_message(conn, role, message_id, status, summary, after_commit=exports)
            if resolved_by is not None:
                self.record_pickup_resolution(conn, row, resolved_by, actor or role, exports)
            if prepared:
                reply = self.persist_message(conn, prepared, exports)
            conn.execute(
                "INSERT INTO completion_receipts VALUES(?,?,?,?)",
                (message_id, request, reply.message.id if reply else None, skipped),
            )
        self.hook_runner.run(self.store, conn, "message.completed", {"message": row_to_dict(row)}, actor=actor or role)
        if reply:
            reply = self.finish_send(conn, reply, actor or role)
        return CompleteMessageResult(row, reply, skipped)

    def record_pickup_resolution(self, conn, notice, evidence_id, actor, exports):
        original = conn.execute(
            """SELECT m.* FROM wake_requests w JOIN messages m ON m.id=w.message_id
               WHERE w.message_id=? AND w.feedback_id=? AND w.delivery_actor IS NOT NULL AND m.sender=?""",
            (notice["related_to"], notice["id"], notice["recipient"]),
        ).fetchone()
        if notice["message_kind"] != "delivery_notice" or original is None or notice["result_status"] != "done":
            raise ValueError("--resolved-by requires successful completion of a native delivery notice")
        evidence = conn.execute("SELECT * FROM messages WHERE id=?", (evidence_id,)).fetchone()
        if (
            evidence is None
            or evidence_id in (notice["id"], original["id"])
            or evidence["message_kind"] == "delivery_notice"
        ):
            raise ValueError("Choose a separate result or accepted handoff as pickup evidence")
        authorize_message_read(conn, self.store, self.context, evidence)
        if evidence["state"] not in ("acknowledged", "completed"):
            raise ValueError("Pickup evidence must be an acknowledged or completed message")
        if original["supervised_task"] and evidence["supervised_task"]:
            if evidence["supervised_task"] != original["supervised_task"]:
                raise ValueError("Pickup evidence belongs to another supervised task")
        elif not {evidence["sender"], evidence["recipient"]}.intersection((original["sender"], original["recipient"])):
            raise ValueError("Unlinked pickup evidence must involve a participant in the original handoff")
        self.store.record_event(
            conn,
            "delivery.pickup_reconciled",
            actor,
            original["id"],
            {"notice": notice["id"], "resolved_by": evidence_id},
            after_commit=exports,
        )

    def notify_role(
        self,
        conn: sqlite3.Connection,
        role: str,
        method: str = "auto",
        *,
        actor: str | None = None,
        bound: bool = False,
        retry: bool = False,
        attempt_id: int | None = None,
        native_delivery: bool = False,
    ) -> NotificationResult:
        requested_method = method
        data = self.hook_runner.run(
            self.store,
            conn,
            "notification.before",
            {"notification": {"role": role, "method": method}},
            actor=actor,
        ).data
        notification = data.get("notification") or {}
        final_role = str(notification.get("role") or role)
        if bound and final_role != role:
            raise ValueError("A queued wake must target its message recipient")
        role = final_role
        method = normalize_notify_method(str(notification.get("method") or method))
        if method == "auto":
            role_row = self.store.get_role(conn, role)
            if role_row is None:
                raise KeyError(f"Unknown role: {role}")
            method = normalize_notify_method(role_notify_method(role_row))
        if native_delivery and method != "app-server-turn":
            raise ValueError("Native handoff requires app-server-turn delivery")
        if retry and method not in ("app-server-turn", "control-socket"):
            return NotificationResult(
                False,
                f"Automatic retry requires structured delivery; configured method is {method}",
                method,
                "unsupported_method",
            )
        if not bound or (self.store.config.policy.hierarchy and method == "send-keys"):
            authorize(self.store.config, self.context, "role.notify", role=role, method=method)
        if attempt_id is not None and requested_method != method:
            with conn:
                conn.execute("UPDATE notifications SET method=? WHERE id=?", (method, attempt_id))
        ok, details = self.store.notify_role(conn, role, method, attempt_id=attempt_id)
        event = "notification.after" if ok else "notification.failed"
        self.hook_runner.run(
            self.store,
            conn,
            event,
            {"notification": {"role": role, "method": method, "ok": ok, "details": details}},
            actor=actor,
        )
        return NotificationResult(ok=ok, details=details, method=method)


def message_to_dict(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "sender": message.sender,
        "recipient": message.recipient,
        "priority": message.priority,
        "summary": message.summary,
        "body_path": str(message.body_path),
        "state": message.state,
        "created_at": message.created_at,
        "updated_at": message.updated_at,
        "correlation_key": message.correlation_key,
        "related_to": message.related_to,
        "supersedes": message.supersedes,
        "message_kind": message.message_kind,
    }


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def required_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None or str(value).strip() == "":
        raise ValueError(f"missing required message field: {key}")
    return str(value)


def optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def is_completion_reply(store: Store, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    try:
        if row["message_kind"] == "completion_notice":
            return True
    except (IndexError, KeyError):
        pass
    try:
        body = store.read_message_body(conn, row)
    except OSError:
        return " completed: " in str(row["summary"])
    return body.startswith("Completed message: ") and "\nOriginal summary: " in body
