"""Bridge a paired team endpoint to one explicitly bound local Codex thread."""

import errno
import fcntl
import os
import secrets
import shlex
import socket
import stat
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

from .app_server import AppServerClient, AppServerError
from .config import TeamConfig
from .dispatcher import bind_dispatcher, deliver_notice, dispatch_status, dispatcher_target
from .relay import LauncherEndpoint, TeamEndpoint, relay_target, save_answer, serve_endpoint
from .store import Store, utc_now


def read_key(path):
    with Path(path).expanduser().open("rb") as key_file:
        if os.fstat(key_file.fileno()).st_mode & 0o077:
            raise ValueError("pair key must be readable only by its owner (chmod 600)")
        key = key_file.read(33)
    if len(key) != 32:
        raise ValueError("expected a 32-byte pair key")
    return key


def serve_team(config, args):
    address = Path(args.socket).expanduser().absolute()
    address.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if address.parent.stat().st_mode & 0o077:
        raise ValueError("choose a relay socket in an owner-only directory")
    key = read_key(args.key_file)
    with address.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if address.exists():
            if not stat.S_ISSOCK(address.lstat().st_mode):
                raise ValueError("socket path is occupied")
            with socket.socket(socket.AF_UNIX) as probe:
                if probe.connect_ex(str(address)) != errno.ECONNREFUSED:
                    raise ValueError("socket is already in use")
            address.unlink()
        team = TeamEndpoint(config, key, replace=args.replace_dispatcher)
        try:
            serve_endpoint(team, address, key)
        finally:
            team.db.close()
            address.unlink(missing_ok=True)
    return 0


class NativeLauncher(LauncherEndpoint):
    def __init__(self, directory, address, key, db, target):
        super().__init__(directory, address, key, db=db)
        self.directory = directory
        self.target = target
        self.db.execute("CREATE TABLE IF NOT EXISTS relay_reported (id TEXT PRIMARY KEY)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS relay_pair (singleton INTEGER PRIMARY KEY CHECK(singleton=1), pair TEXT NOT NULL)"
        )
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO relay_pair VALUES(1,?)", (relay_target(key)[0],))
            if self.db.execute("SELECT pair FROM relay_pair").fetchone()[0] != relay_target(key)[0]:
                raise ValueError("launcher state belongs to a different pair")
        bind_dispatcher(self.db, target)

    def save_for_thread(self, item):
        notice = str(UUID(item["id"]))
        self.db.execute("DELETE FROM relay_reported WHERE id=?", (notice,))
        text = item["text"]
        if item["kind"] in ("blocker", "decision", "reminder"):
            question = str(UUID(item["reminder_for"])) if item.get("reminder_for") else notice
            command = shlex.join(["tmux-team", "relay", "answer", "--state", str(self.directory), question])
            text += f" After the operator decides, send their answer through {command} --body 'their answer'."
        self.db.execute(
            """INSERT OR IGNORE INTO dispatch_notices(id, created_at, thread, endpoint, text, kind, state)
                           VALUES(?,?,?,?,?,?,'pending')""",
            (notice, utc_now(), *self.target, text, item["kind"]),
        )

    def tick(self):
        try:
            self.sync()
        finally:
            # A locally committed notice can reach Codex while the VM is offline.
            for row in self.db.execute(
                "SELECT id FROM dispatch_notices WHERE state IN ('pending','uncertain')"
            ).fetchall():
                print(deliver_notice(self.db, row["id"]), flush=True)
        for row in self.db.execute("""SELECT id,receipt FROM dispatch_notices
            WHERE state='queued' AND id NOT IN (SELECT id FROM relay_reported)""").fetchall():
            if self.exchange("queued", id=row["id"], receipt=row["receipt"]) != row["id"]:
                raise ValueError("wrong native delivery receipt")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO relay_reported VALUES(?)", (row["id"],))


