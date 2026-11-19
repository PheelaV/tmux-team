from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from test_acp_tui import FakeControlSocket
from test_app_server_delivery import FakeAppServer
from tmux_team.app_server import submit_app_server_wake
from tmux_team.cli import main
from tmux_team.config import ConfigError, load_config
from tmux_team.extensions.runner import HookResult
from tmux_team.mcp_server import call_tool
from tmux_team.policy import PolicyContext
from tmux_team.service import TeamService
from tmux_team.store import Store


class ReliableWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "team.toml"
        self.config.write_text("""
[team]
runtime_dir="runtime"
[team.policy]
hierarchy=true
[roles.orchestrator]
[roles.worker]
notify_method="app-server-turn"
[roles.reviewer]
notify_method="app-server-turn"
[roles.peer.policy]
reports_to="worker"
can_send_to=["reviewer"]
""")
        self.store = Store(load_config(self.config))
        self.conn = self.store.connect()
        self.addCleanup(self.conn.close)
        self.operator = TeamService(self.store, context=PolicyContext(actor="operator"))

    def cli(self, actor, *args, ok=True):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), "--actor", actor, *args])
        if ok:
            self.assertEqual(code, 0, err.getvalue())
        else:
            self.assertNotEqual(code, 0, out.getvalue())
        return out.getvalue() if ok else err.getvalue()

    def task(self, **kwargs):
        return self.operator.send_message(
            self.conn,
            sender="orchestrator",
            recipient="worker",
            summary="Run checks",
            body="Check the candidate",
            priority="normal",
            **kwargs,
        )

    def test_completion_atomic_rollback_and_racing_retries(self):
        task = self.task(wake=False).message
        self.store.claim_next(self.conn, "worker", 60)

        def finish(service, conn, summary="verified"):
            return service.complete_message_with_optional_reply(
                conn, "worker", task.id, "done", summary, reply_to_sender=True
            )

        with (
            patch.object(self.operator, "persist_message", side_effect=OSError("injected")),
            self.assertRaises(OSError),
        ):
            finish(self.operator, self.conn)
        self.assertEqual(self.conn.execute("SELECT state FROM messages").fetchone()[0], "claimed")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM completion_receipts").fetchone()[0], 0)
        self.assertNotIn('"type": "message.completed"', self.store.events_path.read_text())
        # Two callers race, and the external wake is lost after the database commit.
        barrier = threading.Barrier(2)

        def attempt(_):
            with closing(self.store.connect()) as conn:
                service = TeamService(self.store)
                barrier.wait(timeout=3)
                try:
                    with patch.object(service, "finish_send", side_effect=ConnectionError("disconnect")):
                        return finish(service, conn).reply.message.id
                except ConnectionError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        saved = finish(self.operator, self.conn)
        self.assertCountEqual(results, [None, saved.reply.message.id])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM messages").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT attempts FROM wake_requests").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "conflicts"):
            finish(self.operator, self.conn, "different")

    def test_concurrent_completion_receipt_returns_committed_state_and_blocked_reply(self):
        task = self.task(wake=False).message
        self.store.claim_next(self.conn, "worker", 60)
        self.store.set_role_state(self.conn, "orchestrator", "paused", "operator")
        receipt = self.operator.completion_receipt

        def finish(service, conn):
            return service.complete_message_with_optional_reply(
                conn, "worker", task.id, "done", "ok", reply_to_sender=True
            )

        def commit_between_reads(conn, original, request):
            with closing(self.store.connect()) as other:
                finish(TeamService(self.store), other)
            return receipt(conn, original, request)

        with patch.object(self.operator, "completion_receipt", side_effect=commit_between_reads):
            result = finish(self.operator, self.conn)
        self.assertEqual(result.message["state"], "completed")
        self.assertEqual(result.reply.blocked, {"role": "orchestrator", "state": "paused"})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM wake_requests").fetchone()[0], 0)

    def test_retry_after_reopen_through_both_runtime_protocols(self):
        for method in ("app-server-turn", "control-socket"):
            with self.subTest(method=method):
                sent = self.task(notify_method=method)
                self.assertFalse(sent.notification.ok)
                message_id = sent.message.id
                with closing(self.store.connect()) as db:
                    db.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (message_id,))
                    db.commit()
                    service = TeamService(self.store)
                    self.store.set_role_state(db, "worker", "paused", "operator")
                    service.retry_wakes(db, "worker")
                    self.assertEqual(
                        db.execute("SELECT attempts FROM wake_requests WHERE message_id=?", (message_id,)).fetchone()[
                            0
                        ],
                        1,
                    )
                    self.store.set_role_state(db, "worker", "active", "operator")
                    if method == "app-server-turn":
                        with FakeAppServer() as server, patch("socket.create_connection", server.create_connection):
                            self.store.bind_role_app_server(db, "worker", server.endpoint, "worker-thread")
                            service.retry_wakes(db, "worker")
                            self.assertEqual(server.queue_params["threadId"], "worker-thread")
                    else:
                        path = self.root / "wake.sock"
                        caps = json.dumps({"control_socket": str(path), "runtime_session_id": "saved"})
                        db.execute("UPDATE roles SET capabilities_json=? WHERE name='worker'", (caps,))
                        db.commit()
                        server = FakeControlSocket(path, [{"state": "queued", "sessionId": "saved"}])
                        server.start()
                        service.retry_wakes(db, "worker")
                        server.join()
                        self.assertEqual(server.requests[0]["sessionId"], "saved")
                    service.retry_wakes(db, "worker")
                    self.assertEqual(
                        tuple(
                            db.execute(
                                "SELECT attempts,due FROM wake_requests WHERE message_id=?", (message_id,)
                            ).fetchone()
                        ),
                        (2, None),
                    )
                    self.assertEqual(self.store.claim_next(db, "worker", 60)["id"], message_id)
                    self.assertIsNone(self.store.claim_next(db, "worker", 60))
                    trace = json.loads(self.cli("worker", "trace", message_id, "--json"))
                    failed, submitted = trace["wake_attempts"]
                    self.assertEqual((failed["attempt"], failed["failure_code"]), (1, "binding_missing"))
                    self.assertEqual(
                        (submitted["attempt"], submitted["outcome"], submitted["method"]), (2, "submitted", method)
                    )
                    self.assertIn("worker-thread" if method == "app-server-turn" else "saved", submitted["details"])

    def test_watchdog_retries_own_alert_without_multiplying_tasks(self):
        sent = self.task()
        quiet = self.task(wake=False)
        self.conn.execute("UPDATE messages SET created_at='2000'")
        self.conn.commit()
        args = ("watchdog", "run", "--name", "test", "--role", "worker", "--once", "--delivery", "app-server-turn")
        first = self.cli("operator", *args)
        self.assertIn("unclaimed_pending", first)
        self.assertIn(sent.message.id, first)
        self.assertNotIn(quiet.message.id, first)
        alert = self.conn.execute("SELECT id,recipient FROM messages WHERE sender='watchdog:test'").fetchone()
        self.assertEqual(alert["recipient"], "orchestrator")
        self.conn.execute("UPDATE wake_requests SET due='2000'")
        self.conn.commit()
        with patch.object(Store, "notify_role", return_value=(True, "restored")) as wake:
            second = self.cli("operator", *args)
            self.assertIn("pressure_skipped", second)
            self.assertEqual({call.args[1] for call in wake.call_args_list}, {"worker", "orchestrator"})
            self.cli("operator", *args)
            self.assertEqual(wake.call_count, 2)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM messages").fetchone()[0], 3)

    def test_interrupted_external_delivery_retries_after_lease(self):
        with patch.object(Store, "notify_role", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.task()
        message_id = self.conn.execute("SELECT id FROM messages").fetchone()[0]

        def first_attempt():
            return json.loads(self.cli("worker", "trace", message_id, "--json"))["wake_attempts"][0]

        self.assertEqual(first_attempt()["outcome"], "in_progress")
        self.assertEqual(first_attempt()["method"], "app-server-turn")
        self.assertEqual(self.conn.execute("SELECT attempts FROM wake_requests").fetchone()[0], 1)
        self.conn.execute("UPDATE wake_requests SET due='2000'")
        self.conn.commit()
        self.assertEqual(first_attempt()["outcome"], "outcome_unknown")
        self.assertIsNone(first_attempt()["finished_at"])
        with patch.object(Store, "notify_role", return_value=(True, "received")):
            self.operator.retry_wakes(self.conn, None)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT attempts FROM wake_requests").fetchone()[0], 2)
        self.assertEqual(first_attempt()["outcome"], "outcome_unknown")

    def test_trace_separates_overlapping_messages_and_keeps_failures_after_recovery(self):
        first, second = (self.task().message.id for _ in range(2))
        with FakeAppServer() as server, patch("socket.create_connection", server.create_connection):
            self.store.bind_role_app_server(self.conn, "worker", server.endpoint, "worker-thread")
            self.conn.execute("UPDATE wake_requests SET due='2000'")
            self.conn.commit()
            with patch("tmux_team.store.submit_app_server_wake", side_effect=PermissionError("socket denied")):
                self.operator.deliver_wake(self.conn, first)
            self.conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (first,))
            self.conn.commit()
            self.operator.deliver_wake(self.conn, first)
            with patch("tmux_team.store.submit_app_server_wake", side_effect=TimeoutError("response lost")):
                self.operator.deliver_wake(self.conn, second)
            self.conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (second,))
            self.conn.commit()
            self.operator.retry_wakes(self.conn, "worker")

        for _ in range(2):
            self.store.claim_next(self.conn, "worker", 60)
        for message_id, failures in (
            (first, ["binding_missing", "transport_permission_denied", None]),
            (second, ["binding_missing", "timeout", None]),
        ):
            self.cli("worker", "inbox", "ack", message_id)
            self.cli(
                "worker",
                "inbox",
                "complete",
                message_id,
                "--summary",
                "verified",
                "--reply-to-sender",
                "--reply-no-notify",
            )
            trace = json.loads(self.cli("orchestrator", "trace", message_id, "--json"))
            attempts = trace["wake_attempts"]
            self.assertEqual([a["failure_code"] for a in attempts], failures)
            self.assertEqual([a["attempt"] for a in attempts], list(range(1, len(failures) + 1)))
            self.assertTrue(all(a["started_at"] <= a["finished_at"] for a in attempts))
            self.assertEqual(attempts[-1]["outcome"], "submitted")
            self.assertIsNone(trace["wake_request"]["last_error"])
            self.assertEqual(
                [event["type"] for event in trace["events"]],
                ["message.created", "message.claimed", "message.acknowledged", "message.completed"],
            )
            self.assertIn(trace["completion"]["reply_id"], self.cli("worker", "trace", message_id))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM notifications WHERE failure_code='timeout'").fetchone()[0], 1
        )
        self.assertIn("not authorized", self.cli("peer", "trace", first, ok=False))
        self.assertIn("Unknown message", self.cli("operator", "trace", "missing", ok=False))

    def test_late_attempt_finishes_under_its_own_number(self):
        with FakeAppServer() as server, patch("socket.create_connection", server.create_connection):
            self.store.bind_role_app_server(self.conn, "worker", server.endpoint, "worker-thread")

            def late_timeout(**kwargs):
                with closing(self.store.connect()) as db:
                    db.execute("UPDATE wake_requests SET due='2000'")
                    db.commit()
                    with patch("tmux_team.store.submit_app_server_wake", submit_app_server_wake):
                        self.operator.retry_wakes(db, "worker")
                raise TimeoutError("first attempt timed out")

            with patch("tmux_team.store.submit_app_server_wake", side_effect=late_timeout):
                message_id = self.task().message.id
        trace = json.loads(self.cli("worker", "trace", message_id, "--json"))
        first, second = trace["wake_attempts"]
        self.assertEqual(
            (first["attempt"], first["failure_code"], second["attempt"], second["outcome"]),
            (1, "timeout", 2, "submitted"),
        )
        self.assertGreaterEqual(first["finished_at"], second["finished_at"])
        self.assertIsNone(trace["wake_request"]["due"])
        self.assertIsNone(trace["wake_request"]["last_error"])

    def test_legacy_trace_is_read_only_and_migration_preserves_unknown_history(self):
        message_id = self.task().message.id
        self.conn.execute("UPDATE notifications SET message_id=NULL")
        self.conn.execute("DROP INDEX idx_notification_attempt")
        for field in ("attempt", "started_at", "failure_code"):
            self.conn.execute(f"ALTER TABLE notifications DROP COLUMN {field}")
        self.conn.execute("PRAGMA user_version=11")
        self.conn.commit()
        version = self.conn.execute("PRAGMA data_version").fetchone()[0]
        legacy = json.loads(self.cli("worker", "trace", message_id, "--json"))
        self.assertEqual(legacy["wake_attempts"], [])
        self.assertEqual(legacy["untraced_attempts"], 1)
        self.assertIn("1 earlier attempt", self.cli("worker", "trace", message_id))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 11)
        self.assertEqual(self.conn.execute("PRAGMA data_version").fetchone()[0], version)
        with closing(self.store.connect()) as db:
            db.execute("UPDATE wake_requests SET due='2000'")
            db.commit()
            self.operator.retry_wakes(db, "worker")
        upgraded = json.loads(self.cli("worker", "trace", message_id, "--json"))
        self.assertEqual(upgraded["untraced_attempts"], 1)
        self.assertEqual([a["attempt"] for a in upgraded["wake_attempts"]], [2])
        quiet = self.task(wake=False).message.id
        self.assertIn("No recorded attempts", self.cli("worker", "trace", quiet))
        empty = self.root / "uninitialized"
        self.assertIn(
            "No runtime database", self.cli("operator", "--runtime-dir", str(empty), "trace", quiet, ok=False)
        )
        self.assertFalse(empty.exists())

    def test_lost_response_after_provider_accepts_can_ring_twice_for_one_task(self):
        def lose_response(**arguments):
            submit_app_server_wake(**arguments)
            raise TimeoutError("lost acknowledgement")

        with FakeAppServer() as server, patch("socket.create_connection", server.create_connection):
            self.store.bind_role_app_server(self.conn, "worker", server.endpoint, "worker-thread")
            with patch("tmux_team.store.submit_app_server_wake", side_effect=lose_response):
                task = self.task()
            self.assertFalse(task.notification.ok)
            self.assertIn("lost acknowledgement", task.notification.details)
            self.conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (task.message.id,))
            self.conn.commit()
            self.operator.retry_wakes(self.conn, "worker")
        self.assertEqual(server.methods.count("thread/queue/add"), 2)
        self.assertEqual(self.store.claim_next(self.conn, "worker", 60)["id"], task.message.id)
        self.assertIsNone(self.store.claim_next(self.conn, "worker", 60))

    def test_reporting_lines_and_atomic_broadcast_preflight(self):
        send = ("--summary", "test", "--body", "text", "--no-notify")
        self.cli("worker", "send", "--to", "peer", *send)
        self.cli("peer", "send", "--to", "reviewer", *send)
        self.cli("reviewer", "inbox", "next")
        message_id = self.conn.execute("SELECT id FROM messages WHERE recipient='reviewer'").fetchone()[0]
        self.assertIn(
            "reply:",
            self.cli(
                "reviewer", "inbox", "complete", message_id, "--summary", "ok", "--reply-to-sender", "--reply-no-notify"
            ),
        )
        self.cli("reviewer", "send", "--to", "peer", *send, ok=False)

        def count():
            return self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

        before = count()
        for mode in ([], ["--notice"]):
            self.cli("peer", "broadcast", "--only", "worker,orchestrator", *mode, *send, ok=False)

        def hook(_self, store, conn, event, data, **kwargs):
            if event == "message.before_create" and data["message"]["recipient"] == "reviewer":
                data["message"]["recipient"] = "orchestrator"
            return HookResult(data)

        with patch("tmux_team.extensions.runner.HookRunner.run", hook):
            self.cli("peer", "broadcast", "--only", "worker,reviewer", *send, ok=False)
        self.assertEqual(count(), before)
        with patch.dict(os.environ, {"TMUX_TEAM_ROLE": ""}), self.assertRaises(PermissionError):
            call_tool(
                self.store, self.conn, "team_send", {"from": "operator", "to": "peer", "summary": "x", "wake": False}
            )
        with patch.dict(os.environ, {"TMUX_TEAM_ROLE": "peer"}), self.assertRaises(PermissionError):
            call_tool(
                self.store, self.conn, "team_send", {"from": "operator", "to": "peer", "summary": "x", "wake": False}
            )
        self.config.write_text(self.config.read_text() + '\n[roles.worker.policy]\nreports_to="peer"\n')
        with self.assertRaises(ConfigError):
            load_config(self.config)

    def test_review_revision_and_identity_across_cli_and_mcp(self):
        a, b, c, d = "a" * 40, "b" * 40, "c" * 64, "d" * 64
        with patch.dict(os.environ, {"TMUX_TEAM_ROLE": "orchestrator"}):
            task = call_tool(
                self.store,
                self.conn,
                "team_send",
                {
                    "to": "worker",
                    "summary": "fix",
                    "reviewer": "reviewer",
                    "criterion": "target test passes",
                    "wake": False,
                },
            )["message"]["id"]
        self.assertIn("target test passes", self.cli("worker", "inbox", "next"))

        def submit(candidate):
            return json.loads(self.cli("worker", "review", "submit", task, "--candidate", candidate))

        review = submit(a)
        self.assertEqual(submit(a), review)

        def decide(actor, candidate, verdict="accept", **optional):
            with patch.dict(os.environ, {"TMUX_TEAM_ROLE": actor}):
                return call_tool(
                    self.store,
                    self.conn,
                    "team_review",
                    {
                        "action": "decide",
                        "task_id": task,
                        "candidate": candidate,
                        "verdict": verdict,
                        "evidence": "test output",
                        **optional,
                    },
                )

        with self.assertRaises(PermissionError):
            decide("worker", a)
        self.cli("worker", "inbox", "complete", task, "--summary", "no evidence", ok=False)
        decide("reviewer", a, "changes")
        submit(b)
        with self.assertRaisesRegex(ValueError, "current candidate"):
            decide("reviewer", a)
        accepted = decide("reviewer", b)
        self.assertEqual(decide("reviewer", b), accepted)
        pending = submit(c)
        self.conn.execute("UPDATE messages SET state='completed' WHERE id=?", (pending["review_message"],))
        self.conn.commit()
        self.assertIn("review_missing", self.cli("operator", "watchdog"))
        submit(d)
        self.cli("worker", "inbox", "complete", task, "--summary", "old approval", ok=False)
        self.conn.execute("UPDATE submissions SET due='2000' WHERE candidate=?", (d,))
        self.conn.commit()
        self.assertIn("review_overdue", self.cli("operator", "watchdog"))
        with self.assertRaises(ValueError):
            decide("operator", d)
        decide("reviewer", d, "changes", evidence="collector found a mismatch")
        decide("operator", d, reason="manually replayed the target test")
        self.cli("worker", "inbox", "complete", task, "--summary", "verified", "--reply-to-sender", "--reply-no-notify")
        with self.assertRaisesRegex(ValueError, "already has a different decision"):
            decide("operator", d, "changes", reason="late override")
        request = json.loads(self.cli("reviewer", "review", "show", task))
        self.assertEqual([s["verdict"] for s in request["submissions"]], ["changes", "accept", "superseded", "accept"])
        self.assertEqual(
            [(entry["actor"], entry["evidence"]) for entry in request["decisions"][-2:]],
            [("reviewer", "collector found a mismatch"), ("operator", "test output")],
        )
        self.assertEqual(request["submissions"][-1]["decided_by"], "operator")
        self.assertTrue(request["submissions"][-1]["override_reason"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM stable_commits").fetchone()[0], 0)
