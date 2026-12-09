"""Track an outcome across delegated assignments. All state transitions run in the caller's transaction."""

from datetime import UTC, datetime, timedelta

from .policy import supervisor

CHECKPOINT_DUE = "Action checkpoint or external review is due"

SCHEMA = """
CREATE TABLE IF NOT EXISTS supervised_tasks (
 task TEXT PRIMARY KEY REFERENCES messages(id), owner TEXT NOT NULL, created TEXT NOT NULL,
 engaged INTEGER NOT NULL DEFAULT 0, closed TEXT, evidence TEXT,
 dependency TEXT, party TEXT, follow_up TEXT, review_at TEXT, wait_ref TEXT
);
CREATE TABLE IF NOT EXISTS unattended (
 id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES supervised_tasks(task),
 opened TEXT NOT NULL, reason TEXT NOT NULL, settled TEXT, owner_message TEXT,
 escalated TEXT, notice TEXT, error_since TEXT, last_error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_unattended ON unattended(task) WHERE settled IS NULL;
CREATE TABLE IF NOT EXISTS task_cutoffs (
 task TEXT NOT NULL REFERENCES supervised_tasks(task), reference TEXT NOT NULL, deadline TEXT NOT NULL,
 observed TEXT, evidence TEXT, PRIMARY KEY(task,reference)
);
CREATE TABLE IF NOT EXISTS supervision_contacts (
 episode INTEGER NOT NULL REFERENCES unattended(id), role TEXT NOT NULL, message TEXT NOT NULL REFERENCES messages(id),
 PRIMARY KEY(episode,role)
);
CREATE TABLE IF NOT EXISTS improvement_cases (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, task TEXT NOT NULL, source TEXT NOT NULL,
 created TEXT NOT NULL, UNIQUE(kind,task,source)
);
CREATE TABLE IF NOT EXISTS improvement_clock (
 id INTEGER PRIMARY KEY CHECK(id=1), next_scan TEXT NOT NULL, cursor INTEGER NOT NULL, seed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS improvement_drafts (
 digest TEXT PRIMARY KEY, pattern TEXT NOT NULL, evidence_id INTEGER NOT NULL,
 created TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', notice TEXT,
 UNIQUE(pattern,evidence_id,digest)
);
CREATE TABLE IF NOT EXISTS improvement_decisions (
 digest TEXT NOT NULL REFERENCES improvement_drafts(digest), decision TEXT NOT NULL,
 statement BLOB NOT NULL, signature BLOB NOT NULL, recorded TEXT NOT NULL, PRIMARY KEY(digest,decision)
);
"""


def current_assignment(db, role):
    rows = db.execute(
        """SELECT DISTINCT m.supervised_task FROM messages m JOIN supervised_tasks t
        ON t.task=m.supervised_task WHERE recipient=? AND m.state IN ('claimed','acknowledged') AND t.closed IS NULL
        LIMIT 2""",
        (role,),
    ).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def enroll(db, config, message, sender, recipient, related, now):
    parent = db.execute("SELECT supervised_task FROM messages WHERE id=?", (related,)).fetchone() if related else None
    root = parent and parent[0]
    if not related and recipient in config.roles and sender == supervisor(config, recipient):
        root = current_assignment(db, sender)
    if root:
        if not db.execute("SELECT 1 FROM supervised_tasks WHERE task=? AND closed IS NULL", (root,)).fetchone():
            return
    elif recipient in config.roles and (sender == "operator" or sender == supervisor(config, recipient)):
        owner = supervisor(config, recipient) or recipient
        if owner not in config.roles:
            owner = recipient
        db.execute("INSERT INTO supervised_tasks(task,owner,created) VALUES(?,?,?)", (message, owner, now))
        root = message
    else:
        return
    db.execute("UPDATE messages SET supervised_task=? WHERE id=?", (root, message))
    unavailable = db.execute(
        """SELECT r.name FROM roles r JOIN supervised_tasks t ON t.task=?
            WHERE r.name IN (t.owner,?) AND r.state NOT IN ('active','draining') LIMIT 1""",
        (root, recipient),
    ).fetchone()
    if unavailable:
        db.execute("UPDATE supervised_tasks SET engaged=1 WHERE task=?", (root,))
        reconcile(db, root, now, f"{unavailable[0]} unavailable during delegation")


