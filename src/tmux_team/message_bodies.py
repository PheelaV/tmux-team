from __future__ import annotations

import hashlib
import sqlite3
import zlib
from pathlib import Path


def store_body(conn: sqlite3.Connection, body: bytes) -> str:
    digest = hashlib.sha256(body).hexdigest()
    compressed = zlib.compress(body) if len(body) >= 1024 else body
    use_compression = len(compressed) < len(body)
    conn.execute(
        "INSERT INTO message_bodies(digest, codec, data) VALUES (?, ?, ?) ON CONFLICT(digest) DO NOTHING",
        (digest, "zlib" if use_compression else "raw", compressed if use_compression else body),
    )
    return digest


def archived_body(conn: sqlite3.Connection, digest: str) -> bytes:
    row = conn.execute("SELECT codec, data FROM message_bodies WHERE digest = ?", (digest,)).fetchone()
    if row is None:
        raise ValueError(f"Missing message body {digest}")
    try:
        body = zlib.decompress(row["data"]) if row["codec"] == "zlib" else row["data"]
    except zlib.error as exc:
        raise ValueError(f"Invalid compressed message body {digest}") from exc
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError(f"Message body checksum mismatch for {digest}")
    return body


def backfill_bodies(conn: sqlite3.Connection) -> tuple[int, list[str]]:
    imported = 0
    failures = []
    last_id = ""
    while rows := conn.execute(
        "SELECT id, body_path FROM messages WHERE body_hash IS NULL AND id > ? ORDER BY id LIMIT 100",
        (last_id,),
    ).fetchall():
        for row in rows:
            try:
                body = Path(row["body_path"]).read_bytes()
            except OSError as exc:
                failures.append(f"{row['id']}: {exc}")
                continue
            with conn:
                digest = store_body(conn, body)
                updated = conn.execute(
                    "UPDATE messages SET body_hash = ? WHERE id = ? AND body_hash IS NULL", (digest, row["id"])
                )
                imported += updated.rowcount
        last_id = rows[-1]["id"]
    return imported, failures


def verify_bodies(conn: sqlite3.Connection) -> list[str]:
    failures = []
    last_digest = None
    error = None
    for row in conn.execute("SELECT id, body_hash FROM messages ORDER BY body_hash, id"):
        digest = row["body_hash"]
        if digest is None:
            failures.append(f"{row['id']}: body requires backfill")
            continue
        if digest != last_digest:
            try:
                archived_body(conn, digest)
                error = None
            except ValueError as exc:
                error = str(exc)
            last_digest = digest
        if error:
            failures.append(f"{row['id']}: {error}")
    return failures
