from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tmux_team.cli import main
from tmux_team.config import load_config
from tmux_team.mcp_server import call_tool
from tmux_team.message_bodies import backfill_bodies, verify_bodies
from tmux_team.service import TeamService
from tmux_team.store import Store


class MessageArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "team.toml"
        self.config.write_text('[team]\nname="archive"\nruntime_dir="runtime"\n[roles.sender]\n[roles.worker]\n')
        self.store = Store(load_config(self.config))

    def cli(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--config", str(self.config), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_live_backup_restores_independent_deliveries_and_reply_with_only_database(self) -> None:
        restored_dir = self.root / "restored"
        restored_dir.mkdir()
        text = "Handoff 🐍\r\n" * 200
        with closing(self.store.connect()) as conn:
            service = TeamService(self.store)
            for recipient in ("worker", "sender"):
                service.send_message(
                    conn,
                    sender="sender",
                    recipient=recipient,
                    priority="normal",
                    summary="review",
                    body=text,
                    wake=False,
                )
            task = service.claim_next(conn, "worker", 60)
            completion = service.complete_message_with_optional_reply(
                conn, "worker", task["id"], "done", "verified", reply_to_sender=True, reply_wake=False
            )
            with closing(sqlite3.connect(restored_dir / "team.sqlite")) as backup:
                conn.backup(backup)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM message_bodies").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM message_bodies WHERE codec='zlib'").fetchone()[0], 1)
        for path in self.store.messages_dir.iterdir():
            path.unlink()
        result = self.cli("--runtime-dir", str(restored_dir), "archive", "verify")
        self.assertEqual(result[0], 0, result)
        restored = Store(load_config(self.config, restored_dir))
        with closing(restored.connect()) as conn:
            original = conn.execute("SELECT * FROM messages WHERE id = ?", (task["id"],)).fetchone()
            self.assertEqual(original["state"], "completed")
            self.assertEqual(restored.read_message_body(conn, original), text)
            reply = conn.execute("SELECT * FROM messages WHERE id = ?", (completion.reply.message.id,)).fetchone()
            self.assertEqual(reply["related_to"], task["id"])
            received = [call_tool(restored, conn, "team_inbox_next", {"role": "sender"})["message"] for _ in range(2)]
            self.assertEqual({m["body"] for m in received}, {text, restored.read_message_body(conn, reply)})
            for message in received:
                path = Path(message["body_path"])
                self.assertEqual(path.parent, restored_dir / "messages")
                self.assertEqual(path.read_bytes(), message["body"].encode())
        self.assertEqual(list(self.store.messages_dir.iterdir()), [])

    def test_cli_archives_body_file_with_original_line_endings(self) -> None:
        body_file = self.root / "input.md"
        body = "first line\r\nsecond 🐍\r\n".encode()
        body_file.write_bytes(body)
        code, _, error = self.cli(
            "send", "--to", "worker", "--summary", "handoff", "--body-file", str(body_file), "--no-notify"
        )
        self.assertEqual(code, 0, error)
        with closing(self.store.connect()) as conn:
            message = conn.execute("SELECT * FROM messages").fetchone()
            self.assertEqual(self.store.read_message_body(conn, message).encode(), body)

    def test_legacy_backfill_reports_missing_files_then_resumes_and_detects_corruption(self) -> None:
        with closing(self.store.connect()) as conn:
            messages = [
                self.store.create_message(
                    conn, sender="sender", recipient="worker", priority="low", summary="x", body=b
                )
                for b in ("", "original")
            ]
            conn.execute("ALTER TABLE messages DROP COLUMN body_hash")
            conn.execute("DROP TABLE message_bodies")
            conn.execute("PRAGMA user_version=9")
            conn.commit()
        missing = messages[1]
        missing.body_path.unlink()
        code, out, err = self.cli("archive", "backfill")
        self.assertEqual(code, 2)
        self.assertIn("imported 1", out)
        self.assertIn(missing.id, err)
        self.assertIn(missing.id, self.cli("archive", "verify")[2])
        missing.body_path.write_bytes(b"line\r\n")
        self.assertEqual(self.cli("archive", "backfill")[:2], (0, "imported 1 message bodies\n"))
        self.assertEqual(self.cli("archive", "backfill")[:2], (0, "imported 0 message bodies\n"))
        self.assertEqual(self.cli("archive", "verify")[0], 0)
        with closing(self.store.connect()) as conn:
            row = conn.execute("SELECT * FROM messages WHERE id=?", (missing.id,)).fetchone()
            self.assertEqual(self.store.read_message_body(conn, row), "line\r\n")
            conn.execute("UPDATE message_bodies SET data=? WHERE digest=?", (b"broken", row["body_hash"]))
            conn.commit()
        code, _, error = self.cli("archive", "verify")
        self.assertEqual(code, 2)
        self.assertIn(missing.id, error)
        self.assertIn("checksum mismatch", error)

    def test_concurrent_identical_sends_share_one_body(self) -> None:
        def send(_: int) -> str:
            with closing(self.store.connect()) as conn:
                return self.store.create_message(
                    conn, sender="sender", recipient="worker", priority="normal", summary="same", body="same"
                ).id

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(send, range(12)))
        with closing(self.store.connect()) as conn:
            self.assertEqual(len(set(ids)), 12)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM message_bodies").fetchone()[0], 1)
            self.assertEqual(backfill_bodies(conn), (0, []))
            self.assertEqual(verify_bodies(conn), [])

    def test_interrupted_backfill_keeps_finished_rows_only(self) -> None:
        with closing(self.store.connect()) as conn:
            for summary in ("first", "second", "third"):
                self.store.create_message(
                    conn, sender="sender", recipient="worker", priority="normal", summary=summary, body=summary
                )
            conn.execute("UPDATE messages SET body_hash=NULL")
            conn.execute("DELETE FROM message_bodies")
            conn.commit()
            calls = 0
            read_bytes = Path.read_bytes

            def interrupted(path: Path) -> bytes:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise KeyboardInterrupt
                return read_bytes(path)

            with patch.object(Path, "read_bytes", interrupted), self.assertRaises(KeyboardInterrupt):
                backfill_bodies(conn)
        with closing(self.store.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(body_hash) FROM messages").fetchone()[0], 1)
            self.assertEqual(backfill_bodies(conn), (2, []))
            self.assertEqual(verify_bodies(conn), [])
