"""Local, bounded retrospectives. Proposals are inert data; adoption is a maintainer operation."""

import hashlib
import json
import logging
import os
import random
import re
import secrets
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from . import supervision
from .store import message_transaction

# Candidate checks for earlier intervention. The replay inputs describe observable
# facts at the decision boundary, independently of the reviewer or a language model.
RULES = {
    "unattended": (
        "Before the final action pauses, ask its owner to accept a follow-up.",
        ["last_action_pausing", "outcome_open", "no_external_wait"],
    ),
    "cutoff": (
        "At the pre-deadline checkpoint, verify the release receipt or assign follow-up.",
        ["checkpoint_due", "outcome_open", "release_receipt_missing"],
    ),
    "repeated_pause": (
        "At a repeated pause, ask the owner to record the next accepted action.",
        ["previous_pause", "last_action_pausing", "no_external_wait"],
    ),
    "early_completion": (
        "Publish an intermediate result while the parent remains open.",
        ["completion_requested", "outcome_open", "child_only"],
    ),
}


def weekly_scan(db, now, sampling):
    moment = datetime.fromisoformat(now)
    db.execute("INSERT OR IGNORE INTO improvement_clock VALUES(1,?,0,?)", (now, secrets.token_hex(16)))
    clock = db.execute("SELECT * FROM improvement_clock").fetchone()
    if clock["next_scan"] > now:
        return
    high = db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
    # Use event IDs for restart and ISO dates for the reporting window. Raw bodies
    # and review-generated messages never enter the review corpus.
    since = (moment - timedelta(days=7)).isoformat()
    window = now[:10]
    for kind, query in (
        (
            "repeated_pause",
            """SELECT o.supervised_task task, max(e.id) last FROM events e JOIN obligations o ON o.id=e.ref_id
          WHERE e.type='obligation.paused' AND o.supervised_task IS NOT NULL AND e.id>? AND e.id<=? AND e.created_at>=?
          GROUP BY o.supervised_task HAVING count(*)>=2""",
        ),
        (
            "early_completion",
            """SELECT m.supervised_task task, max(e.id) last FROM events e JOIN messages m ON m.id=e.ref_id
          JOIN supervised_tasks t ON t.task=m.supervised_task WHERE e.type='milestone.recorded'
          AND json_extract(e.payload_json,'$.kind') IN ('complete','completion') AND (t.closed IS NULL OR t.closed>e.created_at)
          AND e.id>? AND e.id<=? AND e.created_at>=? GROUP BY m.supervised_task""",
        ),
    ):
        rows = db.execute(query, (clock["cursor"], high, since)).fetchall()
        if len(rows) >= 3:
            for row in rows:
                supervision.incident(db, kind, row["task"], str(row["last"]), now)
    if sampling:
        # Reservoir sampling uses constant space even for large weekly cohorts.
        rng = random.Random(clock["seed"] + window)
        selected = None
        for count, row in enumerate(
            db.execute(
                """SELECT task FROM supervised_tasks WHERE closed>=? AND closed<=?
            AND NOT EXISTS (SELECT 1 FROM improvement_cases c WHERE c.task=supervised_tasks.task)
            ORDER BY task""",
                (since, now),
            ),
            1,
        ):
            if rng.randrange(count) == 0:
                selected = row[0]
        if selected:
            supervision.incident(db, "sample", selected, window, now)
    db.execute("UPDATE improvement_clock SET cursor=?,next_scan=?", (high, (moment + timedelta(days=7)).isoformat()))


def draft_dir(store):
    path = store.runtime_dir / "private-reviews"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("review directory must be owner-only")
    return path


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def base_revision():
    # Hash the actual reviewed behavior, including editable installs without Git.
    return fingerprint(
        b"".join(
            Path(__file__).with_name(name).read_bytes()
            for name in ("improvements.py", "supervision.py", "store.py", "cli.py")
        )
    )


