import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from test_app_server_delivery import FakeAppServer
from tmux_team import improvements, supervision
from tmux_team.cli import main
from tmux_team.config import load_config
from tmux_team.service import TeamService
from tmux_team.store import Store


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "team.toml"
        self.config.write_text(
            '[team]\nruntime_dir="runtime"\nsupervision="active"\n[roles.orchestrator]\n[roles.worker]\n'
        )
        self.store = Store(load_config(self.config))
        self.db = self.store.connect()
        self.addCleanup(self.db.close)
        self.service = TeamService(self.store)
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.task = self.send("operator", "orchestrator")

    def send(self, sender, recipient, **kw):
        return self.service.send_message(
            self.db,
            sender=sender,
            recipient=recipient,
            priority="normal",
            summary="Check outcome",
            body="Collect evidence",
            wake=False,
            **kw,
        ).message.id

    def cli(self, actor, *args):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(0, main(["--config", str(self.config), "--actor", actor, *args]))
        return out.getvalue()

    def stamp(self, seconds):
        return (self.now + timedelta(seconds=seconds)).isoformat()

    def start(self, role):
        return self.store.start_obligation(
            self.db,
            role=role,
            summary="Next check",
            goal="Result",
            created_by=role,
            task=self.task,
            next_update_at=self.stamp(300),
        )["id"]

    def tick(self, seconds, db=None):
        supervision.run_supervision(self.service, db or self.db, 60, "none", self.stamp(seconds))

    def park(self, order, restart=False):
        self.send("orchestrator", "worker", related_to=self.task)
        actions = {role: self.start(role) for role in order}
        for i, role in enumerate(order):
            self.store.pause_obligation(
                self.db, role=role, obligation_id=actions[role], reason="Work paused", review_at=self.stamp(1800)
            )
            if not i:
                if restart:
                    with closing(self.store.connect()) as reopened:
                        self.tick(1, reopened)
                self.assertEqual([], supervision.open_episodes(self.db))
        return actions

    def test_pause_orders_restart_and_recovery(self):
        self.park(("orchestrator", "worker"), restart=True)
        # A crash after the outbox commits leaves the wake retryable.
        with (
            patch.object(self.service, "finish_send", side_effect=RuntimeError("interrupted")),
            self.assertRaises(RuntimeError),
        ):
            self.tick(2)
        with closing(self.store.connect()) as reopened:
            self.tick(3, reopened)
        episode = supervision.open_episodes(self.db)[0]
        self.assertEqual(
            1,
            self.db.execute(
                "select count(*) from wake_requests where message_id=?", (episode["owner_message"],)
            ).fetchone()[0],
        )
        owner = self.store.claim_next(self.db, "orchestrator", 60)
        self.assertEqual(owner["id"], episode["owner_message"])
        self.store.ack_message(self.db, "orchestrator", owner["id"])
        self.tick(65)
        self.tick(66)
        self.assertEqual(1, self.db.execute("select count(*) from dispatch_notices where kind='blocker'").fetchone()[0])
        self.assertEqual(1, self.db.execute("select count(*) from improvement_cases").fetchone()[0])
        self.start("worker")
        self.assertFalse(supervision.open_episodes(self.db))
        self.assertEqual("superseded", self.db.execute("select state from dispatch_notices").fetchone()[0])

    def test_legitimate_wait_and_concurrent_wakes(self):
        self.park(("worker", "orchestrator"))
        self.cli(
            "orchestrator",
            "supervision",
            "wait",
            self.task,
            "--dependency",
            "external release",
            "--party",
            "maintainer",
            "--follow-up",
            "worker",
            "--review-at",
            self.stamp(150),
            "--reference",
            "ticket",
        )
        self.tick(60)
        self.assertFalse(supervision.open_episodes(self.db))

        def race(_):
            with closing(self.store.connect()) as db:
                self.tick(160, db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(race, range(2)))
        self.assertEqual(1, self.db.execute("select count(*) from supervision_contacts").fetchone()[0])
        self.cli("orchestrator", "supervision", "close", self.task, "--evidence", "Outcome verified")
        self.assertFalse(supervision.open_episodes(self.db))

    def test_child_completion_keeps_parent_open(self):
        self.store.claim_next(self.db, "orchestrator", 60)
        self.store.ack_message(self.db, "orchestrator", self.task)
        child = self.send("orchestrator", "worker")
        self.assertEqual(self.task, supervision.task_for(self.db, child))
        self.store.claim_next(self.db, "worker", 60)
        self.store.ack_message(self.db, "worker", child)
        self.store.complete_message(self.db, "worker", child, "done", "Preflight passed")
        self.assertIn("needs owner decision", self.cli("orchestrator", "supervision", "list"))

    def test_active_runner_delivers_one_native_owner_request_after_restart(self):
        self.park(("worker", "orchestrator"))
        with FakeAppServer() as server, patch("socket.create_connection", side_effect=server.create_connection):
            self.store.bind_role_app_server(self.db, "orchestrator", server.endpoint, "owner-thread")
            args = ("watchdog", "run", "--once", "--name", "team-supervision", "--delivery", "app-server-turn")
            for _ in range(2):
                self.cli("operator", *args)
            self.assertEqual(server.methods.count("thread/queue/add"), 1)
            self.assertEqual(server.queue_params["threadId"], "owner-thread")
            row = self.db.execute(
                "SELECT m.recipient,m.related_to FROM messages m JOIN supervision_contacts c ON c.message=m.id"
            ).fetchone()
            self.assertEqual(tuple(row), ("orchestrator", self.task))

    def test_normal_receipt_proactively_triggers_review_only_on_a_miss(self):
        with patch("tmux_team.supervision_cli.utc_now", return_value=self.stamp(-300)):
            self.cli(
                "operator",
                "supervision",
                "deadline",
                self.task,
                "--reference",
                "release",
                "--deadline",
                self.stamp(-100),
            )
            self.cli(
                "operator", "supervision", "deadline", self.task, "--reference", "other", "--deadline", self.stamp(-50)
            )
        for ref, delay in (("release", -80), ("other", -60), ("release", -80)):
            self.cli(
                "orchestrator",
                "supervision",
                "receipt",
                self.task,
                "--reference",
                ref,
                "--observed-at",
                self.stamp(delay),
                "--evidence",
                "receipt",
            )
        self.assertEqual(
            [("cutoff", "release")], [tuple(r) for r in self.db.execute("SELECT kind,source FROM improvement_cases")]
        )
        self.cli("operator", "watchdog", "run", "--once", "--name", "team-supervision", "--delivery", "app-server-turn")
        self.assertEqual(
            1, self.db.execute("SELECT count(*) FROM improvement_drafts WHERE pattern='cutoff'").fetchone()[0]
        )

    def test_assigned_action_requires_acceptance_and_independent_tasks_stay_separate(self):
        child = self.send("orchestrator", "worker", related_to=self.task)
        other = self.send("operator", "orchestrator")
        obligation = self.store.start_obligation(
            self.db,
            role="worker",
            summary="Investigate",
            goal=None,
            created_by="orchestrator",
            task=child,
            next_update_at=self.stamp(300),
        )
        self.assertEqual([self.task], [r["task"] for r in supervision.open_episodes(self.db)])
        self.store.update_obligation(
            self.db,
            role="worker",
            obligation_id=obligation["id"],
            summary="I own this check",
            actor="worker",
            next_update_at=self.stamp(300),
        )
        self.assertFalse(supervision.open_episodes(self.db))
        self.store.set_role_state(self.db, "worker", "paused")
        self.assertEqual([self.task], [r["task"] for r in supervision.open_episodes(self.db)])
        self.assertIn(other, self.cli("operator", "supervision", "list"))

    def test_weekly_scan_replay_and_sampling(self):
        for _ in range(3):
            self.task = self.send("orchestrator", "worker")
            oid = self.start("worker")
            for _ in range(2):
                self.store.pause_obligation(self.db, role="worker", obligation_id=oid, reason="pause")
                self.store.resume_obligation(
                    self.db, role="worker", obligation_id=oid, summary="Investigate", next_update_at=self.stamp(900)
                )
        healthy = self.send("orchestrator", "worker")
        self.cli("operator", "supervision", "close", healthy, "--evidence", "Verified")
        with self.db:
            improvements.weekly_scan(self.db, self.stamp(5), True)
        improvements.run_reviews(self.store, self.db, self.stamp(5))
        improvements.run_reviews(self.store, self.db, self.stamp(6))
        cases = self.db.execute("SELECT kind,count(*) FROM improvement_cases GROUP BY kind").fetchall()
        self.assertEqual({"sample": 1, "repeated_pause": 3}, dict(cases))
        digest = self.db.execute("SELECT digest FROM improvement_drafts").fetchone()[0]
        report = json.loads(self.cli("operator", "improvement", "show", digest))
        self.assertTrue(all(r["candidate_intervention"] == r["expected"] for r in report["replay"]))
        self.assertEqual(3, report["affected_tasks"])
        self.assertEqual(
            1, self.db.execute("select count(*) from dispatch_notices where kind='improvement'").fetchone()[0]
        )

    def test_signed_decisions_are_bound_to_revision_team_and_verdict(self):
        self.cli(
            "orchestrator",
            "supervision",
            "cutoff",
            self.task,
            "--deadline",
            self.stamp(-60),
            "--observed-at",
            self.stamp(-10),
            "--evidence",
            "release receipt",
        )
        improvements.run_reviews(self.store, self.db, self.stamp(1))
        digest = self.db.execute("select digest from improvement_drafts").fetchone()[0]
        self.assertEqual(0o600, os.stat(self.store.runtime_dir / "private-reviews" / digest).st_mode & 0o777)
        key = self.root / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        registry = self.root / "signers"
        registry.write_text("operator " + key.with_suffix(".pub").read_text())

        def sign(rev, decision):
            p = self.root / "decision"
            p.write_bytes(improvements.statement(self.store, rev, decision))
            sig = p.with_suffix(".sig")
            sig.unlink(missing_ok=True)
            subprocess.run(
                ["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", "tmux-team-improvement", str(p)], check=True
            )
            return sig

        with patch.object(improvements, "signer_registry", return_value=registry):
            sig = sign(digest, "reject")
            with self.assertRaisesRegex(ValueError, "verification failed"):
                improvements.decide(self.store, self.db, digest, "approve", sig, self.stamp(2))
            improvements.decide(self.store, self.db, digest, "reject", sig, self.stamp(2))
            with self.db:
                revised = improvements.stage(
                    self.store, self.db, "cutoff", self.stamp(4), "Capture a scoped release receipt."
                )
            with self.assertRaisesRegex(ValueError, "verification failed"):
                improvements.decide(self.store, self.db, revised, "reject", sig, self.stamp(5))
            for decision in ("approve", "applied", "reverted"):
                improvements.decide(self.store, self.db, revised, decision, sign(revised, decision), self.stamp(6))
        self.assertEqual(
            "reverted", self.db.execute("select state from improvement_drafts where digest=?", (revised,)).fetchone()[0]
        )