def task_for(db, message):
    row = db.execute("SELECT supervised_task FROM messages WHERE id=?", (message,)).fetchone()
    if not row or not row[0]:
        raise ValueError("assignment is not linked to a supervised task")
    return row[0]


def check_assignment(db, task, role):
    if not db.execute(
        """SELECT 1 FROM supervised_tasks t WHERE t.task=? AND t.closed IS NULL AND
             (t.owner=? OR EXISTS(SELECT 1 FROM messages m WHERE m.supervised_task=t.task AND m.recipient=?))""",
        (task, role, role),
    ).fetchone():
        raise ValueError("role has no assignment on this open task")


def accepted_action(db, task, now):
    # Once a role records obligations, its inbox ACK alone cannot mask a paused action.
    return db.execute(
        """SELECT role, current_summary AS action, next_update_at AS checkpoint FROM obligations
           WHERE supervised_task=? AND status='active' AND next_update_at>?
           AND accepted_action_at IS NOT NULL AND role IN (SELECT name FROM roles WHERE state IN ('active','draining'))
           UNION ALL SELECT recipient,summary,strftime('%Y-%m-%dT%H:%M:%S+00:00',acknowledged_at,'+1 hour')
           FROM messages m WHERE supervised_task=?
           AND state='acknowledged' AND julianday(acknowledged_at,'+1 hour')>julianday(?)
           AND recipient IN (SELECT name FROM roles WHERE state IN ('active','draining'))
           AND NOT EXISTS (SELECT 1 FROM messages child
             WHERE child.supervised_task=m.supervised_task AND child.sender=m.recipient AND child.id!=m.id
               AND child.acknowledged_at IS NOT NULL)
           AND NOT EXISTS (SELECT 1 FROM obligations o
             WHERE o.supervised_task=m.supervised_task AND o.role=m.recipient)
           LIMIT 1""",
        (task, now, task, now),
    ).fetchone()


def reconcile(db, task, now, reason):
    row = db.execute("SELECT * FROM supervised_tasks WHERE task=?", (task,)).fetchone()
    if row is None:
        return
    covered = row["closed"] or not row["engaged"] or (row["review_at"] and row["review_at"] > now)
    waiting = row["review_at"] is not None
    if covered or (not waiting and accepted_action(db, task, now)):
        episode = db.execute("SELECT * FROM unattended WHERE task=? AND settled IS NULL", (task,)).fetchone()
        if episode:
            db.execute(
                """UPDATE messages SET state='completed',completed_at=?,updated_at=?,result_status='superseded',
                result_summary='Supervision resumed' WHERE id IN (SELECT message FROM supervision_contacts WHERE episode=?)
                AND sender='watchdog:supervision' AND correlation_key GLOB 'unattended/*'
                AND state IN ('queued','notified','retrying')""",
                (now, now, episode["id"]),
            )
            db.execute(
                """UPDATE dispatch_notices SET state='superseded' WHERE id=?
                AND (state IN ('pending','unbound') OR (state='relay_pending' AND relay_offered=0))""",
                (episode["notice"],),
            )
        db.execute("UPDATE unattended SET settled=? WHERE task=? AND settled IS NULL", (now, task))
        return
    db.execute("""INSERT OR IGNORE INTO unattended(task,opened,reason) VALUES(?,?,?)""", (task, now, reason))


