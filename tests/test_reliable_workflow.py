from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from test_acp_tui import FakeControlSocket
from test_app_server_delivery import FakeAppServer
from tmux_team.app_server import submit_app_server_wake
from tmux_team.checkpoints import deliver_checkpoints
from tmux_team.cli import main, sleep_watchdog_interval
from tmux_team.config import ConfigError, load_config
from tmux_team.dispatcher import bind_dispatcher, deliver_notice, dispatcher_target, retry_dispatches
from tmux_team.extensions.runner import HookResult
from tmux_team.mcp_server import call_tool
from tmux_team.native_delivery import report_unpicked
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

    def test_dispatcher_handoff_from_milestone_to_native_queue(self):
        thread = str(uuid4())
        with FakeAppServer() as server, patch("socket.create_connection", side_effect=server.create_connection):
            server.thread_metadata[thread] = {"status": {"type": "idle"}}
            self.cli("worker", "operator", "bind-dispatcher", thread, "--endpoint", server.endpoint, ok=False)
            self.cli("operator", "operator", "bind-dispatcher", thread, "--endpoint", server.endpoint)
            for scope, kind in [("--team", "result"), ("--role", "completion")]:
                subject = [scope] if scope == "--team" else [scope, "worker"]
                self.cli("orchestrator", "milestone", "add", *subject, "--kind", kind, "--summary", "Worker finished")
            self.assertNotIn("thread/queue/add", server.methods)
            result = self.cli(
                "orchestrator",
                "milestone",
                "add",
                "--subject-role",
                "worker",
                "--kind",
                "blocker",
                "--summary",
                "Which destination?",
                "--ref",
                "decision.md",
            )
            self.assertIn("dispatcher: queued", result)
            wake = server.queue_params
            self.assertEqual(wake["threadId"], thread)
            self.assertIn("decision.md", wake["input"][0]["text"])
            self.assertIn("for the same scope, relay that answer with its reference", wake["input"][0]["text"])
            notice_id = wake["clientUserMessageId"]
            self.assertIn(f"--to orchestrator --correlation-key {notice_id}", wake["input"][0]["text"])
            self.assertIn(notice_id, self.cli("operator", "operator", "show"))
            self.assertIn(notice_id, self.store.milestones_path.read_text())
            self.cli("operator", "operator", "retry-dispatch", notice_id)
            self.assertEqual(server.methods.count("thread/queue/add"), 1)
            self.cli("orchestrator", "milestone", "add", "--team", "--kind", "completion", "--summary", "Team finished")
            self.assertEqual(server.methods.count("thread/queue/add"), 2)
            self.store.bind_role_app_server(self.conn, "orchestrator", server.endpoint, "supervisor-thread")
            self.cli(
                "operator",
                "send",
                "--from",
                "operator",
                "--to",
                "orchestrator",
                "--correlation-key",
                notice_id,
                "--summary",
                "Destination selected",
                "--body",
                "Use staging",
                "--notify-method",
                "app-server-turn",
            )
            self.assertEqual(server.queue_params["threadId"], "supervisor-thread")
            answer = self.store.claim_next(self.conn, "orchestrator", 60)
            self.assertEqual(answer["correlation_key"], notice_id)

    def test_watchdog_retries_denied_handoff_and_leaves_unbound_history(self):
        thread = str(uuid4())
        add = ("milestone", "add", "--team", "--kind", "decision", "--summary", "Select a candidate")
        self.assertIn("dispatcher: unbound", self.cli("orchestrator", *add))
        historical = self.conn.execute("SELECT id FROM dispatch_notices").fetchone()[0]
        with FakeAppServer() as server:
            server.thread_metadata[thread] = {}
            bind_dispatcher(self.conn, (thread, server.endpoint))
            with patch("socket.create_connection", side_effect=PermissionError("socket denied")):
                self.assertIn("dispatcher: pending", self.cli("orchestrator", *add))
            self.assertIn("1 pending", self.cli("operator", "status", "--verbose"))
            with patch("socket.create_connection", side_effect=server.create_connection):
                tick = ("watchdog", "run", "--once", "--name", "test", "--delivery", "app-server-turn")
                self.cli("operator", *tick, "--role", "worker")
                self.cli("operator", *tick)
                self.cli("operator", *tick)
                self.assertEqual(server.methods.count("thread/queue/add"), 1)
                self.assertIn("1 unbound", self.cli("operator", "dashboard", "--once", "--no-pane-preview"))
                self.cli("operator", "operator", "retry-dispatch", historical)
                self.assertEqual(server.methods.count("thread/queue/add"), 2)

    def test_lost_dispatch_receipt_is_reconciled_without_replaying_the_question(self):
        thread = str(uuid4())
        bind_dispatcher(self.conn, (thread, "ws://localhost:1"))
        with patch("tmux_team.dispatcher.AppServerClient") as app:
            client = app.return_value.__enter__.return_value
            client.queue_message.side_effect = ConnectionResetError("lost response")
            self.assertIn(
                "dispatcher: uncertain",
                self.cli(
                    "orchestrator", "milestone", "add", "--team", "--kind", "blocker", "--summary", "Review required"
                ),
            )
            notice_id = self.conn.execute("SELECT id FROM dispatch_notices").fetchone()[0]
            client.find_queued_submission.return_value = None
            client.request.return_value = {"data": []}
            self.assertIn("uncertain", deliver_notice(self.conn, notice_id))
            client.request.return_value = {
                "data": [{"id": "turn-id", "items": [{"type": "userMessage", "clientId": notice_id}]}]
            }
            self.assertIn("queued", deliver_notice(self.conn, notice_id))
            self.assertEqual(client.queue_message.call_count, 1)
            self.assertIn("turn-id", self.cli("operator", "operator", "show"))

    def test_native_bootstrap_uses_invoking_account_and_leaves_dry_run_unbound(self):
        thread = str(uuid4())
        with patch.dict(os.environ, {"CODEX_THREAD_ID": thread, "CODEX_HOME": str(self.root), "TMUX_TEAM_ROLE": ""}):
            out = self.cli(
                "operator", "bootstrap", "--project-root", str(self.root), "--dry-run", "--roles", "orchestrator"
            )
            self.assertIn(f"dispatcher: {thread} (dry run)", out)
            self.assertEqual(
                dispatcher_target(thread)[1], f"unix://{self.root}/app-server-control/app-server-control.sock"
            )
            with patch.dict(os.environ, {"TMUX_TEAM_ROLE": "worker"}):
                self.assertIn(
                    "dispatcher: unbound (dry run)",
                    self.cli("operator", "bootstrap", "--project-root", str(self.root), "--dry-run"),
                )
        self.assertFalse(self.conn.execute("SELECT * FROM dispatcher").fetchall())

    def test_team_runner_repairs_permission_denials_between_supervision_ticks(self):
        thread = str(uuid4())
        with FakeAppServer() as server:
            server.thread_metadata[thread] = {}
            bind_dispatcher(self.conn, (thread, server.endpoint))
            self.store.bind_role_app_server(self.conn, "worker", server.endpoint, "worker-thread")
            with patch("socket.create_connection", side_effect=PermissionError("socket denied")):
                task = self.task().message.id
                self.cli(
                    "orchestrator", "milestone", "add", "--team", "--kind", "decision", "--summary", "Select target"
                )
            self.conn.execute("UPDATE wake_requests SET due='2000'")
            self.conn.execute("UPDATE dispatch_notices SET retry_at=0")
            self.conn.commit()
            for name, scope, method in [
                ("local", "worker", "app-server-turn"),
                ("report", None, "report-only"),
                ("team", None, "app-server-turn"),
            ]:
                self.store.upsert_watchdog_runner(
                    self.conn, name=name, state="running", interval_seconds=60, scope_role=scope, delivery_method=method
                )
                with (
                    patch("socket.create_connection", side_effect=server.create_connection),
                    patch("tmux_team.cli.time.sleep"),
                    patch("tmux_team.cli.time.monotonic", side_effect=[0, 0, 0, 6, 6, 60]),
                ):
                    self.assertTrue(
                        sleep_watchdog_interval(
                            self.store, self.conn, name=name, interval_seconds=60, service=self.operator
                        )
                    )
                self.assertEqual(server.methods.count("thread/queue/add"), 2 if name == "team" else 0)
            trace = json.loads(self.cli("worker", "trace", task, "--json"))
            self.assertEqual([a["failure_code"] for a in trace["wake_attempts"]], ["transport_permission_denied", None])
            self.assertEqual(retry_dispatches(self.conn, between_ticks=True), [])

    def test_racing_dispatchers_submit_once(self):
        thread = str(uuid4())
        with FakeAppServer() as server:
            server.thread_metadata[thread] = {}
            bind_dispatcher(self.conn, (thread, server.endpoint))
            milestone = self.store.record_milestone(
                self.conn, actor="operator", role=None, summary="Select target", body="", kind="decision"
            )

            def race(_):
                with closing(self.store.connect()) as conn:
                    return deliver_notice(conn, milestone["dispatch_notice"])

            with patch("socket.create_connection", side_effect=server.create_connection), ThreadPoolExecutor(2) as pool:
                list(pool.map(race, range(2)))
            self.assertEqual(server.methods.count("thread/queue/add"), 1)

    def test_checkpoint_wakes_owner_between_scans_then_escalates_once_despite_ack(self):
        now = datetime.now(UTC).replace(microsecond=0)
        self.store.start_obligation(
            self.conn,
            role="worker",
            summary="Check the job",
            goal=None,
            created_by="worker",
            next_update_at=now.isoformat(),
        )
        team = self.store.upsert_watchdog_runner(
            self.conn, name="team", state="running", interval_seconds=300, delivery_method="app-server-turn"
        )
        with FakeAppServer() as server, patch("socket.create_connection", side_effect=server.create_connection):
            for role in ("worker", "orchestrator"):
                self.store.bind_role_app_server(self.conn, role, server.endpoint, f"{role}-thread")
            with (
                patch("tmux_team.cli.time.sleep"),
                patch("tmux_team.cli.time.monotonic", side_effect=[0, 0, 0, 5, 5, 300]),
            ):
                sleep_watchdog_interval(self.store, self.conn, name="team", interval_seconds=300, service=self.operator)
            self.assertEqual(server.queue_params["threadId"], "worker-thread")
            reminder = self.store.claim_next(self.conn, "worker", 60)
            self.store.ack_message(self.conn, "worker", reminder["id"])
            sent = datetime.fromisoformat(reminder["created_at"])
            with closing(self.store.connect()) as reopened:
                deliver_checkpoints(self.operator, reopened, team, sent + timedelta(seconds=299), 0)
                self.assertEqual(server.methods.count("thread/queue/add"), 1)
                deliver_checkpoints(self.operator, reopened, team, sent + timedelta(seconds=300), 0)
                deliver_checkpoints(self.operator, reopened, team, sent + timedelta(seconds=600), 0)
            self.assertEqual(server.queue_params["threadId"], "orchestrator-thread")
            self.assertEqual(server.methods.count("thread/queue/add"), 2)

    def test_checkpoint_race_scope_grace_and_superseded_transport_retry(self):
        now = datetime.now(UTC).replace(microsecond=0)
        obligation = self.store.start_obligation(
            self.conn, role="worker", created_by="worker", summary="Observe", goal=None, next_update_at=now.isoformat()
        )["id"]

        def runner(name, scope=None, method="app-server-turn", state="running"):
            return self.store.upsert_watchdog_runner(
                self.conn, name=name, state=state, interval_seconds=300, scope_role=scope, delivery_method=method
            )

        for row in (runner("peer", "peer"), runner("report", method="report-only"), runner("paused", state="paused")):
            deliver_checkpoints(self.operator, self.conn, row, now, 0)
        rows = (runner("worker", "worker"), runner("team"))
        deliver_checkpoints(self.operator, self.conn, rows[0], now, 5)
        self.assertIsNone(self.conn.execute("SELECT id FROM messages").fetchone())

        def race(row):
            with closing(self.store.connect()) as db:
                deliver_checkpoints(self.operator, db, row, now + timedelta(seconds=5), 5)

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(race, rows))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
        future = now + timedelta(hours=1)
        self.store.update_obligation(
            self.conn,
            role="worker",
            obligation_id=obligation,
            summary="Still running",
            actor="worker",
            next_update_at=future.isoformat(),
        )
        deliver_checkpoints(self.operator, self.conn, rows[1], now + timedelta(minutes=5), 0)
        self.assertEqual(
            [tuple(r) for r in self.conn.execute("SELECT recipient,result_status FROM messages")],
            [("worker", "superseded")],
        )
        deliver_checkpoints(self.operator, self.conn, rows[1], future, 0)
        self.store.complete_obligation(
            self.conn, role="worker", obligation_id=obligation, status="done", summary="Verified"
        )
        deliver_checkpoints(self.operator, self.conn, rows[1], future + timedelta(minutes=5), 0)
        self.assertEqual(
            [tuple(r) for r in self.conn.execute("SELECT recipient,result_status FROM messages")],
            [("worker", "superseded"), ("worker", "superseded")],
        )

    def test_owner_updates_during_checkpoint_preparation(self):
        now = datetime.now(UTC).replace(microsecond=0)
        obligation = self.store.start_obligation(
            self.conn, role="worker", created_by="worker", summary="Check", goal=None, next_update_at=now.isoformat()
        )["id"]
        runner = self.store.upsert_watchdog_runner(
            self.conn, name="team", state="running", interval_seconds=300, delivery_method="app-server-turn"
        )
        prepare = self.operator.prepare_message

        def advance(*args, **kwargs):
            with closing(self.store.connect()) as owner_db:
                self.store.pause_obligation(
                    owner_db, role="worker", obligation_id=obligation, reason="Waiting for input"
                )
            return prepare(*args, **kwargs)

        with patch.object(self.operator, "prepare_message", side_effect=advance):
            deliver_checkpoints(self.operator, self.conn, runner, now, 0)
        self.assertIsNone(self.conn.execute("SELECT id FROM messages").fetchone())

    def test_denied_checkpoint_wake_retries_original_notice_after_runner_restart(self):
        self.store.start_obligation(
            self.conn,
            role="peer",
            created_by="peer",
            summary="Inspect results",
            goal=None,
            next_update_at="2000-01-01T00:00:00+00:00",
        )
        args = ("watchdog", "run", "--once", "--role", "peer", "--delivery", "app-server-turn")
        with FakeAppServer() as server:
            self.store.bind_role_app_server(self.conn, "peer", server.endpoint, "peer-thread")
            with patch("socket.create_connection", side_effect=PermissionError("socket denied")):
                self.cli("operator", *args)
            reminder = self.conn.execute("SELECT message_id FROM wake_requests").fetchone()[0]
            self.conn.execute("UPDATE wake_requests SET due='2000'")
            self.conn.commit()
            with patch("socket.create_connection", side_effect=server.create_connection):
                self.cli("operator", *args)
            self.assertEqual(server.methods.count("thread/queue/add"), 1)
            self.assertEqual(server.queue_params["threadId"], "peer-thread")
            self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM messages")], [reminder])
            trace = json.loads(self.cli("peer", "trace", reminder, "--json"))
            self.assertEqual([a["failure_code"] for a in trace["wake_attempts"]], ["transport_permission_denied", None])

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

    def test_new_urgent_finding_gets_one_update_while_prior_warning_is_open(self):
        first = self.task()
        with self.conn:
            self.conn.execute("UPDATE messages SET created_at='2000' WHERE id=?", (first.message.id,))
        args = ("watchdog", "run", "--name", "pressure", "--once", "--role", "worker", "--delivery", "app-server-turn")
        self.cli("operator", *args)
        self.cli(
            "orchestrator",
            "send",
            "--to",
            "worker",
            "--priority",
            "urgent",
            "--summary",
            "New decision",
            "--body",
            "Check now",
        )
        self.assertIn("priority=urgent", self.cli("operator", *args))
        self.assertIn("pressure_skipped", self.cli("operator", *args))
        with self.conn:
            self.conn.execute("DELETE FROM watchdog_urgent_findings")
            self.conn.execute("PRAGMA user_version=13")
        self.assertIn("pressure_skipped", self.cli("operator", *args))
        alerts = self.conn.execute("SELECT * FROM messages WHERE sender='watchdog:pressure' ORDER BY rowid").fetchall()
        self.assertEqual([row["priority"] for row in alerts], ["high", "urgent"])
        self.assertIn("New decision", self.store.read_message_body(self.conn, alerts[-1]))

    def missed_pickups(self, *originals):
        with self.conn:
            for original in originals:
                self.conn.execute("UPDATE messages SET created_at='2000' WHERE id=?", (original,))
                self.conn.execute(
                    """UPDATE wake_requests SET delivery_actor='orchestrator',last_attempt='2000',due=NULL,
                       lease=NULL,last_error=NULL WHERE message_id=?""",
                    (original,),
                )
        report_unpicked(self.store, self.conn)
        notices = {}
        for _ in originals:
            notice = self.store.claim_next(self.conn, "orchestrator", 600)
            notices[notice["related_to"]] = notice["id"]
        return notices

    def pickup_evidence(self, original, *, accepted_handoff=False):
        result = self.operator.send_message(
            self.conn,
            sender="worker",
            recipient="orchestrator",
            priority="normal",
            summary="Verified candidate",
            body="Independent replay passed",
            related_to=original,
            wake=False,
        ).message.id
        self.assertEqual(self.store.claim_next(self.conn, "orchestrator", 600)["id"], result)
        if accepted_handoff:
            self.store.ack_message(self.conn, "orchestrator", result)
        else:
            self.store.complete_message(self.conn, "orchestrator", result, "done", "Replay accepted")
        return result

    def test_reconciled_pickup_stays_in_report_and_unanswered_pickups_escalate(self):
        resolved = self.task(message_kind="completion_notice").message.id
        unanswered = self.task().message.id
        plain_done = self.task().message.id
        evidence = self.pickup_evidence(resolved)
        notices = self.missed_pickups(resolved, unanswered, plain_done)
        self.cli("orchestrator", "inbox", "ack", notices[unanswered])
        args = (
            "watchdog",
            "run",
            "--name",
            "pressure",
            "--role",
            "worker",
            "--interval",
            "1m",
            "--once",
            "--delivery",
            "app-server-turn",
        )
        self.assertNotIn("pressure: ", self.cli("operator", *args))
        complete = ("inbox", "complete", notices[resolved], "--summary", "Replay verified", "--resolved-by")
        self.cli("orchestrator", *complete, notices[resolved], ok=False)
        self.cli("orchestrator", *complete, unanswered, ok=False)
        self.cli("orchestrator", *complete, evidence)
        with patch.dict(os.environ, {"TMUX_TEAM_ROLE": "orchestrator"}):
            replay = call_tool(
                self.store,
                self.conn,
                "team_complete",
                {
                    "role": "orchestrator",
                    "message_id": notices[resolved],
                    "summary": "Replay verified",
                    "resolved_by": evidence,
                },
            )
        self.assertEqual(replay["message"]["state"], "completed")
        self.cli("orchestrator", *complete, unanswered, ok=False)
        self.cli("orchestrator", "inbox", "complete", notices[plain_done], "--summary", "Noted")
        with self.conn:
            self.conn.execute("UPDATE messages SET created_at='2000' WHERE id=?", (notices[unanswered],))
        reported = json.loads(self.cli("operator", "watchdog", "--role", "worker", "--json"))
        self.assertEqual({f["ref"] for f in reported if f["kind"] == "unclaimed_pending"}, set(notices))
        self.cli("operator", *args)
        self.cli("operator", *args)
        alerts = self.conn.execute("SELECT * FROM messages WHERE sender='watchdog:pressure'").fetchall()
        self.assertEqual(len(alerts), 1)
        body = self.store.read_message_body(self.conn, alerts[0])
        self.assertIn(unanswered, body)
        self.assertIn(plain_done, body)
        self.assertNotIn(resolved, body)
        trace = json.loads(self.cli("orchestrator", "trace", resolved, "--json"))
        dispositions = [e["details"] for e in trace["events"] if e["type"] == "delivery.pickup_reconciled"]
        self.assertEqual(dispositions, [{"notice": notices[resolved], "resolved_by": evidence}])
        self.assertIn(trace["message"]["state"], ("queued", "notified", "retrying"))

    def test_pickup_reconciled_during_watchdog_preparation_is_removed_from_group(self):
        resolved = self.task().message.id
        unanswered = self.task().message.id
        evidence = self.pickup_evidence(resolved)
        notices = self.missed_pickups(resolved, unanswered)
        with self.conn:
            self.conn.execute("UPDATE messages SET created_at='2000' WHERE message_kind='delivery_notice'")
        prepare = TeamService.prepare_message

        def reconcile(service, conn, outgoing, *args, **kwargs):
            prepared = prepare(service, conn, outgoing, *args, **kwargs)
            if outgoing.sender == "watchdog:pressure" and resolved in outgoing.body:
                self.operator.complete_message_with_optional_reply(
                    self.conn, "orchestrator", notices[resolved], "done", "Verified", resolved_by=evidence
                )
            return prepared

        with patch.object(TeamService, "prepare_message", reconcile):
            self.cli(
                "operator",
                "watchdog",
                "run",
                "--name",
                "pressure",
                "--once",
                "--role",
                "worker",
                "--delivery",
                "app-server-turn",
            )
        alerts = self.conn.execute("SELECT * FROM messages WHERE sender='watchdog:pressure'").fetchall()
        self.assertEqual(len(alerts), 1)
        body = self.store.read_message_body(self.conn, alerts[0])
        self.assertIn(unanswered, body)
        self.assertNotIn(resolved, body)

    def test_pickup_resolution_checks_evidence_and_preserves_urgent_and_failed_delivery_pressure(self):
        original = self.task().message.id
        unrelated = self.task(wake=False).message.id
        evidence = self.pickup_evidence(original, accepted_handoff=True)
        other_result = self.pickup_evidence(unrelated)
        notice = self.missed_pickups(original)[original]
        with self.conn:
            self.conn.execute("UPDATE messages SET priority='urgent' WHERE id=?", (original,))
        args = ("watchdog", "run", "--once", "--role", "worker", "--delivery", "app-server-turn")
        self.assertIn("pressure: ", self.cli("operator", *args, "--name", "urgent"))
        complete = ("inbox", "complete", notice, "--resolved-by")
        self.assertIn("another supervised task", self.cli("orchestrator", *complete, other_result, ok=False))
        self.cli("worker", *complete, evidence, ok=False)
        self.assertEqual(self.conn.execute("SELECT state FROM messages WHERE id=?", (notice,)).fetchone()[0], "claimed")
        self.cli("orchestrator", *complete, evidence)
        self.assertNotIn("pressure: ", self.cli("operator", *args, "--name", "reconciled"))
        with self.conn:
            self.conn.execute(
                "UPDATE wake_requests SET last_error='transport unavailable' WHERE message_id=?", (original,)
            )
        self.assertIn("pressure: ", self.cli("operator", *args, "--name", "unavailable"))

    def test_export_failure_returns_committed_id_and_submits_wake(self):
        with FakeAppServer() as server, patch("socket.create_connection", side_effect=server.create_connection):
            self.store.bind_role_app_server(self.conn, "worker", server.endpoint, "worker-thread")
            with patch.object(Store, "export_event", side_effect=OSError("export unavailable")):
                output = self.cli("orchestrator", "send", "--to", "worker", "--summary", "Check", "--body", "Once")
            rows = self.conn.execute(
                "SELECT m.id,w.attempts FROM messages m JOIN wake_requests w ON w.message_id=m.id"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIn(rows[0]["id"], output)
            self.assertEqual(rows[0]["attempts"], 1)
            self.assertEqual(server.methods.count("thread/queue/add"), 1)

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
