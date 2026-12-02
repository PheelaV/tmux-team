#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tmux_team import bootstrap as bootstrap_mod
from tmux_team.config import load_config
from tmux_team.lifecycle import resume_team
from tmux_team.store import Store

MARKER = ".tmux-team-bootstrap-layout-smoke"
DEFAULT_ROLES = ("orchestrator", "implementer", "collector", "trainer")


class SmokeError(RuntimeError):
    pass


def main() -> int:
    args = parse_args()
    root = Path(args.root).expanduser().resolve()
    session = args.session
    tmux_bin = "tmux"

    try:
        reset_root(root, args.force)
        tmux_bin = str(write_tmux_wrapper(root)) if args.one_based_tmux else "tmux"
        install_test_skill(root)
        fake_codex = write_fake_codex(root)
        patch_app_server_probes()
        result = bootstrap_mod.bootstrap_team(
            project_root=root / "project",
            config_path=root / "project" / ".tmux-team" / "team.toml",
            runtime_dir=".tmux-team/runtime",
            session=session,
            roles=DEFAULT_ROLES,
            endpoint="ws://127.0.0.1:45555",
            codex_bin=str(fake_codex),
            tmux_bin=tmux_bin,
            goal=None,
            force_config=True,
            start_app_server=True,
            agent_layout="grouped",
            control_window=bootstrap_mod.DEFAULT_CONTROL_WINDOW,
            agents_window=bootstrap_mod.DEFAULT_AGENTS_WINDOW,
            role_yolo=False,
            role_profile=None,
            dry_run=False,
        )
        config_path = root / "project" / ".tmux-team" / "team.toml"
        if args.one_based_tmux:
            verify_one_based_tmux(tmux_bin)
        verify_layout(tmux_bin, session, config_path, result.role_panes)
        verify_scratchpads(config_path)
        sibling = None
        if not args.one_based_tmux:
            sibling = run(
                [
                    tmux_bin,
                    "split-window",
                    "-d",
                    "-l",
                    "2",
                    "-t",
                    next(iter(result.role_panes.values())),
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "sleep 120",
                ]
            ).stdout.strip()
        run_sleep(tmux_bin, config_path, session)
        verify_sleep(tmux_bin, session, config_path, sibling)
        # Cover warm reuse on the normal server and full recovery on the isolated server.
        previous = list_panes(tmux_bin, session, bootstrap_mod.DEFAULT_CONTROL_WINDOW)
        if args.one_based_tmux:
            run([tmux_bin, "kill-session", "-t", session])
        store = Store(load_config(config_path))
        with (
            closing(store.connect()) as conn,
            patch("tmux_team.lifecycle.wait_for_app_server"),
            patch("tmux_team.lifecycle.wait_for_loaded_thread"),
        ):
            resume_team(store.config, store, conn, tmux_bin=tmux_bin, codex_bin=str(fake_codex), reactivate_roles=False)
        restored = list_panes(tmux_bin, session, bootstrap_mod.DEFAULT_CONTROL_WINDOW)
        if (
            sibling
            and run([tmux_bin, "display-message", "-p", "-t", sibling, "#{pane_id}:#{pane_dead}"]).stdout.strip()
            != f"{sibling}:0"
        ):
            raise SmokeError("unmanaged pane did not survive sleep and resume")
        if len(restored) != 2 or (not args.one_based_tmux and restored != previous):
            raise SmokeError(f"unexpected control panes after resume: {restored}")
        operator = load_config(config_path).operator.pane
        if operator != restored[0]["id"] or restored[1]["dead"] != "0":
            raise SmokeError("resume did not bind the operator beside the dashboard")
        with closing(store.connect()) as conn:
            deadline = time.monotonic() + 10
            while (
                conn.execute(
                    "SELECT COUNT(*) FROM events WHERE type='watchdog.runner_ran' AND ref_id=?",
                    (bootstrap_mod.TEAM_WATCHDOG,),
                ).fetchone()[0]
                < 2
            ):
                if time.monotonic() >= deadline:
                    raise SmokeError("restored watchdog did not record a check")
                time.sleep(0.1)
    except SmokeError as exc:
        print(f"bootstrap layout smoke failed: {exc}", file=sys.stderr)
        return 1
    finally:
        subprocess.run(
            [tmux_bin, "kill-session", "-t", session],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    print("")
    print("BOOTSTRAP LAYOUT SMOKE OK")
    print(f"root: {root}")
    print(f"session: {session}")
    print(
        "verified: dashboard beside control, truecolor in control/server/role processes, tiled roles, sleep and resume"
    )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify tmux-team bootstrap creates the default grouped tmux layout.")
    parser.add_argument("--session", default="tt-bootstrap-layout-itest")
    parser.add_argument("--root", default="/tmp/tmux-team-bootstrap-layout-itest")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--one-based-tmux",
        action="store_true",
        help="run against an isolated tmux server with one-based window and pane indexes",
    )
    return parser.parse_args()