def closure_blocker(db, task):
    if db.execute(
        """SELECT 1 FROM messages m JOIN review_requests r ON r.task_id=m.id WHERE m.supervised_task=?
           AND coalesce((SELECT verdict FROM submissions WHERE task_id=m.id ORDER BY id DESC LIMIT 1),'')!='accept'
           LIMIT 1""",
        (task,),
    ).fetchone():
        return "task still requires an accepted review"
    if db.execute("SELECT 1 FROM messages WHERE supervised_task=? AND state!='completed' LIMIT 1", (task,)).fetchone():
        return "finish the linked inbox assignments before closing the outcome"
    if db.execute(
        "SELECT 1 FROM obligations WHERE supervised_task=? AND status IN ('active','paused','blocked') LIMIT 1", (task,)
    ).fetchone():
        return "settle the linked obligations before closing the outcome"
    return None


def on_transition(db, event, ref, actor, payload, now):
    if event == "role.state_changed":
        tasks = db.execute(
            """SELECT supervised_task FROM obligations WHERE role=? AND supervised_task IS NOT NULL
            UNION SELECT supervised_task FROM messages WHERE recipient=? AND supervised_task IS NOT NULL
            UNION SELECT task FROM supervised_tasks WHERE owner=? AND closed IS NULL""",
            (ref, ref, ref),
        ).fetchall()
        for task in tasks:
            if payload["state"] not in ("active", "draining"):
                db.execute("UPDATE supervised_tasks SET engaged=1 WHERE task=? AND closed IS NULL", (task[0],))
            reconcile(db, task[0], now, f"{ref} is {payload['state']}")
        return
    if event.startswith("obligation."):
        row = db.execute("SELECT supervised_task FROM obligations WHERE id=?", (ref,)).fetchone()
    elif event in ("message.acknowledged", "message.completed"):
        row = db.execute("SELECT supervised_task FROM messages WHERE id=?", (ref,)).fetchone()
    else:
        return
    if row and row[0]:
        if (
            event in ("obligation.started", "obligation.resumed", "obligation.updated")
            and actor == payload["role"]
            and payload.get("status", "active") == "active"
            and (payload.get("next_update_at") or "") > now
        ):
            db.execute("UPDATE obligations SET accepted_action_at=? WHERE id=?", (now, ref))
            db.execute(
                "UPDATE supervised_tasks SET dependency=NULL,party=NULL,follow_up=NULL,review_at=NULL,wait_ref=NULL WHERE task=?",
                (row[0],),
            )
        elif event == "obligation.paused":
            db.execute("UPDATE obligations SET accepted_action_at=NULL WHERE id=?", (ref,))
        if (
            event == "message.completed"
            and ref == row[0]
            and payload.get("status") == "done"
            and payload.get("summary")
            and not closure_blocker(db, ref)
        ):
            db.execute(
                """UPDATE supervised_tasks SET closed=?,evidence=? WHERE task=?
                   AND owner=(SELECT recipient FROM messages WHERE id=?)""",
                (
                    now,
                    payload["summary"],
                    ref,
                    ref,
                ),
            )
        db.execute("UPDATE supervised_tasks SET engaged=1 WHERE task=?", (row[0],))
        reconcile(db, row[0], now, payload.get("reason") or payload.get("summary") or event)


def open_episodes(db, role=None):
    return db.execute(
        """SELECT e.*,t.owner FROM unattended e JOIN supervised_tasks t USING(task)
        WHERE settled IS NULL AND (? IS NULL OR owner=?) ORDER BY e.id""",
        (role, role),
    ).fetchall()


def covered_findings(db, now):
    # The task-specific route already owns these reminders. Preserve unrelated
    # urgent messages, independent candidate reviews and transport retries.
    return {
        r[0]
        for r in db.execute(
            """WITH covered AS (
        SELECT task FROM supervised_tasks WHERE closed IS NULL AND review_at>?
        UNION SELECT task FROM unattended WHERE settled IS NULL)
        SELECT id FROM obligations WHERE supervised_task IN covered
        UNION SELECT id FROM messages WHERE supervised_task IN covered AND state='acknowledged'
        UNION SELECT c.message FROM supervision_contacts c JOIN unattended e ON e.id=c.episode
              WHERE e.settled IS NULL""",
            (now,),
        )
    }


