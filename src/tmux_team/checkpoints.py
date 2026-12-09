"""Deliver one owner reminder and one escalation per recorded obligation deadline."""

from datetime import timedelta

from .extensions.runner import HookError
from .policy import supervisor
from .service import Outgoing
from .store import message_transaction


def due_checkpoints(db, runner, cutoff, response_cutoff, *, obligation=None):
    return db.execute(
        """WITH due AS (
             SELECT o.*, 'checkpoint/' || o.id || '/' || o.next_update_at AS key
             FROM obligations o LEFT JOIN supervised_tasks t ON t.task=o.supervised_task
             WHERE o.status IN ('active','blocked') AND o.next_update_at<=?
               AND (? IS NULL OR o.role=?) AND (? IS NULL OR o.id=?)
               AND t.closed IS NULL AND t.review_at IS NULL
           )
           SELECT d.id,d.role,d.current_summary,d.next_update_at,d.supervised_task,d.key,owner.created_at AS reminded_at
           FROM due d LEFT JOIN messages owner ON owner.correlation_key=d.key || '/owner'
                AND owner.sender GLOB 'watchdog:*' AND owner.message_kind='notice'
           WHERE (owner.id IS NULL OR owner.created_at<=?)
             AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.correlation_key=d.key || '/escalation'
                             AND m.sender GLOB 'watchdog:*' AND m.message_kind='notice')
           ORDER BY d.next_update_at,d.id""",
        (cutoff, runner["scope_role"], runner["scope_role"], obligation, obligation, response_cutoff),
    ).fetchall()


def escalation_role(config, owner, notify_role):
    return notify_role or (supervisor(config, owner) if owner in config.roles else None)


def already_escalated(db, due, recipient):
    return (
        due["reminded_at"]
        and due["supervised_task"]
        and db.execute(
            """SELECT 1 FROM unattended e JOIN supervision_contacts c ON c.episode=e.id
               JOIN messages m ON m.id=c.message WHERE e.task=? AND e.settled IS NULL AND c.role=?
               AND m.created_at>=?""",
            (due["supervised_task"], recipient, due["reminded_at"]),
        ).fetchone()
    )


def deliver_checkpoints(service, db, runner, now, grace_seconds):
    if runner["state"] != "running" or runner["delivery_method"] in ("", "none", "report-only"):
        return
    cutoff = (now - timedelta(seconds=max(0, grace_seconds))).isoformat(timespec="seconds")
    response_cutoff = (now - timedelta(seconds=runner["interval_seconds"])).isoformat(timespec="seconds")
    config = service.store.config
    sender = f"watchdog:{runner['name']}"
    for due in due_checkpoints(db, runner, cutoff, response_cutoff):
        owner = due["role"]
        recipient = owner
        stage = "owner"
        instruction = "Report the result, record the next checkpoint, or document the reason for a pause."
        if due["reminded_at"]:
            recipient = escalation_role(config, owner, runner["notify_role"])
            if recipient == owner or not recipient or service.store.get_role(db, recipient) is None:
                continue
            stage = "escalation"
            instruction = f"Reconcile the missed checkpoint with {owner} and take ownership of the next step."
        if already_escalated(db, due, recipient):
            continue
        notice = Outgoing(
            sender,
            recipient,
            "high",
            f"Checkpoint due for {owner}: {due['current_summary']}",
            f"Obligation {due['id']} had an update due at {due['next_update_at']}. {instruction}",
            correlation_key=f"{due['key']}/{stage}",
            related_to=due["supervised_task"],
            notify_method=runner["delivery_method"],
            message_kind="notice",
            force=True,
        )
        try:
            prepared = service.prepare_message(db, notice, sender, linked=True)
        except (PermissionError, HookError, ValueError) as exc:
            print(f"checkpoint {due['id']} handoff to {recipient} failed: {exc}", flush=True)
            continue
        with message_transaction(db) as exports:
            current = service.store.get_watchdog_runner(db, runner["name"])
            if current != runner or due not in due_checkpoints(
                db, runner, cutoff, response_cutoff, obligation=due["id"]
            ):
                continue
            if already_escalated(db, due, recipient):
                continue
            pending = service.persist_message(db, prepared, exports)
        try:
            result = service.finish_send(db, pending, sender)
        except (PermissionError, HookError, ValueError) as exc:
            print(
                f"checkpoint {due['id']} queued {pending.message.id} to {recipient}, delivery failed: {exc}", flush=True
            )
            continue
        delivery = result.notification.details if result.notification else "queued"
        print(f"checkpoint {due['id']} {stage}={recipient} message={result.message.id} delivery={delivery}", flush=True)
