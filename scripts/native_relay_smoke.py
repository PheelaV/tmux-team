"""Exercise the installed relay CLI with private native Codex threads on one host."""

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from relay_smoke import require, tunnel, wait_for
from tmux_team.app_server import AppServerClient


def native_smoke(root, binary):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "CODEX", "OPENAI", "IROH_"))}
    env.update(CODEX_HOME=str(root / "codex"), OPENAI_BASE_URL="http://127.0.0.1:1/v1")
    (root / "codex").mkdir()
    cfg = root / "team.toml"
    channel = root / "team.sock"
    key = root / "pair.key"
    state = root / "launcher"
    endpoint = f"unix://{root}/codex.sock"
    tool = [sys.executable, "-m", "tmux_team.cli"]

    def cli(*args, thread=None, ok=True):
        proc = subprocess.run(
            [*tool, *map(str, args)],
            cwd=root,
            env={**env, **({"CODEX_THREAD_ID": thread} if thread else {})},
            text=True,
            capture_output=True,
            timeout=30,
        )
        require((proc.returncode == 0) == ok, proc.stderr or proc.stdout)
        return proc.stdout

    with ExitStack() as stack:
        log = stack.enter_context((root / "services.log").open("wb"))

        def start(command):
            p = stack.enter_context(
                subprocess.Popen(command, env=env, cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
            )
            stack.callback(p.terminate)

        start(["codex", "app-server", "--listen", endpoint])
        wait_for((root / "codex.sock").is_socket, "Codex app-server socket")
        client = stack.enter_context(AppServerClient(endpoint))
        client.initialize()

        def new_thread():
            return client.request(
                "thread/start", {"cwd": str(root), "sandbox": "read-only", "approvalPolicy": "never"}
            )["thread"]["id"]

        launcher, orchestrator = new_thread(), new_thread()
        cfg.write_text(
            f'[team]\nruntime_dir="team"\n[roles.orchestrator]\nnotify_method="app-server-turn"\napp_server_endpoint="{endpoint}"\ncodex_thread_id="{orchestrator}"\n'
        )
        cli("relay", "keygen", key)
        start(
            [
                *tool,
                "--config",
                str(cfg),
                "--actor",
                "operator",
                "operator",
                "serve-relay",
                "--socket",
                str(channel),
                "--key-file",
                str(key),
            ]
        )
        wait_for(channel.is_socket, "paired team socket")
        cli(
            "--config",
            cfg,
            "--actor",
            "operator",
            "milestone",
            "add",
            "--team",
            "--kind",
            "decision",
            "--summary",
            "Which test candidate?",
        )
        teamdb = stack.enter_context(closing(sqlite3.connect(root / "team/team.sqlite")))
        notice = teamdb.execute("SELECT id FROM dispatch_notices WHERE state='relay_pending'").fetchone()[0]
        with tunnel(binary, root, channel, secrets.token_hex(32)) as address:
            transport = ["--port", str(address[1])] if binary else ["--socket", address]
            listen = [
                "relay",
                "listen",
                "--state",
                state,
                "--endpoint",
                endpoint,
                "--key-file",
                key,
                *transport,
                "--once",
            ]
            cli(*listen, thread=launcher)
            require(
                teamdb.execute("SELECT state,receipt FROM dispatch_notices").fetchone()[0] == "queued",
                "missing native receipt",
            )

            def received():
                queue = client.request("thread/queue/list", {"threadId": launcher})["data"]
                turns = client.request("thread/turns/list", {"threadId": launcher, "limit": 3})["data"]
                return notice in json.dumps([queue, turns])

            wait_for(received, "handoff in launching Codex thread")
            answer = ["relay", "answer", "--state", state, notice, "--body", "Stage candidate B."]
            cli(*answer, thread=orchestrator, ok=False)
            cli(*answer, thread=launcher)
            cli(*listen, thread=launcher)
            cli(*answer, thread=launcher)
            cli(*listen, thread=launcher)
        rows = teamdb.execute("SELECT id,recipient,correlation_key FROM messages").fetchall()
        require(len(rows) == 1 and rows[0][1:] == ("orchestrator", notice), "answer lost or duplicated")
        require(rows[0][0] in cli("relay", "status", "--state", state), "missing return receipt")
        wake = teamdb.execute("SELECT state FROM notifications WHERE message_id=?", (rows[0][0],)).fetchone()
        require(wake and wake[0] == "submitted", f"orchestrator wake missing: {wake}")
        print(
            "PASS: handoff observed in the native launching thread, one correlated answer and native orchestrator wake"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dumbpipe")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tt-native-") as root:
        native_smoke(Path(root), parser.parse_args().dumbpipe)