def reset_root(root: Path, force: bool) -> None:
    if root.exists():
        marker = root / MARKER
        if not marker.exists():
            raise SmokeError(f"refusing to replace unmarked directory: {root}")
        if not force:
            raise SmokeError(f"sandbox exists; rerun with --force: {root}")
        shutil.rmtree(root)

    (root / "project").mkdir(parents=True)
    (root / MARKER).write_text("owned by bootstrap_layout_smoke.py\n", encoding="utf-8")


def install_test_skill(root: Path) -> None:
    codex_home = root / "codex-home"
    target = codex_home / "skills" / "start-tmux-team"
    source = Path(__file__).resolve().parents[1] / "skills" / "start-tmux-team"
    shutil.copytree(source, target)
    os.environ["CODEX_HOME"] = str(codex_home)


def write_tmux_wrapper(root: Path) -> Path:
    tmux = shutil.which("tmux")
    if not tmux:
        raise SmokeError("tmux is not installed")
    config = root / "tmux-one-based.conf"
    config.write_text(
        "set-option -g base-index 1\nset-window-option -g pane-base-index 1\nset-option -g renumber-windows on\n"
        "set-environment -g NO_COLOR 1\n",
        encoding="utf-8",
    )
    wrapper = root / "bin" / "tmux"
    wrapper.parent.mkdir()
    wrapper.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(tmux)} -L tmux-team-bootstrap-one-based-{os.getpid()} "
        f'-f {shlex.quote(str(config))} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def write_fake_codex(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            printf '%s %s %s\\n' "$TERM" "$COLORTERM" "${NO_COLOR-unset}" > "$(dirname "$0")/$TMUX_PANE.color"
            printf 'fake codex %s\\n' "$*" >&2
            while :; do
              sleep 60
            done
            """
        ),
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    return fake_codex


def patch_app_server_probes() -> None:
    bootstrap_mod.wait_for_app_server = lambda endpoint, timeout: None
    threads = iter(f"thread-{index + 1}" for index in range(len(DEFAULT_ROLES)))
    bootstrap_mod.wait_for_role_thread = lambda endpoint, launch_marker, timeout: next(threads)


def verify_one_based_tmux(tmux_bin: str) -> None:
    window_index = run([tmux_bin, "show-options", "-gv", "base-index"]).stdout.strip()
    pane_index = run([tmux_bin, "show-window-options", "-gv", "pane-base-index"]).stdout.strip()
    if window_index != "1" or pane_index != "1":
        raise SmokeError(
            "isolated tmux server did not apply one-based indexes: "
            f"base-index={window_index!r} pane-base-index={pane_index!r}"
        )


def verify_layout(tmux_bin: str, session: str, config_path: Path, role_panes: dict[str, str]) -> None:
    windows = list_windows(tmux_bin, session)
    expected_windows = [
        bootstrap_mod.DEFAULT_CONTROL_WINDOW,
        bootstrap_mod.DEFAULT_APP_SERVER_WINDOW,
        bootstrap_mod.DEFAULT_AGENTS_WINDOW,
        "tt-watchdogs",
    ]
    if windows != expected_windows:
        raise SmokeError(f"expected windows {expected_windows}, got {windows}")

    panes = list_panes(tmux_bin, session, bootstrap_mod.DEFAULT_AGENTS_WINDOW)
    role_labels = [pane["role"] for pane in panes]
    if role_labels != list(DEFAULT_ROLES):
        raise SmokeError(f"expected agent role labels {list(DEFAULT_ROLES)}, got {role_labels}")
    if any(pane["dead"] != "0" for pane in panes):
        raise SmokeError(f"expected all role panes alive, got {panes}")

    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    operator = config["operator"]["pane"]
    bootstrap_mod.ensure_dashboard_pane(tmux_bin, operator, config_path.parent.parent, config_path)
    control = run(
        [tmux_bin, "list-panes", "-t", operator, "-F", "#{pane_id}\t#{pane_top}\t#{pane_left}\t#{@tmux-team-dashboard}"]
    ).stdout.splitlines()
    if len(control) != 2:
        raise SmokeError(f"expected two control window panes, got {control}")
    left, right = [row.split("\t") for row in control]
    if left[0] != operator or left[1] != right[1] or int(left[2]) >= int(right[2]) or right[3] != str(config_path):
        raise SmokeError(f"dashboard is not beside the configured operator: {control}")
    run([tmux_bin, "resize-window", "-t", operator, "-x", "180", "-y", "40"])
    deadline = time.monotonic() + 10
    while True:
        screen = run([tmux_bin, "capture-pane", "-pt", right[0]]).stdout
        if all(header in screen for header in ("Model", "Effort", "Fast")):
            break
        if time.monotonic() >= deadline:
            raise SmokeError(f"dashboard table did not render: {screen}")
        time.sleep(0.1)
    color_dir = config_path.parents[2] / "bin"
    server = list_panes(tmux_bin, session, bootstrap_mod.DEFAULT_APP_SERVER_WINDOW)[0]["id"]
    for pane_id in (operator, server, *role_panes.values()):
        if (color_dir / f"{pane_id}.color").read_text().strip() != "tmux-256color truecolor unset":
            raise SmokeError(f"incorrect color environment for {pane_id}")
    config_roles = config.get("roles", {})
    actual_pane_ids = {pane["id"] for pane in panes}
    for role in DEFAULT_ROLES:
        role_config = config_roles.get(role)
        if not isinstance(role_config, dict):
            raise SmokeError(f"missing role in config: {role}")
        pane = str(role_config.get("pane") or "")
        if pane not in actual_pane_ids:
            raise SmokeError(f"config pane for {role} is {pane!r}, expected one of {sorted(actual_pane_ids)}")
        if role_panes.get(role) != pane:
            raise SmokeError(f"bootstrap result pane for {role}={role_panes.get(role)!r}, config={pane!r}")
        if role_config.get("notify_method") != "app-server-turn":
            raise SmokeError(f"{role} notify_method is not app-server-turn")
        if role_config.get("scratchpad") != f".tmux-team/memory/{role}.md":
            raise SmokeError(f"{role} scratchpad path mismatch: {role_config.get('scratchpad')}")


def verify_scratchpads(config_path: Path) -> None:
    project_root = config_path.parent.parent
    for role in DEFAULT_ROLES:
        path = project_root / ".tmux-team" / "memory" / f"{role}.md"
        if not path.exists():
            raise SmokeError(f"missing scratchpad for {role}: {path}")
        text = path.read_text(encoding="utf-8")
        if "## Latest" not in text or "## Boundaries" not in text:
            raise SmokeError(f"scratchpad seed missing required sections for {role}: {path}")


def run_sleep(tmux_bin: str, config_path: Path, session: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tmux_team.cli",
            "--config",
            str(config_path),
            "sleep",
            "--session",
            session,
            "--tmux-bin",
            tmux_bin,
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise SmokeError(f"sleep failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    if "snapshot:" not in result.stdout:
        raise SmokeError(f"sleep output did not report a snapshot:\n{result.stdout}")


def verify_sleep(tmux_bin: str, session: str, config_path: Path, sibling: str | None) -> None:
    windows = list_windows(tmux_bin, session)
    expected = [bootstrap_mod.DEFAULT_CONTROL_WINDOW]
    if sibling:
        preserved = run([tmux_bin, "display-message", "-p", "-t", sibling, "#{window_name}"]).stdout.strip()
        if not preserved.startswith("tt-agents-preserved-"):
            raise SmokeError("sleep did not preserve the unrelated shell")
        expected.append(preserved)
    if sorted(windows) != sorted(expected):
        raise SmokeError(f"expected {expected} after sleep, got {windows}")

    latest = config_path.parent / "runtime" / "sleeps" / "latest.toml"
    if not latest.exists():
        raise SmokeError(f"missing sleep snapshot: {latest}")
    snapshot = tomllib.loads(latest.read_text(encoding="utf-8"))
    if snapshot["tmux"]["session"] != session:
        raise SmokeError(f"sleep snapshot session mismatch: {snapshot['tmux']['session']}")
    if set(snapshot["roles"]) != set(DEFAULT_ROLES):
        raise SmokeError(f"sleep snapshot roles mismatch: {sorted(snapshot['roles'])}")
    runner = snapshot["watchdogs"][bootstrap_mod.TEAM_WATCHDOG]
    if runner["delivery_method"] != "app-server-turn" or not runner.get("last_run_at"):
        raise SmokeError("bootstrap watchdog did not record its first delivery-enabled check")
    if snapshot["roles"]["orchestrator"]["app_server"]["thread_id"] != "thread-1":
        raise SmokeError("sleep snapshot did not preserve orchestrator thread id")


def list_windows(tmux_bin: str, session: str) -> list[str]:
    result = run([tmux_bin, "list-windows", "-t", session, "-F", "#{window_name}"])
    return [line for line in result.stdout.splitlines() if line]


def list_panes(tmux_bin: str, session: str, window: str) -> list[dict[str, str]]:
    result = run(
        [
            tmux_bin,
            "list-panes",
            "-t",
            f"{session}:{window}",
            "-F",
            "#{pane_id}\t#{@tmux-team-role}\t#{pane_dead}",
        ]
    )
    panes: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        pane_id, role, dead = line.split("\t", 2)
        panes.append({"id": pane_id, "role": role, "dead": dead})
    return panes


def run(command: list[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode != 0:
        raise SmokeError(f"command failed: {' '.join(command)}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    return result


if __name__ == "__main__":
    sys.exit(main())
