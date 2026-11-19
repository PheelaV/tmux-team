from __future__ import annotations

import subprocess
import tempfile
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from tmux_team.app_server import AppServerClient
from tmux_team.bootstrap import BootstrapError, RoleLaunchOptions, coordination_roots, role_shell_command
from tmux_team.cli import main
from tmux_team.codex_monitor import PermissionMonitor
from tmux_team.codex_trust import apply_project_trust, matching_projects
from tmux_team.config import RoleConfig, TeamConfig
from tmux_team.dashboard import collect_dashboard_snapshot
from tmux_team.lifecycle import merge_role_launch_options, role_launch_options_from_capabilities
from tmux_team.store import Store


class CodexPermissionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_native_trust_respects_canonical_root_explicit_denials_and_linked_checkouts(self):
        work = self.root / "work"
        project = work / "project"
        project.mkdir(parents=True)
        outside = self.root / "work-other"
        outside.mkdir()
        (work / "alias").symlink_to(outside, target_is_directory=True)
        subprocess.run(["git", "init", "-q", str(outside)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(outside),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "base",
            ],
            check=True,
        )
        linked = work / "linked"
        subprocess.run(["git", "-C", str(outside), "worktree", "add", "--quiet", "--detach", str(linked)], check=True)
        with patch("tmux_team.codex_trust.operator_policy", return_value={"trusted_roots": [str(work)]}):
            paths = matching_projects([project, linked, outside, work / "alias"], "trusted_roots")
            self.assertCountEqual(paths, [project, linked])
            client = Mock()
            user = {"name": {"type": "user"}, "version": "v1", "config": {"projects": {}}}
            client.request.return_value = {"layers": [user]}
            apply_project_trust(client, paths)
            edits = client.request.call_args.args[1]
            self.assertEqual(edits["expectedVersion"], "v1")
            self.assertEqual([e["keyPath"] for e in edits["edits"]], [f'projects."{project}".trust_level'])
            client.reset_mock()
            user["config"]["projects"][str(work)] = {"trust_level": "untrusted"}
            apply_project_trust(client, paths)
            self.assertEqual(client.request.call_count, 1)

    def test_balanced_is_fresh_only_and_privileged_role_is_explicit(self):
        def command(role, **kw):
            return role_shell_command("codex", "unix:///test.sock", self.root, self.root / "team.toml", role, **kw)

        options = RoleLaunchOptions(balanced=True)
        worker = command("worker", role_launch_options=options)
        self.assertIn("--approve-for-me", worker)
        self.assertNotIn("--dangerously-bypass", worker)
        self.assertNotIn("--approve-for-me", command("worker", thread_id="saved", role_launch_options=options))
        privileged = command("orchestrator", role_launch_options=RoleLaunchOptions(balanced=True, yolo=True))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", privileged)
        self.assertNotIn("--approve-for-me", privileged)
        with self.assertRaises(BootstrapError):
            coordination_roots(self.root, self.root / "checkout")

    def test_pending_request_with_colliding_id_is_buffered_while_attaching(self):
        request = {"id": 1, "method": "item/commandExecution/requestApproval", "params": {"threadId": "owned"}}
        client = AppServerClient("unix:///test.sock", listen=True)
        with (
            patch.object(client, "_send_json"),
            patch.object(client, "_recv_json", side_effect=[request, {"id": 1, "result": {}}]),
        ):
            self.assertEqual(client.request("thread/resume", {"threadId": "owned"}), {})
            self.assertEqual(client.next_event(0), request)

    def test_cli_preview_preserves_receiver_policy_for_resume_and_excludes_acp(self):
        args = [
            "bootstrap",
            "--project-root",
            str(self.root),
            "--roles",
            "orchestrator,worker",
            "--dry-run",
            "--codex-permissions",
            "balanced",
            "--orchestrator-yolo",
        ]
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(args), 0)
        commands, config = output.getvalue().split("[team]", 1)
        self.assertIn("tmux_team.codex_monitor", commands)
        self.assertIn("sandbox_workspace_write.writable_roots", commands)
        roles = tomllib.loads("[team]" + config.partition("\nsession: ")[0])["roles"]
        self.assertNotIn("codex_yolo", roles["worker"])
        self.assertTrue(roles["orchestrator"]["codex_yolo"])
        saved = {r: role_launch_options_from_capabilities(caps) for r, caps in roles.items()}
        merged = merge_role_launch_options(saved, {"worker": RoleLaunchOptions(model="example-model")})
        self.assertTrue(all(o.balanced for o in merged.values()))
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(main([*args, "--agent-runtime", "acp"]), 2)
            self.assertIn("native Codex runtime", error.getvalue())

    def test_permissions_and_human_only_checkpoints_never_receive_a_positive_grant(self):
        monitor = self.monitor()
        client = Mock()
        params = {"threadId": "owned", "turnId": "turn", "itemId": "item"}
        with patch("tmux_team.codex_monitor.TeamService.deliver_wake"):
            monitor.handle(client, {"method": "item/permissions/requestApproval", "id": 7, "params": params})
            client.reply.assert_called_once_with(7, {"permissions": {}, "scope": "turn"})
            client.reset_mock()
            monitor.handle(
                client,
                {
                    "method": "item/commandExecution/requestApproval",
                    "id": 8,
                    "params": {**params, "kind": "humanCommand", "itemId": "checkpoint"},
                },
            )
            client.reply.assert_not_called()

    def test_paused_or_rebound_worker_is_only_audited(self):
        monitor = self.monitor()
        client = Mock()
        message = {
            "method": "item/commandExecution/requestApproval",
            "id": 7,
            "params": {"threadId": "owned", "turnId": "turn", "itemId": "item"},
        }
        monitor.store.set_role_state(monitor.conn, "worker", "paused", actor="operator")
        monitor.handle(client, message)
        monitor.store.set_role_state(monitor.conn, "worker", "active", actor="operator")
        monitor.store.bind_role_app_server(monitor.conn, "worker", "unix:///test.sock", "replacement")
        monitor.handle(client, message)
        client.reply.assert_not_called()
        self.assertEqual(monitor.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    def monitor(self, observe_only=()):
        roles = {role: RoleConfig(role) for role in ("worker", "orchestrator")}
        store = Store(TeamConfig("team", self.root, roles))
        conn = store.connect()
        store.bind_role_app_server(conn, "worker", "unix:///test.sock", "owned")
        self.addCleanup(conn.close)
        return PermissionMonitor(store, conn, {"owned": "worker"}, observe_only)

    def test_observed_settings_follow_thread_and_observer_cannot_answer_approvals(self):
        monitor = self.monitor(observe_only={"owned"})
        client = Mock()

        def settings():
            snapshot = collect_dashboard_snapshot(
                monitor.store, monitor.conn, role_filter="worker", include_pane_preview=False
            )
            return tuple(snapshot.roles[0][key] for key in ("model", "effort", "fast"))

        self.assertEqual(settings(), ("unknown", "unknown", "unknown"))
        monitor.observe_settings("owned", {"model": "initial", "reasoningEffort": "high", "serviceTier": "priority"})
        self.assertEqual(settings(), ("initial", "high", "on"))
        update = {
            "method": "thread/settings/updated",
            "params": {"threadId": "owned", "threadSettings": {"effort": "medium", "serviceTier": None}},
        }
        monitor.handle(client, update)
        monitor.handle(client, update)
        self.assertEqual(settings(), ("initial", "medium", "off"))
        self.assertEqual(
            monitor.conn.execute("SELECT count(*) FROM events WHERE type='codex.settings_observed'").fetchone()[0], 2
        )
        monitor.handle(
            client, {"method": "item/commandExecution/requestApproval", "id": 1, "params": {"threadId": "owned"}}
        )
        client.reply.assert_not_called()
        self.assertFalse(monitor.can_unblock("owned"))
        self.assertEqual(monitor.conn.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        monitor.store.bind_role_app_server(monitor.conn, "worker", "unix:///test.sock", "replacement")
        self.assertEqual(settings(), ("unknown", "unknown", "unknown"))

    def test_request_replay_is_declined_logged_and_escalated_once_without_tool_arguments(self):
        monitor = self.monitor()
        client = Mock()
        params = {"threadId": "owned", "turnId": "turn", "itemId": "item", "command": "PRIVATE_INPUT"}
        request = {"method": "item/commandExecution/requestApproval", "id": 1, "params": params}
        with patch("tmux_team.codex_monitor.TeamService.deliver_wake") as wake:
            monitor.handle(client, {**request, "params": {**params, "threadId": "foreign"}})
            client.reply.assert_not_called()
            monitor.handle(client, request)
            monitor.handle(client, request)
            client.reply.assert_called_with(1, {"decision": "decline"})
            monitor.handle(
                client, {"method": "serverRequest/resolved", "params": {"threadId": "owned", "requestId": 1}}
            )
            monitor.handle(
                client,
                {
                    "method": "item/autoApprovalReview/completed",
                    "params": {
                        **params,
                        "reviewId": "review",
                        "review": {"riskLevel": "high", "status": "denied", "rationale": "PRIVATE_INPUT"},
                    },
                },
            )
            monitor.handle(
                client,
                {
                    "method": "hook/completed",
                    "params": {
                        **params,
                        "run": {
                            "id": "hook",
                            "eventName": "permissionRequest",
                            "status": "blocked",
                            "entries": ["PRIVATE_INPUT"],
                        },
                    },
                },
            )
            wake.assert_called_once()
        receipts = monitor.conn.execute("SELECT type FROM events WHERE type GLOB 'codex.*' ORDER BY id").fetchall()
        self.assertEqual(
            [row[0] for row in receipts],
            [
                "codex.approval_requested",
                "codex.decline_sent",
                "codex.request_resolved",
                "codex.review_completed",
                "codex.hook_completed",
            ],
        )
        message = monitor.conn.execute("SELECT * FROM messages").fetchone()
        self.assertEqual(message["recipient"], "orchestrator")
        self.assertNotIn("PRIVATE_INPUT", monitor.store.events_path.read_text())
        self.assertNotIn("PRIVATE_INPUT", Path(message["body_path"]).read_text())

    def test_persistent_wait_rechecks_turn_before_sending_recovery(self):
        monitor = self.monitor()
        client = Mock()
        client.request.return_value = {"data": [{"id": "new", "status": "inProgress"}]}
        status = {"type": "active", "activeFlags": ["waitingOnUserInput"]}
        client.read_thread.return_value = {"status": status}
        monitor.waiting["owned"] = (time.monotonic() - 200, "old")
        monitor.check_waits(client)
        client.queue_message.assert_not_called()
        monitor.waiting["owned"] = (time.monotonic() - 200, "new")
        client.queue_message.return_value.submission_id = "queued-recovery"
        client.find_queued_submission.return_value = None
        with patch("tmux_team.codex_monitor.TeamService.deliver_wake"):
            monitor.check_waits(client)
        client.queue_message.assert_called_once()
        client.request.assert_called_with("turn/interrupt", {"threadId": "owned", "turnId": "new"})
        self.assertFalse(monitor.waiting)
        recovered = PermissionMonitor(monitor.store, monitor.conn, monitor.threads)
        client.read_thread.return_value = {"status": {"type": "idle"}}
        client.request.return_value = {"turn": {"id": "replacement"}}
        recovered.dispatch_recoveries(client, {"owned"})
        client.request.assert_called_with(
            "thread/queue/start", {"threadId": "owned", "queuedSubmissionId": "queued-recovery"}
        )
        self.assertFalse(PermissionMonitor(monitor.store, monitor.conn, monitor.threads).recoveries)