def notice(db, config, kind, summary, body, ref, now):
    from .dispatcher import record_dispatch_notice

    return record_dispatch_notice(
        db,
        config,
        {
            "kind": kind,
            "actor": "orchestrator",
            "scope": "team",
            "summary": summary,
            "body": body,
            "ref_id": ref,
            "created_at": now,
        },
    )


def run_supervision(service, db, interval, method, now):
    from .dispatcher import cancel_settled_reminders, remind_unanswered
    from .store import message_transaction

    config = service.store.config
    with message_transaction(db):
        for t in db.execute("SELECT task FROM supervised_tasks WHERE closed IS NULL AND engaged=1").fetchall():
            reconcile(db, t[0], now, CHECKPOINT_DUE)
        if config.supervision == "active":
            cancel_settled_reminders(db)
            remind_unanswered(db, now, interval)
    if config.supervision != "active":
        return
    from .extensions.runner import HookError

    for episode in open_episodes(db):
        try:
            deliver_episode(service, db, episode, interval, method, now)
        except (PermissionError, ValueError, HookError, OSError) as exc:
            with db:
                db.execute(
                    "UPDATE unattended SET error_since=coalesce(error_since,?),last_error=? WHERE id=? AND settled IS NULL",
                    (now, str(exc)[:500], episode["id"]),
                )


