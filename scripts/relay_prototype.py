"""Isolated experiment: exchange durable team questions and operator answers over a byte stream."""

import hmac
import json
import secrets
import socket
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from tmux_team.config import RoleConfig, TeamConfig
from tmux_team.store import Store, message_transaction

MAX_FRAME = 32_768


def check_answer(text):
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > 4000:
        raise ValueError("answer must be nonempty and at most 4000 UTF-8 bytes")


def write_frame(stream, key, direction, data):
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode()
    mac = hmac.digest(key, direction + payload, "sha256").hex().encode()
    frame = mac + b" " + payload + b"\n"
    if len(frame) > MAX_FRAME:
        raise ValueError("oversized frame")
    stream.write(frame)
    stream.flush()


def read_frame(stream, key, direction):
    frame = stream.readline(MAX_FRAME + 1)
    if not frame:
        raise EOFError("connection closed before receipt")
    if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
        raise ValueError("invalid frame")
    mac, payload = frame[:-1].split(b" ", 1)
    expected = hmac.digest(key, direction + payload, "sha256").hex().encode()
    if not hmac.compare_digest(mac, expected):
        raise ValueError("incorrect pairing key")
    return json.loads(payload)


def read_challenge(stream):
    challenge = stream.readline(34)
    if len(challenge) != 33 or not challenge.endswith(b"\n"):
        raise ValueError("invalid VM challenge")
    return challenge[:-1].decode("ascii")


class TeamEndpoint:
    def __init__(self, directory: Path):
        # Explicit configuration keeps this experiment independent of shell
        # discovery, active tmux panes and the installed Codex account.
        config = TeamConfig("relay-demo", directory, {"orchestrator": RoleConfig("orchestrator")})
        self.store = Store(config)
        self.db = self.store.connect()
        self.db.execute("""CREATE TABLE IF NOT EXISTS relay_receipts (
            notice TEXT PRIMARY KEY REFERENCES dispatch_notices(id), reply TEXT, message TEXT REFERENCES messages(id))""")

    def question(self, text):
        return self.store.record_milestone(
            self.db, actor="orchestrator", role=None, scope="team", kind="decision", summary=text
        )["dispatch_notice"]

    def handle(self, request):
        action = request["action"]
        if action == "pull":
            row = self.db.execute("""SELECT n.id,n.text FROM dispatch_notices n
                LEFT JOIN relay_receipts r ON n.id=r.notice
                WHERE n.state='unbound' AND r.notice IS NULL ORDER BY n.rowid LIMIT 1""").fetchone()
            return dict(row) if row else None
        notice = request["id"]
        with message_transaction(self.db) as exports:
            if action == "received":
                self.db.execute(
                    """INSERT OR IGNORE INTO relay_receipts(notice)
                    SELECT id FROM dispatch_notices WHERE id=? AND state='unbound'""",
                    (notice,),
                )
            saved = self.db.execute("SELECT * FROM relay_receipts WHERE notice=?", (notice,)).fetchone()
            if saved is None:
                raise ValueError("unknown or unreceived handoff")
            if action == "received":
                return notice
            if action != "answer":
                raise ValueError("unsupported operation")
            answer = request["text"]
            check_answer(answer)
            if saved["message"]:
                if saved["reply"] != answer:
                    raise ValueError("conflicting answer for handoff")
                return saved["message"]
            message = self.store.create_message(
                self.db,
                sender="operator",
                recipient="orchestrator",
                priority="normal",
                summary="Operator answered a team question",
                body=answer,
                correlation_key=notice,
                after_commit=exports,
            )
            self.db.execute("UPDATE relay_receipts SET reply=?,message=? WHERE notice=?", (answer, message.id, notice))
        return message.id


def serve(directory, address, key, ready):
    team = TeamEndpoint(directory)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(address))
        server.listen()
        ready.set()
        while True:
            conn, _ = server.accept()
            with conn, conn.makefile("rwb") as stream:
                conn.settimeout(5)
                try:
                    challenge = secrets.token_hex(16)
                    stream.write(challenge.encode() + b"\n")
                    stream.flush()
                    request = read_frame(stream, key, b"launcher")
                    if request["challenge"] != challenge:
                        raise ValueError("request belongs to another connection")
                    result = team.handle(request)
                    write_frame(stream, key, b"team", {"nonce": request["nonce"], "result": result})
                except (OSError, EOFError, KeyError, ValueError, TypeError):
                    # The peer retries from its own durable state after disconnect.
                    continue


class LauncherEndpoint:
    def __init__(self, directory: Path, address: Path | tuple[str, int], key: bytes):
        self.address = address
        self.key = key
        self.db = sqlite3.connect(directory / "launcher.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS handoffs (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, received INTEGER DEFAULT 0, answer TEXT, receipt TEXT)""")

    @contextmanager
    def connection(self):
        with socket.socket(socket.AF_INET if isinstance(self.address, tuple) else socket.AF_UNIX) as conn:
            conn.settimeout(12)
            conn.connect(self.address if isinstance(self.address, tuple) else str(self.address))
            yield conn

    def exchange(self, action, **fields):
        nonce = secrets.token_hex(16)
        with self.connection() as conn, conn.makefile("rwb") as stream:
            write_frame(
                stream,
                self.key,
                b"launcher",
                {"challenge": read_challenge(stream), "nonce": nonce, "action": action, **fields},
            )
            response = read_frame(stream, self.key, b"team")
        if response["nonce"] != nonce:
            raise ValueError("receipt belongs to another request")
        return response["result"]

    def pull(self):
        item = self.exchange("pull")
        if item:
            with self.db:
                saved = self.db.execute(
                    """INSERT INTO handoffs(id,text) VALUES (?,?)
                       ON CONFLICT(id) DO UPDATE SET received=0,receipt=NULL WHERE text=excluded.text""",
                    (item["id"], item["text"]),
                )
                if not saved.rowcount:
                    raise ValueError("conflicting content for handoff ID")
        return item

    def answer(self, notice, text):
        check_answer(text)
        with self.db:
            changed = self.db.execute(
                "UPDATE handoffs SET answer=? WHERE id=? AND (answer IS NULL OR answer=?)", (text, notice, text)
            ).rowcount
            if not changed:
                raise ValueError("unknown handoff or conflicting answer")

    def sync(self):
        while self.pull():
            self.flush()
        self.flush()

    def flush(self):
        for row in self.db.execute(
            "SELECT * FROM handoffs WHERE received=0 OR (answer IS NOT NULL AND receipt IS NULL)"
        ).fetchall():
            notice = row["id"]
            if not row["received"]:
                if self.exchange("received", id=notice) != notice:
                    raise ValueError("wrong handoff receipt")
                with self.db:
                    self.db.execute("UPDATE handoffs SET received=1 WHERE id=?", (notice,))
            if row["answer"] is not None and row["receipt"] is None:
                message = self.exchange("answer", id=notice, text=row["answer"])
                with self.db:
                    self.db.execute("UPDATE handoffs SET receipt=? WHERE id=?", (message, notice))
