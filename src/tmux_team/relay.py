"""Exchange durable team handoffs and operator answers over a paired byte stream."""

import hashlib
import hmac
import json
import secrets
import socket
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from tmux_team.config import TeamConfig
from tmux_team.dispatcher import bind_dispatcher, cancel_settled_reminders
from tmux_team.extensions.runner import HookError
from tmux_team.service import Outgoing, TeamService
from tmux_team.store import Store, message_transaction

MAX_FRAME = 32_768


def relay_target(key):
    return hashlib.sha256(key).hexdigest(), "relay"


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
    def __init__(self, config: TeamConfig, key: bytes, *, replace=False):
        if "orchestrator" not in config.roles:
            raise ValueError("relay requires an orchestrator role")
        self.store = Store(config)
        self.db = self.store.connect()
        target = relay_target(key)
        bind_dispatcher(self.db, target, replace=replace)
        self.pair = target[0]
        self.db.execute("""CREATE TABLE IF NOT EXISTS relay_receipts (
            notice TEXT PRIMARY KEY REFERENCES dispatch_notices(id), reply TEXT, message TEXT REFERENCES messages(id))""")

    def handle(self, request):
        action = request["action"]
        if action == "pull":
            with self.db:
                cancel_settled_reminders(self.db)
                row = self.db.execute(
                    """UPDATE dispatch_notices SET relay_offered=1 WHERE id=(
                        SELECT id FROM dispatch_notices WHERE state='relay_pending' AND thread=?
                        ORDER BY rowid LIMIT 1) RETURNING id,text,kind,reminder_for""",
                    (self.pair,),
                ).fetchone()
            return dict(row) if row else None
        notice = str(UUID(str(request["id"])))
        service = TeamService(self.store)
        with message_transaction(self.db):
            item = self.db.execute(
                """SELECT n.kind,n.state FROM dispatch_notices n JOIN dispatcher USING(thread,endpoint)
                   WHERE n.id=? AND n.thread=? AND n.endpoint='relay'""",
                (notice, self.pair),
            ).fetchone()
            if item is None or item["state"] == "superseded":
                raise ValueError("unknown handoff for this pair")
            if action == "received":
                self.db.execute("INSERT OR IGNORE INTO relay_receipts(notice) VALUES (?)", (notice,))
                self.db.execute(
                    "UPDATE dispatch_notices SET state='relay_received' WHERE id=? AND state='relay_pending'", (notice,)
                )
            saved = self.db.execute("SELECT * FROM relay_receipts WHERE notice=?", (notice,)).fetchone()
            if saved is None:
                raise ValueError("unknown or unreceived handoff")
            if action == "received":
                return notice
            if action == "queued":
                if not isinstance(request.get("receipt"), str) or not 0 < len(request["receipt"]) <= 256:
                    raise ValueError("invalid native receipt")
                self.db.execute(
                    """UPDATE dispatch_notices SET state='queued',receipt=?,queued_at=strftime('%Y-%m-%dT%H:%M:%S+00:00','now')
                       WHERE id=? AND state='relay_received'""",
                    (request["receipt"], notice),
                )
                return notice
            if action != "answer" or item["kind"] not in ("decision", "blocker"):
                raise ValueError("unsupported operation")
            answer = request["text"]
            check_answer(answer)
            if saved["message"]:
                if saved["reply"] != answer:
                    raise ValueError("conflicting answer for handoff")
                return saved["message"]
            outgoing = Outgoing(
                "operator",
                "orchestrator",
                "normal",
                "Operator answered a team question",
                answer,
                correlation_key=notice,
            )
            # Prepare hooks outside the transaction: hook auditing can commit.
        prepared = service.prepare_message(self.db, outgoing, "operator")
        if (prepared.sender, prepared.recipient, prepared.correlation_key) != ("operator", "orchestrator", notice):
            raise ValueError("a relay answer must preserve the operator, orchestrator and original notice")
        with message_transaction(self.db) as exports:
            if not self.db.execute(
                "SELECT 1 FROM dispatcher WHERE thread=? AND endpoint='relay'", (self.pair,)
            ).fetchone():
                raise ValueError("relay was rebound")
            saved = self.db.execute("SELECT reply,message FROM relay_receipts WHERE notice=?", (notice,)).fetchone()
            if saved["message"]:
                if saved["reply"] != answer:
                    raise ValueError("conflicting answer for handoff")
                return saved["message"]
            result = service.persist_message(self.db, prepared, exports)
            self.db.execute(
                "UPDATE relay_receipts SET reply=?,message=? WHERE notice=?", (answer, result.message.id, notice)
            )
        service.finish_send(self.db, result, "operator")
        return result.message.id


def serve_endpoint(team, address, key, ready=None):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(address))
        server.listen()
        if ready:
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
                    if request["challenge"] != challenge or not isinstance(request.get("nonce"), str):
                        raise ValueError("request belongs to another connection")
                    try:
                        result = {"result": team.handle(request)}
                    except (ValueError, HookError, PermissionError) as exc:
                        result = {"error": str(exc)}
                    write_frame(stream, key, b"team", {"nonce": request["nonce"], **result})
                except (OSError, EOFError, KeyError, ValueError, TypeError):
                    # The peer retries from its own durable state after disconnect.
                    continue


class LauncherEndpoint:
    def __init__(self, directory: Path, address: Path | tuple[str, int], key: bytes, db=None):
        self.address = address
        self.key = key
        self.db = db if db is not None else sqlite3.connect(directory / "launcher.sqlite")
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
        if "error" in response:
            raise ValueError(response["error"])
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
                self.save_for_thread(item)
        return item

    def save_for_thread(self, item):
        """The standalone transport demo uses the launcher inbox alone."""

    def answer(self, notice, text):
        save_answer(self.db, notice, text)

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


def save_answer(db, notice, text):
    check_answer(text)
    with db:
        changed = db.execute(
            "UPDATE handoffs SET answer=? WHERE id=? AND (answer IS NULL OR answer=?)", (text, notice, text)
        ).rowcount
        if not changed:
            raise ValueError("unknown handoff or conflicting answer")
