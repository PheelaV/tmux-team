import json
from pathlib import Path

from . import improvements, supervision
from .store import message_transaction, parse_utc_datetime, utc_now


def add_commands(parsers):
    group = parsers.add_parser("supervision", help="Inspect or settle ownership of delegated work")
    actions = group.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for name in ("enroll", "link", "wait", "resume", "close", "deadline", "receipt", "cutoff"):
        p = actions.add_parser(name)
        p.add_argument("task", help="Delegated task message ID")
        if name == "link":
            p.add_argument("obligation")
        if name == "wait":
            for flag in ("dependency", "party", "follow-up", "review-at", "reference"):
                p.add_argument("--" + flag, required=True)
        if name in ("deadline", "receipt"):
            p.add_argument("--reference", required=True)
        if name in ("close", "resume", "cutoff", "receipt"):
            p.add_argument("--evidence", required=True)
        if name in ("cutoff", "deadline"):
            p.add_argument("--deadline", required=True)
        if name in ("cutoff", "receipt"):
            p.add_argument("--observed-at", required=True)
    group = parsers.add_parser("improvement", help="Inspect and decide private, replayed proposals")
    actions = group.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("cases")
    actions.add_parser("metrics")
    revise = actions.add_parser("revise")
    revise.add_argument("pattern", choices=improvements.RULES)
    revise.add_argument("--instruction", required=True)
    revise.add_argument("--condition", action="append", required=True)
    for name in ("show", "statement", "decide"):
        p = actions.add_parser(name)
        p.add_argument("digest")
        if name != "show":
            p.add_argument("decision", choices=("approve", "reject", "applied", "reverted"))
        if name == "decide":
            p.add_argument("--signature", type=Path, required=True)


