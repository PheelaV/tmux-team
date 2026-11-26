"""Run the remote handoff experiment with disposable endpoints on one machine."""

import argparse
import multiprocessing
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from tmux_team.config import RoleConfig, TeamConfig
from tmux_team.relay import LauncherEndpoint, TeamEndpoint, read_challenge, serve_endpoint, write_frame


def demo_team(directory, key):
    return TeamEndpoint(TeamConfig("relay-demo", directory, {"orchestrator": RoleConfig("orchestrator")}), key)


def serve(directory, address, key, ready):
    serve_endpoint(demo_team(directory, key), address, key, ready)


def question(team, text):
    return team.store.record_milestone(team.db, actor="orchestrator", summary=text, scope="team", kind="decision")[
        "dispatch_notice"
    ]


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def wait_for(probe, label):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if result := probe():
            return result
        time.sleep(0.05)
    raise TimeoutError(label)


@contextmanager
def vm(directory, address, key):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    process = ctx.Process(target=serve, args=(directory, address, key, ready))
    process.start()
    try:
        require(ready.wait(8), "VM failed to start")
        yield
    finally:
        process.terminate()
        process.join(5)
        address.unlink(missing_ok=True)


@contextmanager
def tunnel(binary, root, server, identity):
    if binary is None:
        yield server
        return
    with socket.socket() as temporary:
        temporary.bind(("127.0.0.1", 0))
        client = temporary.getsockname()
    with ExitStack() as stack:

        def start(args, key, log):
            output = stack.enter_context(log.open("wb"))
            proc = stack.enter_context(
                subprocess.Popen(
                    [binary, *args, "--ipv4-addr", "127.0.0.1:0", "--ipv6-addr", "[::1]:0"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=output,
                    env={**os.environ, "IROH_SECRET": key},
                )
            )
            stack.callback(proc.kill)
            return proc

        log = root / "listen.log"
        listener = start(["listen-unix", "--socket-path", str(server)], identity, log)

        def ticket():
            require(listener.poll() is None, "Dumbpipe listener exited")
            return re.search(rb"dumbpipe connect-tcp --addr 127\.0\.0\.1:8080 (\S+)", log.read_bytes())

        value = wait_for(ticket, "Dumbpipe listener ticket").group(1).decode()
        connector = start(
            ["connect-tcp", "--addr", f"127.0.0.1:{client[1]}", value], secrets.token_hex(32), root / "connect.log"
        )

        def listening():
            require(connector.poll() is None, "Dumbpipe connector exited")
            try:
                with socket.create_connection(client, timeout=0.2):
                    return True
            except ConnectionRefusedError:
                return False

        wait_for(listening, "Dumbpipe launcher socket")
        yield client


def first_launcher(directory, address, key, notice):
    launcher = LauncherEndpoint(directory, address, key)
    item = launcher.pull()
    require(item and item["id"] == notice, "missing team decision")
    launcher.answer(notice, "Use the staging candidate.")
    # Exit after committing the handoff and answer but before acknowledging either.
    launcher.db.close()


def lost_reply_launcher(directory, address, key, notice):
    launcher = LauncherEndpoint(directory, address, key)
    require(launcher.pull()["id"] == notice, "VM did not replay the unacknowledged question")
    require(launcher.exchange("received", id=notice) == notice, "handoff receipt missing")
    answer = launcher.db.execute("SELECT answer FROM handoffs WHERE id=?", (notice,)).fetchone()[0]
    # Drop the stream immediately after sending the reply. No receipt is persisted.
    with launcher.connection() as sock:
        with sock.makefile("rwb") as stream:
            write_frame(
                stream,
                key,
                b"launcher",
                {
                    "nonce": secrets.token_hex(16),
                    "challenge": read_challenge(stream),
                    "action": "answer",
                    "id": notice,
                    "text": answer,
                },
            )
        # Wait until the VM has written its response, then abandon it without consuming it.
        require(sock.recv(1, socket.MSG_PEEK), "VM closed before committing the answer")
    launcher.db.close()


def launch(target, *args):
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    try:
        process.join(25)
        require(process.exitcode == 0, f"{target.__name__} failed or timed out")
    finally:
        if process.is_alive():
            process.kill()
        process.join()


def smoke(root, binary):
    team_dir, launcher_dir = root / "vm", root / "launcher"
    launcher_dir.mkdir()
    key, identity = secrets.token_bytes(32), secrets.token_hex(32)
    team = demo_team(team_dir, key)
    addr = root / "vm.sock"
    notice = question(team, "Which candidate should be staged?")
    team.db.close()
    with vm(team_dir, addr, key), tunnel(binary, root, addr, identity) as channel:
        wrong = LauncherEndpoint(launcher_dir, channel, secrets.token_bytes(32))
        try:
            wrong.pull()
        except (EOFError, ConnectionResetError):
            pass
        else:
            raise RuntimeError("unpaired launcher received a handoff")
        finally:
            wrong.db.close()
        launch(first_launcher, launcher_dir, channel, key, notice)
        launch(lost_reply_launcher, launcher_dir, channel, key, notice)

    # Reopen both independent databases and replace both ends of the transport.
    with vm(team_dir, addr, key), tunnel(binary, root, addr, identity) as channel:
        launcher = LauncherEndpoint(launcher_dir, channel, key)
        with closing(launcher.db):
            launcher.sync()
            launcher.sync()
            rows = launcher.db.execute("SELECT id,received,receipt FROM handoffs").fetchall()
            require(len(rows) == 1 and rows[0]["id"] == notice and rows[0]["received"], "duplicate or lost handoff")
            receipt = rows[0]["receipt"]
    with closing(sqlite3.connect(team_dir / "team.sqlite")) as db:
        messages = db.execute("SELECT id,recipient,correlation_key FROM messages").fetchall()
        require(messages == [(receipt, "orchestrator", notice)], "duplicate or mismatched answer in team inbox")
    print("PASS: unpaired peer rejected, offline question replayed, lost reply receipt recovered after restart")
    print("1 launcher handoff, 1 correlated orchestrator inbox message")


def interactive(root, binary):
    team_dir, launcher_dir = root / "vm", root / "launcher"
    launcher_dir.mkdir()
    key, addr = secrets.token_bytes(32), root / "vm.sock"
    team = demo_team(team_dir, key)
    with closing(team.db):
        notice = question(team, input("Question from the VM team: "))
    with vm(team_dir, addr, key), tunnel(binary, root, addr, secrets.token_hex(32)) as channel:
        launcher = LauncherEndpoint(launcher_dir, channel, key)
        with closing(launcher.db):
            launcher.sync()
            row = launcher.db.execute("SELECT text FROM handoffs WHERE id=?", (notice,)).fetchone()
            print("Launcher received:", row["text"])
            launcher.answer(notice, input("Reply from the operator: "))
            launcher.sync()
            receipt = launcher.db.execute("SELECT receipt FROM handoffs WHERE id=?", (notice,)).fetchone()[0]
    team = demo_team(team_dir, key)
    with closing(team.db):
        message = team.store.claim_next(team.db, "orchestrator", 30)
        require(message and message["id"] == receipt, "orchestrator receipt mismatch")
        print(f"Orchestrator received [{receipt}]:", Path(message["body_path"]).read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dumbpipe", help="Path to a Dumbpipe binary supporting listen-unix and connect-tcp")
    parser.add_argument(
        "--interactive", action="store_true", help="Type a question and its answer in the disposable demo"
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tt-relay-", dir="/tmp") as directory:
        run = interactive if args.interactive else smoke
        run(Path(directory), args.dumbpipe)