def add_commands(subparsers):
    relay = subparsers.add_parser("relay", help="Operate a paired launcher-side Codex bridge")
    actions = relay.add_subparsers(dest="relay_action", required=True)
    key = actions.add_parser("keygen", help="Create an owner-only pairing key")
    key.add_argument("file", type=Path)
    listen = actions.add_parser("listen", help="Forward handoffs to the launching Codex thread")
    listen.add_argument("--thread", help="Launcher thread UUID (default: CODEX_THREAD_ID or previous binding)")
    listen.add_argument("--endpoint", help="Local Codex app-server endpoint")
    listen.add_argument("--key-file", required=True)
    addr = listen.add_mutually_exclusive_group(required=True)
    addr.add_argument("--socket", type=Path, help="Local team relay Unix socket")
    addr.add_argument("--port", type=int, help="Local Dumbpipe connect-tcp port on 127.0.0.1")
    listen.add_argument("--once", action="store_true")
    answer = actions.add_parser("answer", help="Queue the operator's answer to a received decision")
    answer.add_argument("notice")
    answer.add_argument("--body", required=True)
    status = actions.add_parser("status", help="Inspect the launcher binding, native receipts and team reply receipts")
    for parser in (listen, answer, status):
        parser.add_argument("--state", type=Path, required=True, help="Private launcher state directory for this pair")


def run_launcher(args):
    if args.relay_action == "keygen":
        with os.fdopen(os.open(args.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(secrets.token_bytes(32))
        return 0
    directory = args.state.expanduser().resolve()
    native_dir = directory / "launcher-runtime"
    if args.relay_action != "listen" and not (native_dir / "team.sqlite").is_file():
        raise ValueError("start the launcher bridge first")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError("choose an owner-only launcher state directory")
    with closing(Store(TeamConfig("launcher", native_dir, {})).connect()) as db:
        bound = db.execute("SELECT thread,endpoint FROM dispatcher").fetchone()
        if args.relay_action == "listen":
            thread = args.thread or os.environ.get("CODEX_THREAD_ID") or (bound and bound["thread"])
            if not thread:
                raise ValueError("run from the launching Codex conversation or pass --thread")
            target = dispatcher_target(thread, args.endpoint or (bound and bound["endpoint"]))
            if bound and tuple(bound) != target:
                raise ValueError("launcher state is already bound to another thread or endpoint")
            if not bound:
                with AppServerClient(target[1]) as client:
                    client.initialize()
                    client.read_thread(target[0])
            if args.port is not None and not 1 <= args.port <= 65535:
                raise ValueError("relay port must be between 1 and 65535")
            address = args.socket.expanduser() if args.socket else ("127.0.0.1", args.port)
            with (directory / "listen.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                launcher = NativeLauncher(directory, address, read_key(args.key_file), db, target)
                while True:
                    try:
                        launcher.tick()
                    except (OSError, EOFError, ValueError, AppServerError) as exc:
                        if args.once:
                            raise
                        print(f"relay sync: {exc}", file=sys.stderr, flush=True)
                    if args.once:
                        return 0
                    time.sleep(3)
        if not bound:
            raise ValueError("launcher is unbound")
        if args.relay_action == "status":
            print(f"launcher thread={bound['thread']}")
            for row in db.execute("""SELECT n.id,n.state,n.receipt,h.answer IS NOT NULL AS answered,
                                     h.receipt AS team_message,n.error FROM dispatch_notices n JOIN handoffs h USING(id)
                                     ORDER BY n.rowid DESC LIMIT 30"""):
                reply = row["team_message"] or ("awaiting receipt" if row["answered"] else "none")
                print(f"{dispatch_status(db, row['id'])} answer={reply}")
            return 0
        caller = os.environ.get("CODEX_THREAD_ID")
        if caller and caller != bound["thread"]:
            raise ValueError("answer from the bound launcher conversation or an operator shell")
        row = db.execute("SELECT kind FROM dispatch_notices WHERE id=?", (args.notice,)).fetchone()
        if not row or row["kind"] not in ("decision", "blocker"):
            raise ValueError("unknown decision")
        save_answer(db, args.notice, args.body)
        print("Answer saved. The relay will return the orchestrator message ID in relay status.")
        return 0