def improvement_command(store, db, args, actor):
    if actor not in ("operator", "orchestrator"):
        raise PermissionError("private reviews require the operator or orchestrator")
    if args.action == "metrics":
        print(json.dumps(improvements.metrics(db, utc_now()), indent=2))
    elif args.action in ("list", "cases"):
        table = "improvement_cases" if args.action == "cases" else "improvement_drafts"
        print(
            json.dumps([dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT 100")], indent=2)
        )
    elif args.action == "revise":
        with message_transaction(db):
            print(improvements.stage(store, db, args.pattern, utc_now(), args.instruction, args.condition))
    elif args.action == "statement":
        improvements.artifact_for(store, db, args.digest)
        print(improvements.statement(store, args.digest, args.decision).decode(), end="")
    elif args.action == "decide":
        improvements.decide(store, db, args.digest, args.decision, args.signature, utc_now())
        print(args.digest, args.decision)
    else:
        _, artifact = improvements.artifact_for(store, db, args.digest)
        print(json.dumps(artifact, indent=2))
    return 0


def supervision_command(store, db, args, actor):
    if args.action == "list":
        role = None if actor in ("orchestrator", "operator") else actor
        print("\n".join(supervision.snapshot(db, role)) or "No open supervised tasks.")
        return 0
    now = utc_now()
    with message_transaction(db) as exports:
        if args.action == "enroll":
            msg = db.execute("SELECT * FROM messages WHERE id=?", (args.task,)).fetchone()
            if not msg or msg["message_kind"] != "task":
                raise ValueError("enroll requires a task message")
            owner = supervision.supervisor(store.config, msg["recipient"]) or msg["recipient"]
            if owner not in store.config.roles:
                owner = msg["recipient"]
            if actor not in (owner, "operator"):
                raise PermissionError("enrollment requires the accountable supervisor")
            if not msg["supervised_task"]:
                db.execute(
                    "INSERT INTO supervised_tasks(task,owner,created,engaged) VALUES(?,?,?,?)",
                    (args.task, owner, now, int(bool(msg["acknowledged_at"] or msg["completed_at"]))),
                )
                db.execute("UPDATE messages SET supervised_task=? WHERE id=?", (args.task, args.task))
        task = supervision.task_for(db, args.task)
        row = db.execute("SELECT * FROM supervised_tasks WHERE task=?", (task,)).fetchone()
        if row["closed"] and args.action not in ("receipt", "cutoff"):
            raise ValueError("task outcome already closed")
        if actor not in (row["owner"], "operator") and (
            args.action != "receipt"
            or not db.execute(
                "SELECT 1 FROM messages WHERE supervised_task=? AND recipient=?", (task, actor)
            ).fetchone()
        ):
            raise PermissionError("disposition requires the accountable supervisor")
        payload = {}
        if args.action == "link":
            obligation = store.get_obligation(db, args.obligation)
            supervision.check_assignment(db, task, obligation["role"])
            if obligation["supervised_task"] not in (None, task):
                raise ValueError("obligation already belongs to another outcome")
            db.execute("UPDATE obligations SET supervised_task=? WHERE id=?", (task, args.obligation))
            db.execute("UPDATE supervised_tasks SET engaged=1 WHERE task=?", (task,))
            payload["obligation"] = args.obligation
        if args.action == "wait":
            review = parse_utc_datetime(args.review_at).isoformat()
            if (
                review <= now
                or args.follow_up not in store.config.roles
                or not all(s.strip() for s in (args.party, args.reference, args.dependency))
            ):
                raise ValueError(
                    "wait requires a future review, external dependency, evidence and configured follow-up role"
                )
            db.execute(
                """UPDATE supervised_tasks SET engaged=1, dependency=?,party=?,follow_up=?,review_at=?,wait_ref=?
                 WHERE task=?""",
                (args.dependency, args.party, args.follow_up, review, args.reference, task),
            )
            db.execute(
                """UPDATE messages SET state='completed',updated_at=?,completed_at=?,result_status='superseded',
                   result_summary='External wait recorded' WHERE related_to=? AND sender GLOB 'watchdog:*'
                   AND message_kind='notice' AND correlation_key GLOB 'checkpoint/*'
                   AND state IN ('queued','retrying','notified')""",
                (now, now, task),
            )
            payload = {
                "dependency": args.dependency,
                "party": args.party,
                "follow_up": args.follow_up,
                "review_at": review,
                "reference": args.reference,
            }
        if args.action in ("close", "cutoff", "resume", "receipt"):
            if not args.evidence.strip():
                raise ValueError("evidence is required")
            payload["evidence"] = args.evidence
        if args.action == "resume":
            db.execute(
                "UPDATE supervised_tasks SET dependency=NULL,party=NULL,follow_up=NULL,review_at=NULL,wait_ref=NULL WHERE task=?",
                (task,),
            )
        if args.action == "close":
            if reason := supervision.closure_blocker(db, task):
                raise ValueError(reason)
            db.execute("UPDATE supervised_tasks SET closed=?,evidence=? WHERE task=?", (now, args.evidence, task))
        if args.action in ("deadline", "receipt") and not args.reference.strip():
            raise ValueError("deadline reference must identify an exact outcome")
        if args.action == "deadline":
            deadline = parse_utc_datetime(args.deadline).isoformat()
            if deadline <= now:
                raise ValueError("register a future deadline")
            db.execute(
                "INSERT OR IGNORE INTO task_cutoffs(task,reference,deadline) VALUES(?,?,?)",
                (task, args.reference, deadline),
            )
            if (
                db.execute(
                    "SELECT deadline FROM task_cutoffs WHERE task=? AND reference=?", (task, args.reference)
                ).fetchone()[0]
                != deadline
            ):
                raise ValueError("reference has a different registered deadline")
            payload.update(reference=args.reference, deadline=deadline)
        if args.action in ("cutoff", "receipt"):
            observed = parse_utc_datetime(args.observed_at).isoformat()
            if observed > now:
                raise ValueError("receipt time is in the future")
            if args.action == "receipt":
                registered = db.execute(
                    "SELECT * FROM task_cutoffs WHERE task=? AND reference=?", (task, args.reference)
                ).fetchone()
                if not registered:
                    raise ValueError("unknown registered deadline")
                if registered["observed"] and (registered["observed"], registered["evidence"]) != (
                    observed,
                    args.evidence,
                ):
                    raise ValueError("conflicting receipt")
                db.execute(
                    "UPDATE task_cutoffs SET observed=?,evidence=? WHERE task=? AND reference=?",
                    (observed, args.evidence, task, args.reference),
                )
                deadline = registered["deadline"]
                payload["reference"] = args.reference
            else:
                deadline = parse_utc_datetime(args.deadline).isoformat()
                if observed <= deadline:
                    raise ValueError("reported outcome is within the cutoff")
            payload.update(deadline=deadline, observed_at=observed)
            if observed > deadline:
                supervision.incident(db, "cutoff", task, payload.get("reference", deadline), now)
        store.record_event(db, "supervision." + args.action, actor, task, payload, after_commit=exports)
        supervision.reconcile(db, task, now, args.action)
    print(task, args.action)
    return 0