def replay(pattern, conditions):
    # Keep fixtures independent of the candidate, including a counterexample
    # for each predicate. Baseline has no preventive rule at this boundary.
    fixtures = {
        "unattended": [
            ("final investigator parks", "outcome_open last_action_pausing no_external_wait", True),
            ("documented external wait", "last_action_pausing outcome_open", False),
            ("other role continues", "no_external_wait outcome_open", False),
            ("outcome accepted", "last_action_pausing no_external_wait", False),
        ],
        "repeated_pause": [
            ("repeated park without handoff", "previous_pause last_action_pausing no_external_wait", True),
            ("first pause", "last_action_pausing no_external_wait", False),
            ("named dependency", "previous_pause last_action_pausing", False),
            ("active investigator", "previous_pause no_external_wait", False),
        ],
        "cutoff": [
            ("due without receipt", "checkpoint_due outcome_open release_receipt_missing", True),
            ("release verified", "outcome_open checkpoint_due", False),
            ("future checkpoint", "outcome_open release_receipt_missing", False),
            ("closed task", "checkpoint_due release_receipt_missing", False),
        ],
        "early_completion": [
            ("child result announced as final", "child_only outcome_open completion_requested", True),
            ("whole outcome delivered", "completion_requested child_only", False),
            ("regular progress", "child_only outcome_open", False),
            ("parent acceptance", "completion_requested outcome_open", False),
        ],
    }
    return [
        {
            "case": name,
            "expected": expected,
            "baseline_intervention": False,
            "candidate_intervention": all(flag in observed.split() for flag in conditions),
        }
        for name, observed, expected in fixtures[pattern]
    ]


def stage(store, db, pattern, now, instruction=None, conditions=None):
    text, defaults = RULES[pattern]
    conditions = defaults if conditions is None else conditions
    if not isinstance(conditions, list) or not conditions or any(c not in defaults for c in conditions):
        raise ValueError("choose replay conditions from the baseline candidate")
    if instruction is not None and (not isinstance(instruction, str) or not instruction.strip()):
        raise ValueError("candidate instruction must contain text")
    stats = db.execute("SELECT max(id),count(DISTINCT task) FROM improvement_cases WHERE kind=?", (pattern,)).fetchone()
    if not stats[0]:
        raise ValueError("no review evidence for this pattern")
    examples = db.execute("SELECT task,source FROM improvement_cases WHERE kind=? ORDER BY id DESC LIMIT 8", (pattern,))
    report = replay(pattern, conditions)
    artifact = {
        "pattern": pattern,
        "base": base_revision(),
        "instruction": instruction or text,
        "conditions": conditions,
        "evidence": [dict(row) for row in examples],
        "affected_tasks": stats[1],
        "eligible_tasks": db.execute("SELECT count(*) FROM supervised_tasks").fetchone()[0],
        "hypothesis": "An earlier owner checkpoint may prevent recurrence.",
        "replay": report,
        "scope": "Synthetic rule replay. Operator judgment and production impact require a pilot.",
        "rollback": "Revert the approved integration revision and retain its audit record.",
        "credits": "Google SRE postmortem criteria, Hermes Curator and Self-Evolution, GEPA. See docs/task-supervision.md.",
    }
    data = canonical(artifact)
    digest = fingerprint(data)
    directory = draft_dir(store)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, directory / digest)
        finally:
            tmp.unlink(missing_ok=True)
    exists = db.execute("SELECT 1 FROM improvement_drafts WHERE digest=?", (digest,)).fetchone()
    if not exists:
        db.execute(
            "UPDATE improvement_drafts SET state='superseded' WHERE pattern=? AND state IN ('pending','approved')",
            (pattern,),
        )
        db.execute(
            "INSERT INTO improvement_drafts(digest,pattern,evidence_id,created) VALUES(?,?,?,?)",
            (digest, pattern, stats[0], now),
        )
    return digest


def background_pass(store, now):
    try:
        with closing(store.connect(initialize_roles=False)) as db:
            run_reviews(store, db, now)
    except Exception:
        logging.exception("Private improvement review deferred until next supervision pass")


def run_reviews(store, db, now):
    with message_transaction(db):
        weekly_scan(db, now, store.config.review_sampling)
        # A deterministic reviewer checks sampled successes for an unattended
        # episode. Quiet samples remain recorded, with no proposal or model call.
        db.execute(
            """INSERT OR IGNORE INTO improvement_cases(kind,task,source,created)
            SELECT 'unattended',s.task,'sample/'||e.id,? FROM improvement_cases s JOIN unattended e USING(task)
            WHERE s.kind='sample' AND julianday(e.settled)-julianday(e.opened)>=1.0/48""",
            (now,),
        )
        for row in db.execute("SELECT DISTINCT kind FROM improvement_cases WHERE kind!='sample'").fetchall():
            pattern = row[0]
            previous = db.execute(
                "SELECT state,evidence_id FROM improvement_drafts WHERE pattern=? ORDER BY rowid DESC LIMIT 1",
                (pattern,),
            ).fetchone()
            if previous:
                if previous["state"] != "rejected":
                    continue
                additional = db.execute(
                    """SELECT count(DISTINCT c.task) FROM improvement_cases c
                    WHERE c.kind=? AND c.id>? AND NOT EXISTS (SELECT 1 FROM improvement_cases old
                        WHERE old.kind=c.kind AND old.task=c.task AND old.id<=?)""",
                    (pattern, previous["evidence_id"], previous["evidence_id"]),
                ).fetchone()[0]
                if additional < 3:
                    continue
            stage(store, db, pattern, now)
        if store.config.supervision != "active":
            return
        drafts = db.execute(
            "SELECT digest,pattern FROM improvement_drafts WHERE state='pending' AND notice IS NULL ORDER BY created LIMIT 8"
        ).fetchall()
        if drafts:
            body = "Review the evidence with tmux-team improvement show DIGEST.\n" + "\n".join(
                f"{r['pattern']} {r['digest']}" for r in drafts
            )
            ref = supervision.notice(
                db, store.config, "improvement", "Private upgrade proposals ready for review", body, None, now
            )
            db.executemany(
                "UPDATE improvement_drafts SET notice=? WHERE digest=?", [(ref, r["digest"]) for r in drafts]
            )


