import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_app_server_delivery import FakeAppServer
from tmux_team.config import load_config
from tmux_team.dashboard import collect_dashboard_snapshot
from tmux_team.service import TeamService
from tmux_team.store import Store


class NativeDeliveryTests(unittest.TestCase):
    def test_native_control_plane_handles_delivery_and_reports_unpicked_work_without_watchdog(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as server:
            root = Path(temp)
            endpoint = f"unix://{root}/codex.sock"
            server.bind(str(root / "codex.sock"))
            server.listen()
            server.settimeout(0.2)
            stopped = threading.Event()
            fake = FakeAppServer()

            def serve():
                while not stopped.is_set():
                    try:
                        sock, _ = server.accept()
                    except TimeoutError:
                        continue
                    fake._handle(sock)

            server_thread = threading.Thread(target=serve, daemon=True)
            server_thread.start()
            config = root / "team.toml"
            config.write_text(
                '[team]\nruntime_dir="runtime"\nsupervision="off"\n'
                '[roles.orchestrator]\nnotify_method="app-server-turn"\n'
                '[roles.worker]\nnotify_method="app-server-turn"\n'
            )
            store = Store(load_config(config))
            with closing(store.connect()) as conn:
                for role in ("worker", "orchestrator"):
                    store.bind_role_app_server(conn, role, endpoint, role)
                service = TeamService(store)
                # A pending wake from an earlier installation must survive adoption.
                with patch("tmux_team.store.submit_app_server_wake", side_effect=PermissionError("sender denied")):
                    legacy = service.send_message(
                        conn,
                        sender="orchestrator",
                        recipient="worker",
                        priority="normal",
                        summary="Pending before upgrade",
                        body="Finish the original handoff",
                    )
                    self.assertFalse(legacy.notification.ok)
                with conn:
                    conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (legacy.message.id,))
                proc = subprocess.Popen([sys.executable, "-m", "tmux_team.codex_monitor", str(config), endpoint])

                def wait(query, params=()):
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        self.assertIsNone(proc.poll(), "control-plane process exited")
                        row = conn.execute(query, params).fetchone()
                        if row and row[0]:
                            return row[0]
                        time.sleep(0.05)
                    self.fail(f"Delivery timed out: {query}")

                def send(summary):
                    result = service.send_message(
                        conn,
                        sender="orchestrator",
                        recipient="worker",
                        priority="normal",
                        summary=summary,
                        body="Verify the candidate",
                    )
                    self.assertEqual(result.notification.method, "control-plane-queue")
                    return result.message.id

                try:
                    wait("SELECT heartbeat FROM native_delivery")
                    wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (legacy.message.id,))
                    self.assertEqual(service.claim_next(conn, "worker", 60)["id"], legacy.message.id)
                    with patch(
                        "tmux_team.store.submit_app_server_wake", side_effect=AssertionError("sender used socket")
                    ):
                        picked = send("Normal pickup")
                        wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (picked,))
                        self.assertEqual(service.claim_next(conn, "worker", 60)["id"], picked)
                        ignored = send("No pickup")
                        wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (ignored,))
                        # Advance just this receipt beyond its pickup deadline.
                        with conn:
                            conn.execute("UPDATE wake_requests SET last_attempt='2000' WHERE message_id=?", (ignored,))
                        feedback = wait("SELECT feedback_id FROM wake_requests WHERE message_id=?", (ignored,))
                        wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (feedback,))
                        claimed = service.claim_next(conn, "orchestrator", 60)
                        self.assertEqual((claimed["id"], claimed["related_to"]), (feedback, ignored))
                        self.assertEqual(service.claim_next(conn, "worker", 60)["id"], ignored)

                        store.bind_role_app_server(conn, "worker", f"unix://{root}/absent.sock", "worker")
                        failed = send("Unreachable recipient")
                        notice = wait("SELECT feedback_id FROM wake_requests WHERE message_id=?", (failed,))
                        wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (notice,))
                        claimed = service.claim_next(conn, "orchestrator", 60)
                        self.assertEqual((claimed["id"], claimed["related_to"]), (notice, failed))
                        self.assertIn(failed, store.read_message_body(conn, claimed))
                        self.assertEqual(
                            conn.execute("SELECT count(*) FROM messages WHERE related_to=?", (failed,)).fetchone()[0], 1
                        )
                        self.assertEqual(conn.execute("SELECT count(*) FROM watchdog_runners").fetchone()[0], 0)
                        self.assertIsNone(
                            conn.execute(
                                "SELECT feedback_id FROM wake_requests WHERE message_id=?", (picked,)
                            ).fetchone()[0]
                        )

                        store.bind_role_app_server(conn, "worker", endpoint, "worker")
                        with conn:
                            conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (failed,))
                        wait("SELECT id FROM notifications WHERE message_id=? AND state='submitted'", (failed,))
                        snapshot = collect_dashboard_snapshot(store, conn, include_pane_preview=False)
                        self.assertFalse(any("notify_failed" in alert.text for alert in snapshot.alerts))
                        self.assertTrue(any("Recovered" in alert.text for alert in snapshot.alert_history))
                finally:
                    proc.terminate()
                    proc.wait(timeout=5)
                    stopped.set()
                    server_thread.join(timeout=2)