def deliver_episode(service, db, episode, interval, method, now):
    from .service import Outgoing
    from .store import message_transaction

    config = service.store.config
    # Hooks can write their own audit rows. Prepare outside the writer lock,
    # then validate the episode and claim the delivery inside the transaction.
    last = db.execute(
        "SELECT role,message FROM supervision_contacts WHERE episode=? ORDER BY rowid DESC LIMIT 1",
        (episode["id"],),
    ).fetchone()
    escalating = bool(last)
    if episode["notice"]:
        return
    if escalating:
        submitted = db.execute(
            """SELECT MIN(created_at) FROM notifications WHERE message_id=?
                AND state IN ('submitted','notified')""",
            (last["message"],),
        ).fetchone()[0]
        sent = submitted or db.execute("SELECT created_at FROM messages WHERE id=?", (last["message"],)).fetchone()[0]
        if datetime.fromisoformat(now) < datetime.fromisoformat(sent) + timedelta(seconds=interval):
            return
    owner, task = episode["owner"], episode["task"]
    target = supervisor(config, last["role"]) if escalating and last["role"] in config.roles else owner
    if target is not None and target not in config.roles:
        escalating, target = True, None
    if episode["error_since"] and datetime.fromisoformat(now) >= datetime.fromisoformat(
        episode["error_since"]
    ) + timedelta(seconds=interval):
        # Surface failure of the notification itself. Never replay a denied job.
        escalating, target = True, None
    if (
        escalating
        and db.execute(
            "SELECT 1 FROM supervision_contacts WHERE episode=? AND role=?", (episode["id"], target)
        ).fetchone()
    ):
        target = None
    summary = f"Unattended task {task} needs an owner decision"
    body = (
        f"{episode['reason']}. Accountable role: {owner}. Accept a next action with a checkpoint, "
        "record an external wait with follow-up, or close the outcome with evidence."
    )
    if episode["last_error"]:
        body += " Owner handoff failed; inspect the team's local delivery diagnostics."
    outgoing = None
    if target in config.roles:
        outgoing = service.prepare_message(
            db,
            Outgoing(
                "watchdog:supervision",
                target,
                "high",
                summary,
                body,
                related_to=task,
                correlation_key=f"unattended/{episode['id']}/{target}",
                message_kind="notice",
                force=True,
                notify_method=method,
            ),
            "watchdog:supervision",
            linked=True,
        )
    pending = None
    with message_transaction(db) as exports:
        current = db.execute("SELECT * FROM unattended WHERE id=?", (episode["id"],)).fetchone()
        latest = db.execute(
            "SELECT role,message FROM supervision_contacts WHERE episode=? ORDER BY rowid DESC LIMIT 1",
            (episode["id"],),
        ).fetchone()
        if current["settled"] or current["notice"] or latest != last:
            return
        # A missed action can also leave its whole outcome unattended. Reuse the
        # checkpoint wake as the first contact, then follow the same reporting line.
        checkpoint = None
        if current["reason"] == CHECKPOINT_DUE and outgoing:
            checkpoint = db.execute(
                """SELECT m.id,m.recipient FROM obligations o JOIN messages m
                   ON m.correlation_key IN ('checkpoint/' || o.id || '/' || o.next_update_at || '/owner',
                                            'checkpoint/' || o.id || '/' || o.next_update_at || '/escalation')
                   JOIN supervised_tasks t ON t.task=o.supervised_task
                   WHERE t.task=? AND t.review_at IS NULL AND o.status IN ('active','blocked') AND o.next_update_at<=?
                     AND m.sender GLOB 'watchdog:*' AND m.message_kind='notice'
                     AND coalesce(m.result_status,'')!='superseded'
                     AND ((? AND m.recipient=?) OR (NOT ? AND m.recipient=o.role))
                   ORDER BY (m.recipient=?) DESC,m.created_at,m.id LIMIT 1""",
                (task, now, escalating, target, escalating, owner),
            ).fetchone()
        if checkpoint:
            target, contact = checkpoint["recipient"], checkpoint["id"]
        elif outgoing:
            pending = service.persist_message(db, outgoing, exports)
            contact = pending.message.id
        else:
            contact = None
        if contact:
            db.execute("INSERT INTO supervision_contacts VALUES(?,?,?)", (current["id"], target, contact))
        if escalating:
            launcher = None if contact else notice(db, config, "blocker", summary, body, task, now)
            db.execute(
                "UPDATE unattended SET escalated=coalesce(escalated,?),notice=? WHERE id=?",
                (now, launcher, current["id"]),
            )
            incident(db, "unattended", task, str(current["id"]), now)
        elif contact:
            db.execute(
                "UPDATE unattended SET owner_message=?,error_since=NULL,last_error=NULL WHERE id=?",
                (contact, current["id"]),
            )
    if pending:
        service.finish_send(db, pending, "watchdog:supervision")


def incident(db, kind, task, source, now):
    db.execute(
        "INSERT OR IGNORE INTO improvement_cases(kind,task,source,created) VALUES(?,?,?,?)", (kind, task, source, now)
    )


def snapshot(db, role=None, limit=-1):
    rows = []
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    for task in db.execute(
        """SELECT * FROM supervised_tasks WHERE closed IS NULL
            AND (? IS NULL OR owner=? OR task IN (SELECT supervised_task FROM obligations WHERE role=?))
            ORDER BY created DESC LIMIT ?""",
        (role, role, role, limit),
    ):
        action = accepted_action(db, task["task"], now)
        if task["dependency"] and task["review_at"] > now:
            detail = (
                f"waiting on {task['party']}: {task['dependency']} | {task['follow_up']} reviews {task['review_at']}"
            )
        elif task["review_at"]:
            detail = f"wait review due | {task['follow_up']} | {task['dependency']}"
        elif action:
            detail = f"{action['role']}: {action['action']} | checkpoint {action['checkpoint'] or 'inbox supervision'}"
        else:
            detail = "needs owner decision" if task["engaged"] else "awaiting acceptance"
        rows.append(f"{task['task']} | owner {task['owner']} | {detail}")
    return rows
