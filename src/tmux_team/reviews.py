from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

from .service import Outgoing, TeamService
from .store import message_transaction, utc_now


def review_request(conn, task_id):
    row = conn.execute(
        """SELECT q.*, m.sender, m.recipient, m.state FROM review_requests q
           JOIN messages m ON m.id=q.task_id WHERE q.task_id=?""",
        (task_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"No review configured for {task_id}")
    return row


def review_action(
    service: TeamService,
    conn,
    action: str,
    task_id: str,
    *,
    candidate: str = "",
    verdict: str = "",
    evidence: str = "",
    reason: str = "",
) -> dict:
    actor = service.context.actor
    request = review_request(conn, task_id)
    if actor not in ("operator", request["reviewer"], request["sender"], request["recipient"]):
        raise PermissionError("Review requires an identified participant or operator")
    if action == "show":
        history = conn.execute("SELECT * FROM submissions WHERE task_id=? ORDER BY id", (task_id,))
        decisions = conn.execute(
            "SELECT actor,created_at,payload_json FROM events WHERE type='review.decide' AND ref_id=? ORDER BY id",
            (task_id,),
        )
        return {
            **dict(request),
            "submissions": [dict(row) for row in history],
            "decisions": [
                {"actor": row["actor"], "at": row["created_at"], **json.loads(row["payload_json"])} for row in decisions
            ],
        }
    candidate = candidate.lower()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", candidate):
        raise ValueError("Supply the full Git object ID or SHA-256 digest")
    if action == "submit":
        if actor != request["recipient"]:
            raise PermissionError("Only the task assignee can submit a candidate")
        outgoing = Outgoing(
            actor,
            request["reviewer"],
            "normal",
            f"Review {task_id}",
            f"Task: {task_id}\nCandidate: {candidate}\nCriterion: {request['criterion']}\n"
            "Inspect the candidate and record evidence with tmux-team review decide.",
            related_to=task_id,
            force=True,
        )
    elif action == "decide":
        if actor == "operator" and not reason.strip():
            raise ValueError("An operator override requires a reason")
        if actor not in ("operator", request["reviewer"]):
            raise PermissionError("Only the designated reviewer can decide")
        if actor != "operator" and reason:
            raise ValueError("Override reasons apply to the operator only")
        if verdict not in ("accept", "changes") or not evidence.strip():
            raise ValueError("Choose accept or changes and supply evidence")
        outgoing = Outgoing(
            actor,
            request["recipient"],
            "normal",
            f"Review {verdict}: {task_id}",
            f"Candidate: {candidate}\nEvidence: {evidence}",
            related_to=task_id,
            force=True,
            message_kind="completion_notice",
        )
    else:
        raise ValueError(f"Unknown review action {action}")

    prepared = service.prepare_message(conn, outgoing, actor, linked=True)
    with message_transaction(conn) as exports:
        request = review_request(conn, task_id)
        current = conn.execute(
            "SELECT * FROM submissions WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)
        ).fetchone()
        if action == "submit":
            if current and current["candidate"] == candidate:
                return dict(current)
            if request["state"] not in ("claimed", "acknowledged"):
                raise ValueError("Submission requires a claimed or acknowledged task")
            if conn.execute(
                "SELECT 1 FROM submissions WHERE task_id=? AND candidate=?", (task_id, candidate)
            ).fetchone():
                raise ValueError("Candidate has already been superseded")
            if current and current["verdict"] is None:
                conn.execute(
                    "UPDATE submissions SET verdict='superseded',decided_by=?,decided_at=? WHERE id=?",
                    (actor, utc_now(), current["id"]),
                )
                close_assignment(conn, current["review_message"], "superseded", candidate)
            delivery = service.persist_message(conn, prepared, exports)
            due = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=request["window_seconds"])
            conn.execute(
                """INSERT INTO submissions(task_id,candidate,review_message,submitted_at,due)
                            VALUES(?,?,?,?,?)""",
                (task_id, candidate, delivery.message.id, utc_now(), due.isoformat()),
            )
        else:
            if current is None or current["candidate"] != candidate:
                raise ValueError("Decision must name the current candidate")
            if current["verdict"]:
                if (current["verdict"], current["evidence"], current["decided_by"], current["override_reason"]) == (
                    verdict,
                    evidence,
                    actor,
                    reason,
                ):
                    return dict(current)
                if actor != "operator" or request["state"] == "completed":
                    raise ValueError("Candidate already has a different decision")
            if actor != "operator" and service.store.open_todo_count(
                conn, role=actor, message_id=current["review_message"]
            ):
                raise ValueError("Finish the review assignment's open todos before deciding")
            delivery = service.persist_message(conn, prepared, exports)
            conn.execute(
                """UPDATE submissions SET verdict=?,evidence=?,decided_by=?,decided_at=?,override_reason=?
                            WHERE id=?""",
                (verdict, evidence, actor, utc_now(), reason, current["id"]),
            )
            close_assignment(conn, current["review_message"], verdict, evidence)
        service.store.record_event(
            conn,
            f"review.{action}",
            actor,
            task_id,
            {
                "candidate": candidate,
                "message_id": delivery.message.id,
                **({"verdict": verdict, "evidence": evidence, "override_reason": reason} if action == "decide" else {}),
            },
            after_commit=exports,
        )
        result = conn.execute(
            "SELECT * FROM submissions WHERE task_id=? AND candidate=?", (task_id, candidate)
        ).fetchone()
    service.finish_send(conn, delivery, actor)
    return dict(result)


def close_assignment(conn, message_id, status, summary):
    now = utc_now()
    conn.execute(
        """UPDATE messages SET state='completed',result_status=?,result_summary=?,completed_at=?,updated_at=?
                    WHERE id=?""",
        (status, summary, now, now, message_id),
    )
