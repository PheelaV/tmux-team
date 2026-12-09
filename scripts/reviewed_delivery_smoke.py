"""Exercise a reviewed fix, wake recovery, tmux sleep/resume and database restore."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from bootstrap_layout_smoke import install_test_skill, write_fake_codex, write_tmux_wrapper
from tmux_team.app_server import AppServerError, AppServerWake
from tmux_team.bootstrap import bootstrap_team
from tmux_team.cli import main as cli
from tmux_team.config import load_config
from tmux_team.lifecycle import resume_team
from tmux_team.native_delivery import delivery_tick
from tmux_team.service import TeamService
from tmux_team.store import Store


def scenario(root: Path) -> None:
    session = "reviewed-delivery"
    project = root / "project"
    collector = root / "collector"
    project.mkdir()
    config_file = project / ".tmux-team" / "team.toml"
    tmux = str(write_tmux_wrapper(root))
    codex = str(write_fake_codex(root))
    install_test_skill(root)

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                project,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    def command(actor, *args):
        output = StringIO()
        with redirect_stdout(output):
            code = cli(["--config", str(config_file), "--actor", actor, *args])
        if code:
            raise RuntimeError(f"{args[0]} failed: {output.getvalue()}")
        return output.getvalue()

    def wake(**kwargs):
        return AppServerWake(kwargs["thread_id"], "queued-test", "queue", "queued")

    git("init", "-q")
    (project / "addition.py").write_text("def add(a,b): return a-b\n")
    (project / "check.py").write_text("from addition import add\nassert add(2,3) == 5\n")
    git("add", "addition.py", "check.py")
    git("commit", "-qm", "fixture")
    git("worktree", "add", "-q", "--detach", str(collector))
    try:
        roles = ("orchestrator", "implementer", "collector")
        with (
            patch("tmux_team.bootstrap.wait_for_app_server"),
            patch("tmux_team.bootstrap.wait_for_role_thread", side_effect=list(roles)),
            # Drive the delivery loop below to inject one deterministic transport failure.
            patch("tmux_team.bootstrap.permission_monitor_command", return_value=[sys.executable, "-V"]),
        ):
            bootstrap_team(
                project_root=project,
                config_path=config_file,
                runtime_dir=".tmux-team/runtime",
                session=session,
                roles=roles,
                endpoint="ws://127.0.0.1:1",
                codex_bin=codex,
                tmux_bin=tmux,
                goal=None,
                force_config=False,
                start_app_server=True,
                agent_layout="grouped",
                control_window="tt-control",
                agents_window="tt-agents",
                role_yolo=False,
                role_profile=None,
                dry_run=False,
                start_watchdog=False,
                role_worktrees={"collector": collector},
            )
        with config_file.open("a") as stream:
            stream.write("\n[team.policy]\nhierarchy=true\n")
        store = Store(load_config(config_file))
        with patch("tmux_team.store.submit_app_server_wake", side_effect=AppServerError("offline")):
            task = command(
                "orchestrator",
                "send",
                "--to",
                "implementer",
                "--summary",
                "Fix addition",
                "--body",
                "Use the collector worktree",
                "--reviewer",
                "collector",
                "--criterion",
                "check.py passes",
            ).split()[0]
        with (
            closing(store.connect()) as conn,
            patch("tmux_team.store.submit_app_server_wake", side_effect=AppServerError("offline")),
        ):
            conn.commit()
            assert delivery_tick(TeamService(store), conn)
            assert conn.execute("SELECT last_error FROM wake_requests WHERE message_id=?", (task,)).fetchone()[0]
            conn.execute("UPDATE wake_requests SET due='2000' WHERE message_id=?", (task,))
            conn.commit()
        with patch("tmux_team.store.submit_app_server_wake", side_effect=wake):
            with closing(store.connect()) as conn:
                conn.commit()
                assert delivery_tick(TeamService(store), conn)
                assert tuple(
                    conn.execute("SELECT attempts,due FROM wake_requests WHERE message_id=?", (task,)).fetchone()
                ) == (2, None)
            command("implementer", "inbox", "next", "--auto-ack")
            # Both revisions have the same file size and can be checked out within one second.
            check = [sys.executable, "-B", "check.py"]
            assert subprocess.run(check, cwd=collector, capture_output=True).returncode
            (project / "addition.py").write_text("def add(a,b): return a+b\n")
            git("commit", "-qam", "fix addition")
            sha = git("rev-parse", "HEAD")
            command("implementer", "review", "submit", task, "--candidate", sha)
            assert sha in command("collector", "inbox", "next", "--auto-ack")
            git("-C", str(collector), "checkout", "-q", "--detach", sha)
            assert git("-C", str(collector), "rev-parse", "HEAD") == sha
            subprocess.run(check, cwd=collector, check=True)
            command(
                "collector",
                "review",
                "decide",
                task,
                "--candidate",
                sha,
                "--verdict",
                "accept",
                "--evidence",
                "check.py passed",
            )
            command("implementer", "inbox", "complete", task, "--summary", "Verified revision", "--reply-to-sender")
            command("operator", "sleep", "--tmux-bin", tmux, "--session", session)
            with (
                closing(store.connect()) as conn,
                patch("tmux_team.lifecycle.wait_for_app_server"),
                patch("tmux_team.lifecycle.wait_for_loaded_thread"),
            ):
                resume_team(store.config, store, conn, session=session, tmux_bin=tmux, codex_bin=codex)
                assert load_config(config_file).policy.hierarchy
                restored = root / "restored"
                restored.mkdir()
                with closing(sqlite3.connect(restored / "team.sqlite")) as backup:
                    conn.backup(backup)
        store.messages_dir.rename(root / "old-messages")
        prefix = ("--runtime-dir", str(restored))
        assert "verified" in command("operator", *prefix, "archive", "verify")
        review = json.loads(command("collector", *prefix, "review", "show", task))
        assert review["state"] == "completed" and review["submissions"][0]["candidate"] == sha
        assert review["submissions"][0]["verdict"] == "accept"
        trace = json.loads(command("operator", *prefix, "trace", task, "--json"))
        assert [a["outcome"] for a in trace["wake_attempts"]] == ["notify_failed", "submitted"]
        assert trace["completion"]["reply_id"]
        assert any(e["type"] == "review.decide" and e["details"]["candidate"] == sha for e in trace["events"])
        assert "Verified revision" in command("orchestrator", *prefix, "inbox", "next")
    finally:
        subprocess.run([tmux, "kill-server"], capture_output=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(Path(directory).resolve())
    print("REVIEWED DELIVERY SMOKE OK")