def artifact_for(store, db, digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("expected a SHA-256 proposal digest")
    row = db.execute("SELECT * FROM improvement_drafts WHERE digest=?", (digest,)).fetchone()
    if not row:
        raise ValueError("unknown proposal revision")
    data = (draft_dir(store) / row["digest"]).read_bytes()
    if fingerprint(data) != row["digest"]:
        raise ValueError("proposal digest mismatch")
    return row, json.loads(data)


def statement(store, digest, decision):
    return canonical({"team": str(store.db_path.resolve()), "digest": digest, "decision": decision}) + b"\n"


def decide(store, db, digest, decision, signature, now):
    row, artifact = artifact_for(store, db, digest)
    transitions = {
        "approve": ("pending", "approved"),
        "reject": ("pending", "rejected"),
        "applied": ("approved", "applied"),
        "reverted": ("applied", "reverted"),
    }
    before, after = transitions[decision]
    signers = signer_registry()
    signed = signature.read_bytes()
    if len(signed) > 16384:
        raise ValueError("invalid SSH signature size")
    content = statement(store, digest, decision)
    with tempfile.NamedTemporaryFile() as verified_signature:
        verified_signature.write(signed)
        verified_signature.flush()
        result = subprocess.run(
            [
                "/usr/bin/ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(signers),
                "-I",
                "operator",
                "-n",
                "tmux-team-improvement",
                "-s",
                verified_signature.name,
            ],
            input=content,
            capture_output=True,
            timeout=10,
            check=False,
        )
    if result.returncode:
        raise ValueError("operator signature verification failed")
    if decision == "approve" and (
        artifact["base"] != base_revision()
        or any(r["expected"] != r["candidate_intervention"] for r in artifact["replay"])
    ):
        raise ValueError("regenerate and replay the candidate on the current base")
    if row["state"] == after:
        return
    with message_transaction(db) as exports:
        if not db.execute(
            "UPDATE improvement_drafts SET state=? WHERE digest=? AND state=?", (after, digest, before)
        ).rowcount:
            raise ValueError("decision is stale for this revision")
        store.record_event(
            db, "improvement.decision", "operator", digest, {"decision": decision, "at": now}, after_commit=exports
        )
        db.execute("INSERT INTO improvement_decisions VALUES(?,?,?,?,?)", (digest, decision, content, signed, now))


def signer_registry():
    # Team processes can share the operator's Unix account. Keep the trust
    # anchor outside both the project and that account's writable home.
    registry = Path("/etc/tmux-team/improvement-allowed-signers").resolve(strict=True)
    for path in (registry, *registry.parents):
        metadata = path.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise PermissionError("improvement signer registry must be administrator-controlled")
    return registry


def metrics(db, now):
    counts = dict(
        db.execute("""SELECT 'eligible_tasks',count(*) FROM supervised_tasks
        UNION ALL SELECT 'unattended_episodes',count(*) FROM unattended
        UNION ALL SELECT 'owner_alerts',count(*) FROM unattended WHERE owner_message IS NOT NULL
        UNION ALL SELECT 'launcher_escalations',count(*) FROM unattended WHERE notice IS NOT NULL
        UNION ALL SELECT 'settled_owner_alerts',count(*) FROM unattended WHERE owner_message IS NOT NULL AND settled IS NOT NULL
        UNION ALL SELECT 'private_drafts',count(*) FROM improvement_drafts""")
    )
    counts["unattended_minutes"] = round(
        db.execute(
            "SELECT coalesce(sum((julianday(coalesce(settled,?))-julianday(opened))*1440),0) FROM unattended", (now,)
        ).fetchone()[0],
        2,
    )
    counts["review_model_calls"] = 0
    return counts
