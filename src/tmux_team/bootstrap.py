from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

import tomli_w

from .acp_providers import (
    ACPProviderError,
    acp_command_executable,
    acp_provider_install_hint,
    resolve_acp_provider,
)
from .acp_tui import ACPControlError, control_socket_path, preflight_acp_tui, send_control_request, wait_for_acp_tui
from .app_server import AppServerClient, AppServerError
from .codex_trust import apply_project_trust, matching_projects
from .config import (
    CONFIG_PATH_ENV,
    ENV_FILE_PATH,
    ROLE_ENV,
    OperatorConfig,
    TeamConfig,
    config_project_root,
    load_config,
    resolve_runtime_dir,
    role_scratchpad_path,
    runtime_dir_env,
)
from .dispatcher import bind_dispatcher
from .display import watchdog_runner_display_state
from .native_delivery import heartbeat
from .service import TeamService
from .store import Store

ROLE_CONTRACT_VERSION = "2026-12-09.1"
TEAM_WATCHDOG = "team-supervision"
DEFAULT_ROLES = ("orchestrator", "implementer", "collector", "trainer")
DEFAULT_AGENT_LAYOUT = "grouped"
DEFAULT_CONTROL_WINDOW = "tt-control"
DEFAULT_APP_SERVER_WINDOW = "tt-app-server"
DEFAULT_AGENTS_WINDOW = "tt-agents"
AGENT_LAYOUTS = ("grouped", "separate-windows")
AGENT_RUNTIMES = ("codex", "acp")
ROLE_PANE_OPTION = "@tmux-team-role"
DASHBOARD_PANE_OPTION = "@tmux-team-dashboard"
TT_PREFIX = "tt-"
CODEX_RESUME_PERMISSION_KEYS = {
    "approval_policy",
    "approvals_reviewer",
    "default_permissions",
    "network",
    "permissions",
    "sandbox_mode",
    "sandbox_workspace_write",
}


@dataclass(frozen=True)
class BootstrapResult:
    session: str
    endpoint: str
    config_path: Path
    agent_runtime: str
    role_threads: dict[str, str]
    role_sessions: dict[str, str]
    role_panes: dict[str, str]


@dataclass(frozen=True)
class RoleBinding:
    thread_id: str
    pane: str
    worktree: Path
    session_id: str = ""
    control_socket: str = ""
    resume_supported: bool | None = None
    acp_config: tuple[tuple[str, str | bool], ...] = ()
    acp_model: str | None = None
    acp_effort: str | None = None
    acp_mode: str | None = None


@dataclass(frozen=True)
class AgentRuntimeAdapter:
    name: str
    role_mode: str
    notify_method: str
    uses_app_server: bool
    uses_control_socket: bool


CODEX_RUNTIME = AgentRuntimeAdapter("codex", "app_server_remote_tui", "app-server-turn", True, False)
ACP_RUNTIME = AgentRuntimeAdapter("acp", "acp_tui", "control-socket", False, True)
INSTRUCTION_PROFILES = ("compact", "guided")


@dataclass(frozen=True)
class RoleLaunchOptions:
    model: str | None = None
    reasoning_effort: str | None = None
    profile: str | None = None
    config_overrides: tuple[str, ...] = ()
    yolo: bool | None = None
    instruction_profile: str | None = None
    balanced: bool = False


class BootstrapError(RuntimeError):
    pass


def resolve_tool_executable(command: str) -> str | None:
    resolved = shutil.which(command)
    if resolved is not None:
        return resolved
    if Path(command).name != command:
        return None
    launcher = shutil.which("tmux-team")
    if launcher is not None:
        sibling = Path(launcher).resolve().parent / command
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    sibling = Path(sys.executable).parent / command
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return None


def bootstrap_team(
    *,
    project_root: Path,
    config_path: Path,
    runtime_dir: str,
    session: str,
    roles: tuple[str, ...],
    endpoint: str,
    codex_bin: str,
    tmux_bin: str,
    goal: str | None,
    force_config: bool,
    start_app_server: bool,
    agent_layout: str,
    control_window: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    dry_run: bool,
    role_launch_options: dict[str, RoleLaunchOptions] | None = None,
    role_scratchpads: dict[str, Path] | None = None,
    role_worktrees: dict[str, Path] | None = None,
    create_missing_worktrees: bool = False,
    worktree_base_ref: str = "HEAD",
    allow_shared_worktree_groups: tuple[frozenset[str], ...] = (),
    allow_dirty_roles: frozenset[str] = frozenset(),
    enable_truecolor: bool = True,
    start_dashboard: bool = True,
    start_watchdog: bool = True,
    agent_runtime: str = "codex",
    acp_tui_bin: str = "toad",
    acp_agent_command: str | None = None,
    acp_provider: str | None = None,
    acp_initial_config: tuple[str, ...] = (),
    codex_permissions: str | None = None,
    orchestrator_yolo: bool = False,
    dispatcher: tuple[str, str] | None = None,
) -> BootstrapResult:
    project_root = project_root.expanduser().resolve()
    config_path = config_path.expanduser()
    if not config_path.is_absolute():
        config_path = project_root / config_path

    if not roles:
        raise BootstrapError("at least one role is required")
    agent_layout = normalize_agent_layout(agent_layout)
    runtime = agent_runtime_adapter(agent_runtime)
    agent_runtime = runtime.name
    if runtime.uses_control_socket:
        try:
            acp_agent_command, acp_provider = resolve_acp_provider(acp_provider, acp_agent_command)
        except ACPProviderError as exc:
            raise BootstrapError(str(exc)) from exc
    else:
        acp_agent_command = acp_agent_command or "agent acp"
    role_launch_options = dict(role_launch_options or {})
    validate_role_launch_options(roles, role_launch_options)
    if (codex_permissions or orchestrator_yolo) and runtime.uses_control_socket:
        raise BootstrapError("Codex permissions require the native Codex runtime")
    if orchestrator_yolo and ("orchestrator" not in roles or role_yolo):
        raise BootstrapError("--orchestrator-yolo requires an orchestrator and is incompatible with --role-yolo")
    if codex_permissions == "balanced" and role_yolo:
        raise BootstrapError("--codex-permissions balanced and --role-yolo select conflicting permissions")
    if runtime.uses_app_server and not role_yolo:
        balanced = codex_permissions == "balanced" or (
            codex_permissions is None and bool(matching_projects([project_root], "balanced_roots"))
        )
        for role in roles:
            opts = role_launch_options.get(role, RoleLaunchOptions())
            yolo = opts.yolo or (role == "orchestrator" and orchestrator_yolo)
            custom = role_profile or opts.profile or any(is_codex_permission_override(o) for o in opts.config_overrides)
            if codex_permissions == "balanced" and custom:
                raise BootstrapError("Select balanced permissions or an explicit Codex permission override/profile")
            if (balanced and not custom) or yolo:
                role_launch_options[role] = replace(opts, balanced=balanced and not custom, yolo=yolo)
    if runtime.uses_control_socket:
        validate_acp_launch_options(role_yolo, role_launch_options)
    if config_path.exists() and not force_config and not dry_run:
        raise BootstrapError(f"config already exists: {config_path} (use --force-config to replace)")
    if shutil.which(tmux_bin) is None and not dry_run:
        raise BootstrapError(f"tmux binary not found: {tmux_bin}")
    if runtime.uses_app_server and shutil.which(codex_bin) is None and not dry_run:
        raise BootstrapError(f"codex binary not found: {codex_bin}")
    if runtime.uses_control_socket and not dry_run:
        resolved_acp_tui_bin = resolve_tool_executable(acp_tui_bin)
        if resolved_acp_tui_bin is None:
            raise BootstrapError(
                f"ACP TUI binary not found: {acp_tui_bin}. "
                "Install the tmux-team[acp] extra with Python 3.14+, or pass --acp-tui-bin."
            )
        acp_tui_bin = resolved_acp_tui_bin
        try:
            agent_executable = acp_command_executable(acp_agent_command)
        except ACPProviderError as exc:
            raise BootstrapError(str(exc)) from exc
        if resolve_tool_executable(agent_executable) is None:
            hint = acp_provider_install_hint(acp_provider)
            suffix = f" {hint}" if hint else ""
            raise BootstrapError(f"ACP agent executable not found: {agent_executable}.{suffix}")
        preflight_acp_tui(acp_tui_bin)
    if not dry_run and runtime.uses_app_server:
        ensure_start_skill_available(codex_bin)
    role_worktree_paths, worktree_commands = prepare_role_worktrees(
        project_root,
        roles,
        role_worktrees or {},
        create_missing_worktrees=create_missing_worktrees,
        worktree_base_ref=worktree_base_ref,
        allow_shared_worktree_groups=allow_shared_worktree_groups,
        allow_dirty_roles=allow_dirty_roles,
        dry_run=dry_run,
    )
    role_scratchpad_values = resolve_role_scratchpads(project_root, roles, role_scratchpads or {})
    resolved_runtime_dir = resolve_runtime_dir(project_root, runtime_dir)
    managed = any(o.balanced for o in role_launch_options.values())
    shared_dirs = coordination_roots(resolved_runtime_dir, project_root) if managed else ()
    role_control_sockets = {role: control_socket_path(resolved_runtime_dir, role) for role in roles}
    operator_control_socket = resolved_runtime_dir / "acp" / "tt-control.sock"
    watchdog_command = []
    if start_watchdog and "orchestrator" in roles and len(roles) > 1:
        watchdog_command = [
            sys.executable,
            "-I",
            "-m",
            "tmux_team.cli",
            "--config",
            str(config_path),
            "--actor",
            "operator",
            "watchdog",
            "start",
            "--name",
            TEAM_WATCHDOG,
            "--session",
            session,
            "--tmux-bin",
            tmux_bin,
            "--interval",
            "5m",
            "--notify-role",
            "orchestrator",
            "--delivery",
            runtime.notify_method,
            "--goal",
            "Retry missed wakes and escalate overdue team work to the orchestrator",
        ]

    if dry_run:
        print(f"dispatcher: {dispatcher[0] if dispatcher else 'unbound'} (dry run)")
        role_bindings = dry_run_role_bindings(
            roles,
            session,
            agent_layout,
            agents_window,
            role_worktree_paths,
            agent_runtime=agent_runtime,
            role_control_sockets=role_control_sockets,
        )
        for command in worktree_commands + dry_run_tmux_commands(
            tmux_bin,
            codex_bin,
            acp_tui_bin,
            acp_agent_command,
            session,
            endpoint,
            project_root,
            config_path,
            role_bindings,
            start_app_server=start_app_server,
            agent_layout=agent_layout,
            control_window=control_window,
            agents_window=agents_window,
            role_yolo=role_yolo,
            role_profile=role_profile,
            role_launch_options=role_launch_options,
            enable_truecolor=enable_truecolor,
            agent_runtime=agent_runtime,
            operator_control_socket=operator_control_socket,
            shared_dirs=shared_dirs,
            start_dashboard=start_dashboard,
        ):
            print(shlex.join(command))
        if watchdog_command:
            print(shlex.join(watchdog_command))
        print(
            render_team_config(
                "tmux-team",
                runtime_dir,
                endpoint,
                role_bindings,
                role_yolo,
                role_profile,
                role_launch_options,
                role_scratchpad_values,
                operator=operator_config(
                    f"{session}:{control_window}", agent_runtime, operator_control_socket, control_window
                ),
                agent_runtime=agent_runtime,
                acp_tui_bin=acp_tui_bin,
                acp_agent_command=acp_agent_command,
                acp_provider=acp_provider,
            )
        )
        return BootstrapResult(
            session=session,
            endpoint=endpoint,
            config_path=config_path,
            agent_runtime=agent_runtime,
            role_threads={role: binding.thread_id for role, binding in role_bindings.items()},
            role_sessions={role: binding.session_id for role, binding in role_bindings.items()},
            role_panes={role: binding.pane for role, binding in role_bindings.items()},
        )

    # Worktree cleanliness has been checked. Save the return address before
    # replacing a config, without syncing incomplete role bindings to SQLite.
    db_dir = resolve_runtime_dir(config_project_root(config_path.resolve()), runtime_dir_env() or runtime_dir)
    with closing(Store(TeamConfig(name="tmux-team", roles={}, runtime_dir=db_dir)).connect()) as conn:
        if dispatcher:
            bind_dispatcher(conn, dispatcher)
        route = conn.execute("SELECT thread FROM dispatcher").fetchone()
    print(f"dispatcher: {route['thread'] if route else 'unbound (operator bind-dispatcher to enable handoffs)'}")
    provisional_bindings = {
        role: RoleBinding(
            thread_id="",
            pane="",
            worktree=role_worktree_paths[role],
            control_socket=str(role_control_sockets[role]) if runtime.uses_control_socket else "",
        )
        for role in roles
    }
    write_team_config(
        config_path,
        runtime_dir,
        endpoint,
        provisional_bindings,
        role_yolo,
        role_profile,
        role_launch_options,
        role_scratchpad_values,
        force=True,
        agent_runtime=agent_runtime,
        acp_tui_bin=acp_tui_bin,
        acp_agent_command=acp_agent_command,
        acp_provider=acp_provider,
    )
    write_role_env_files(config_path, provisional_bindings)
    write_role_scratchpads(config_path, initial_goal=goal)

    operator_command = control_agent_shell_command(
        agent_runtime,
        codex_bin,
        acp_tui_bin,
        acp_agent_command,
        project_root,
        config_path,
        operator_control_socket,
    )
    operator_pane, operator_started = ensure_control_plane_window(
        tmux_bin, session, project_root, control_window, operator_command, enable_truecolor=enable_truecolor
    )
    operator = operator_config(
        operator_pane,
        agent_runtime if operator_started else None,
        operator_control_socket,
        control_window,
    )
    if runtime.uses_control_socket and operator_started:
        operator = initialize_acp_control_agent(
            operator,
            operator_control_socket,
            config_path,
            acp_initial_config,
        )
    if start_app_server and runtime.uses_app_server:
        for command in app_server_tmux_commands(tmux_bin, codex_bin, session, endpoint, project_root, shared_dirs):
            run(command, check=True)

    if runtime.uses_app_server:
        wait_for_app_server(endpoint, timeout=20.0)
        if start_app_server:
            trust_server_worktrees(endpoint, list(role_worktree_paths.values()))
        role_bindings = start_role_panes_and_discover_threads(
            tmux_bin,
            codex_bin,
            session,
            endpoint,
            project_root,
            config_path,
            roles,
            role_worktree_paths,
            agent_layout,
            agents_window,
            role_yolo,
            role_profile,
            role_launch_options,
        )
    else:
        role_bindings = start_acp_role_panes(
            tmux_bin,
            acp_tui_bin,
            acp_agent_command,
            session,
            config_path,
            roles,
            role_worktree_paths,
            role_control_sockets,
            agent_layout,
            agents_window,
            acp_initial_config,
            role_launch_options,
        )
    write_team_config(
        config_path,
        runtime_dir,
        endpoint,
        role_bindings,
        role_yolo,
        role_profile,
        role_launch_options,
        role_scratchpad_values,
        force=True,
        operator=operator,
        agent_runtime=agent_runtime,
        acp_tui_bin=acp_tui_bin,
        acp_agent_command=acp_agent_command,
        acp_provider=acp_provider,
    )
    write_role_env_files(config_path, role_bindings)
    bound_store = Store(load_config(config_path))
    with closing(bound_store.connect()) as conn:
        bound_store.sync_roles(conn, bound_store.config.roles.values())
        if runtime.uses_app_server and len(roles) > 1:
            heartbeat(conn)
    write_role_scratchpads(config_path, initial_goal=goal)

    if start_dashboard:
        ensure_dashboard_pane(tmux_bin, operator_pane, project_root, config_path)
    if runtime.uses_app_server and (len(roles) > 1 or managed or start_dashboard):
        target = f"{session}:{DEFAULT_APP_SERVER_WINDOW}" if start_app_server else None
        run(
            permission_monitor_command(
                tmux_bin,
                config_path,
                endpoint,
                role_bindings,
                role_launch_options,
                target,
                observe_settings=start_dashboard,
            ),
            check=True,
        )
    if watchdog_command:
        ensure_team_watchdog(config_path, watchdog_command)
    if goal:
        send_initial_goal(config_path, goal)

    return BootstrapResult(
        session=session,
        endpoint=endpoint,
        config_path=config_path,
        agent_runtime=agent_runtime,
        role_threads={role: binding.thread_id for role, binding in role_bindings.items()},
        role_sessions={role: binding.session_id for role, binding in role_bindings.items()},
        role_panes={role: binding.pane for role, binding in role_bindings.items()},
    )


def dry_run_tmux_commands(
    tmux_bin: str,
    codex_bin: str,
    acp_tui_bin: str,
    acp_agent_command: str,
    session: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    role_bindings: dict[str, RoleBinding],
    *,
    start_app_server: bool,
    agent_layout: str,
    control_window: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: dict[str, RoleLaunchOptions],
    enable_truecolor: bool,
    agent_runtime: str,
    operator_control_socket: Path,
    shared_dirs: tuple[Path, ...] = (),
    start_dashboard: bool = True,
) -> list[list[str]]:
    control_command = control_agent_shell_command(
        agent_runtime,
        codex_bin,
        acp_tui_bin,
        acp_agent_command,
        project_root,
        config_path,
        operator_control_socket,
    )
    commands: list[list[str]] = [
        control_plane_session_command(
            tmux_bin, session, project_root, control_window, control_command, enable_truecolor
        )
    ]
    if enable_truecolor:
        commands.extend(session_truecolor_tmux_commands(tmux_bin, session))
    if start_app_server and agent_runtime == "codex":
        commands.append(
            new_window_command(
                tmux_bin,
                session,
                DEFAULT_APP_SERVER_WINDOW,
                project_root,
                app_server_shell_command(codex_bin, endpoint, shared_dirs),
            )
        )
    for index, role in enumerate(role_bindings):
        pane = role_bindings[role].pane
        worktree = role_bindings[role].worktree
        if agent_runtime == "acp":
            spawn_command = acp_role_spawn_command(
                tmux_bin,
                acp_tui_bin,
                acp_agent_command,
                session,
                worktree,
                config_path,
                role,
                role_bindings[role].control_socket,
                index,
                agent_layout,
                agents_window,
            )
        else:
            spawn_command = role_spawn_command(
                tmux_bin,
                codex_bin,
                session,
                endpoint,
                worktree,
                config_path,
                role,
                index,
                agent_layout,
                agents_window,
                role_yolo,
                role_profile,
                role_launch_options.get(role, RoleLaunchOptions()),
            )
        commands.append(spawn_command)
        if agent_layout == "grouped" and index == 0:
            commands.extend(configure_agent_window_commands(tmux_bin, session, agents_window))
        commands.extend(label_role_pane_commands(tmux_bin, pane, role))
        if agent_layout == "grouped" and index > 0:
            commands.extend(select_tiled_layout_commands(tmux_bin, session, agents_window))
    if agent_runtime == "codex" and (
        len(role_bindings) > 1 or start_dashboard or any(o.balanced for o in role_launch_options.values())
    ):
        target = f"{session}:{DEFAULT_APP_SERVER_WINDOW}" if start_app_server else None
        commands.append(
            permission_monitor_command(
                tmux_bin,
                config_path,
                endpoint,
                role_bindings,
                role_launch_options,
                target,
                observe_settings=start_dashboard,
            )
        )
    if start_dashboard:
        commands.append(dashboard_split_command(tmux_bin, f"{session}:{control_window}", project_root, config_path))
    return commands


def session_truecolor_tmux_commands(tmux_bin: str, session: str) -> list[list[str]]:
    return [
        [tmux_bin, "set-option", "-t", session, "default-terminal", "tmux-256color"],
        [tmux_bin, "set-option", "-as", "-t", session, "terminal-features", ",*:RGB"],
        [tmux_bin, "set-environment", "-t", session, "COLORTERM", "truecolor"],
        [tmux_bin, "set-environment", "-r", "-t", session, "NO_COLOR"],
    ]


def session_truecolor_fallback_command(tmux_bin: str, session: str) -> list[str]:
    return [tmux_bin, "set-option", "-as", "-t", session, "terminal-overrides", ",*:Tc"]


def configure_session_truecolor(tmux_bin: str, session: str) -> None:
    commands = session_truecolor_tmux_commands(tmux_bin, session)
    run(commands[0], check=False)
    feature_result = run(commands[1], check=False)
    if feature_result.returncode != 0:
        run(session_truecolor_fallback_command(tmux_bin, session), check=False)
    for command in commands[2:]:
        run(command, check=True)


def app_server_tmux_commands(
    tmux_bin: str,
    codex_bin: str,
    session: str,
    endpoint: str,
    project_root: Path,
    shared_dirs: tuple[Path, ...] = (),
) -> list[list[str]]:
    command = app_server_shell_command(codex_bin, endpoint, shared_dirs)
    if tmux_session_exists(tmux_bin, session):
        if tmux_window_exists(tmux_bin, session, DEFAULT_APP_SERVER_WINDOW):
            return []
        return [new_window_command(tmux_bin, session, DEFAULT_APP_SERVER_WINDOW, project_root, command)]
    return [app_server_new_session_command(tmux_bin, session, project_root, command)]


def ensure_control_plane_window(
    tmux_bin: str,
    session: str,
    project_root: Path,
    control_window: str,
    command: str,
    *,
    enable_truecolor: bool = True,
    adopt_current: bool = True,
    preferred_pane: str | None = None,
) -> tuple[str, bool]:
    if not tmux_session_exists(tmux_bin, session):
        run(
            control_plane_session_command(tmux_bin, session, project_root, control_window, command, enable_truecolor),
            check=True,
        )
        if enable_truecolor:
            configure_session_truecolor(tmux_bin, session)
        pane = first_pane_id(tmux_bin, f"{session}:{control_window}") or f"{session}:{control_window}"
        return pane, True

    if enable_truecolor:
        configure_session_truecolor(tmux_bin, session)
    if adopt_current and detect_current_tmux_session(tmux_bin) == session:
        current_window_id = detect_current_tmux_window_id(tmux_bin)
        if current_window_id:
            run([tmux_bin, "rename-window", "-t", current_window_id, control_window], check=True)
            pane = detect_current_tmux_pane_id(tmux_bin) or first_pane_id(tmux_bin, current_window_id)
            return pane or current_window_id, False

    if not tmux_window_exists(tmux_bin, session, control_window):
        run(new_window_command(tmux_bin, session, control_window, project_root, command), check=True)
        pane = first_pane_id(tmux_bin, f"{session}:{control_window}") or f"{session}:{control_window}"
        return pane, True
    target = f"{session}:{control_window}"
    rows = run(
        [tmux_bin, "list-panes", "-t", target, "-F", f"#{{pane_id}}\t#{{{DASHBOARD_PANE_OPTION}}}\t#{{pane_title}}"],
        check=True,
    ).stdout.splitlines()
    candidates = [
        pane for pane, marker, title in (row.split("\t", 2) for row in rows) if not marker and title != "tt-dashboard"
    ]
    if candidates:
        return preferred_pane if preferred_pane in candidates else candidates[0], False
    # The operator may have closed their pane while leaving the dashboard open.
    pane = run(
        [tmux_bin, "split-window", "-bdhP", "-F", "#{pane_id}", "-t", target, "-c", str(project_root), command],
        check=True,
    )
    return pane.stdout.strip(), True


def dashboard_argv(tmux_bin: str, config_path: Path) -> list[str]:
    # Use the interpreter that owns this installation, including in uv/pipx environments.
    return [
        sys.executable,
        "-I",
        "-m",
        "tmux_team.cli",
        "--config",
        str(config_path),
        "dashboard",
        "--tmux-bin",
        tmux_bin,
    ]


def dashboard_split_command(tmux_bin: str, target: str, root: Path, config_path: Path) -> list[str]:
    return [
        tmux_bin,
        "split-window",
        "-dhP",
        "-F",
        "#{pane_id}",
        "-t",
        target,
        "-c",
        str(root),
        *dashboard_argv(tmux_bin, config_path),
    ]


def ensure_dashboard_pane(tmux_bin: str, target: str, root: Path, config_path: Path) -> None:
    marker = str(config_path)
    panes = run(
        [
            tmux_bin,
            "list-panes",
            "-t",
            target,
            "-F",
            f"#{{pane_id}}\t#{{pane_dead}}\t#{{{DASHBOARD_PANE_OPTION}}}\t#{{pane_title}}",
        ],
        check=True,
    )
    for line in panes.stdout.splitlines():
        pane, dead, owner, title = line.split("\t", 3)
        if owner == marker or (not owner and title == "tt-dashboard"):
            if dead == "0":
                return
            run(
                [tmux_bin, "respawn-pane", "-t", pane, "-c", str(root), *dashboard_argv(tmux_bin, config_path)],
                check=True,
            )
            return
    pane = run(dashboard_split_command(tmux_bin, target, root, config_path), check=True).stdout.strip()
    run([tmux_bin, "set-option", "-p", "-t", pane, DASHBOARD_PANE_OPTION, marker], check=True)
    run([tmux_bin, "select-pane", "-t", pane, "-T", "tt-dashboard"], check=True)


def start_role_panes_and_discover_threads(
    tmux_bin: str,
    codex_bin: str,
    session: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    roles: tuple[str, ...],
    role_worktrees: dict[str, Path],
    agent_layout: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: dict[str, RoleLaunchOptions],
) -> dict[str, RoleBinding]:
    role_bindings: dict[str, RoleBinding] = {}
    if agent_layout == "grouped":
        prepare_grouped_agent_window(tmux_bin, session, agents_window)
    for index, role in enumerate(roles):
        launch_marker = f"tmux-team launch {secrets.token_hex(16)}"
        pane = ensure_role_pane(
            tmux_bin,
            codex_bin,
            session,
            endpoint,
            project_root,
            config_path,
            role_worktrees[role],
            role,
            index,
            agent_layout,
            agents_window,
            role_yolo,
            role_profile,
            role_launch_options.get(role, RoleLaunchOptions()),
            launch_marker=launch_marker,
        )
        try:
            thread_id = wait_for_role_thread(endpoint, launch_marker, timeout=20.0)
        except (AppServerError, BootstrapError, OSError) as exc:
            raise BootstrapError(f"could not bind Codex role {role!r} in pane {pane}: {exc}") from exc
        role_bindings[role] = RoleBinding(thread_id=thread_id, pane=pane, worktree=role_worktrees[role])
    return role_bindings


def start_acp_role_panes(
    tmux_bin: str,
    acp_tui_bin: str,
    acp_agent_command: str,
    session: str,
    config_path: Path,
    roles: tuple[str, ...],
    role_worktrees: dict[str, Path],
    role_sockets: dict[str, Path],
    agent_layout: str,
    agents_window: str,
    initial_config: tuple[str, ...] = (),
    role_launch_options: dict[str, RoleLaunchOptions] | None = None,
) -> dict[str, RoleBinding]:
    role_launch_options = role_launch_options or {}
    role_bindings: dict[str, RoleBinding] = {}
    if agent_layout == "grouped":
        prepare_grouped_agent_window(tmux_bin, session, agents_window)
    for index, role in enumerate(roles):
        result = run(
            acp_role_spawn_command(
                tmux_bin,
                acp_tui_bin,
                acp_agent_command,
                session,
                role_worktrees[role],
                config_path,
                role,
                str(role_sockets[role]),
                index,
                agent_layout,
                agents_window,
                print_pane=True,
            ),
            check=True,
        )
        pane = result.stdout.strip()
        if agent_layout == "grouped":
            if index == 0:
                configure_agent_window(tmux_bin, session, agents_window)
            else:
                for command in select_tiled_layout_commands(tmux_bin, session, agents_window):
                    run(command, check=False)
        if not pane:
            pane = (
                last_pane_id(tmux_bin, f"{session}:{agents_window}") or f"{session}:{agents_window}"
                if agent_layout == "grouped"
                else f"{session}:{tt_name(role)}"
            )
        label_role_pane(tmux_bin, pane, role)
        try:
            status = wait_for_acp_tui(role_sockets[role], timeout=30.0)
            session_id = str(status["sessionId"])
            config_snapshot = apply_acp_initial_config(
                role_sockets[role],
                session_id,
                initial_config,
            )
            send_control_request(
                role_sockets[role],
                {
                    "action": "prompt",
                    "sessionId": session_id,
                    "text": role_startup_prompt(
                        role,
                        agent_runtime="acp",
                        instruction_profile=role_launch_options.get(role, RoleLaunchOptions()).instruction_profile
                        or "guided",
                    ),
                    "priority": "normal",
                    "coalesceKey": "tmux-team-startup",
                },
            )
            time.sleep(3.0)
            status = wait_for_acp_tui(role_sockets[role], timeout=3.0)
            if status.get("sessionId") != session_id:
                raise ACPControlError("ACP session changed after startup prompt")
        except ACPControlError as exc:
            raise BootstrapError(f"ACP TUI role {role!r} did not start: {exc}") from exc
        role_bindings[role] = RoleBinding(
            thread_id="",
            pane=pane,
            worktree=role_worktrees[role],
            session_id=str(status.get("sessionId") or ""),
            control_socket=str(role_sockets[role]),
            resume_supported=status.get("resumeSupported") if isinstance(status.get("resumeSupported"), bool) else None,
            acp_config=config_snapshot["values"],
            acp_model=config_snapshot["model"],
            acp_effort=config_snapshot["effort"],
            acp_mode=config_snapshot["mode"],
        )
    return role_bindings


def operator_config(
    pane: str | None, agent_runtime: str | None, control_socket: Path, control_window: str = DEFAULT_CONTROL_WINDOW
) -> OperatorConfig:
    capabilities: dict[str, object] = {"control_window": control_window}
    if agent_runtime:
        capabilities["agent_runtime"] = agent_runtime
    if agent_runtime == "acp":
        capabilities["control_socket"] = str(control_socket)
    return OperatorConfig(pane=pane, capabilities=capabilities)


def initialize_acp_control_agent(
    operator: OperatorConfig,
    control_socket: Path,
    config_path: Path,
    initial_config: tuple[str, ...] = (),
) -> OperatorConfig:
    try:
        status = wait_for_acp_tui(control_socket, timeout=30.0)
        session_id = str(status["sessionId"])
        config_snapshot = apply_acp_initial_config(
            control_socket,
            session_id,
            initial_config,
        )
        send_control_request(
            control_socket,
            {
                "action": "prompt",
                "sessionId": session_id,
                "text": control_startup_prompt(config_path),
                "priority": "normal",
                "coalesceKey": "tmux-team-control-startup",
            },
        )
        time.sleep(3.0)
        status = wait_for_acp_tui(control_socket, timeout=3.0)
        if status.get("sessionId") != session_id:
            raise ACPControlError("ACP session changed after control startup prompt")
    except ACPControlError as exc:
        raise BootstrapError(f"ACP TUI control agent did not start: {exc}") from exc
    capabilities = dict(operator.capabilities)
    capabilities["runtime_session_id"] = str(status.get("sessionId") or "")
    capabilities["acp_config"] = dict(config_snapshot["values"])
    for key in ("model", "effort", "mode"):
        if config_snapshot[key] is not None:
            capabilities[f"acp_{key}"] = config_snapshot[key]
    if isinstance(status.get("resumeSupported"), bool):
        capabilities["acp_resume_supported"] = status["resumeSupported"]
    return OperatorConfig(pane=operator.pane, capabilities=capabilities)


def apply_acp_initial_config(
    socket_path: Path,
    session_id: str,
    assignments: tuple[str, ...],
) -> dict[str, object]:
    if not assignments:
        return {"values": (), "model": None, "effort": None, "mode": None}
    if not session_id:
        raise BootstrapError("ACP session did not report a session ID before initial configuration")
    response = send_control_request(socket_path, {"action": "configOptions", "sessionId": session_id})
    options = acp_config_options(response, session_id)
    for assignment in assignments:
        config_id, separator, raw_value = assignment.partition("=")
        if not separator or not config_id or not raw_value:
            raise BootstrapError("--acp-initial-config expects ID=VALUE")
        option = next((item for item in options if item.get("id") == config_id), None)
        if option is None:
            raise BootstrapError(f"ACP session does not advertise initial config option {config_id!r}")
        value: str | bool
        if option.get("type") == "boolean":
            normalized = raw_value.lower()
            if normalized not in {"true", "false"}:
                raise BootstrapError(f"ACP boolean initial config {config_id!r} expects true or false")
            value = normalized == "true"
        else:
            value = raw_value
        response = send_control_request(
            socket_path,
            {
                "action": "setConfig",
                "sessionId": session_id,
                "configId": config_id,
                "value": value,
            },
        )
        options = acp_config_options(response, session_id)
        confirmed = next((item.get("currentValue") for item in options if item.get("id") == config_id), None)
        if confirmed != value:
            raise BootstrapError(f"ACP session did not confirm initial config {config_id}={raw_value}")
    return {
        "values": tuple((str(option["id"]), option.get("currentValue")) for option in options),
        "model": first_acp_category_value(options, "model"),
        "effort": first_acp_category_value(options, "thought_level"),
        "mode": first_acp_category_value(options, "mode"),
    }


def acp_config_options(response: dict[str, object], session_id: str) -> list[dict[str, object]]:
    if response.get("sessionId") != session_id:
        raise BootstrapError("ACP initial config response reported a different session")
    raw_options = response.get("configOptions")
    if not isinstance(raw_options, list):
        raise BootstrapError("ACP session did not return config options")
    options = [item for item in raw_options if isinstance(item, dict) and isinstance(item.get("id"), str)]
    if len(options) != len(raw_options):
        raise BootstrapError("ACP session returned invalid config options")
    return options


def first_acp_category_value(options: list[dict[str, object]], category: str) -> str | bool | None:
    option = next((item for item in options if item.get("category") == category), None)
    return option.get("currentValue") if option is not None else None


def prepare_grouped_agent_window(tmux_bin: str, session: str, agents_window: str) -> None:
    if tmux_window_exists(tmux_bin, session, agents_window):
        raise BootstrapError(
            f"agent layout window already exists: {session}:{agents_window} "
            "(remove it or use --agent-layout separate-windows)"
        )


def ensure_role_pane(
    tmux_bin: str,
    codex_bin: str,
    session: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    role_worktree: Path,
    role: str,
    index: int,
    agent_layout: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: RoleLaunchOptions,
    *,
    launch_marker: str,
) -> str:
    spawn_command = role_spawn_command(
        tmux_bin,
        codex_bin,
        session,
        endpoint,
        role_worktree,
        config_path,
        role,
        index,
        agent_layout,
        agents_window,
        role_yolo,
        role_profile,
        role_launch_options,
        print_pane=True,
        launch_marker=launch_marker,
    )
    if agent_layout == "grouped":
        result = run(spawn_command, check=True)
        pane = result.stdout.strip()
        if index == 0:
            configure_agent_window(tmux_bin, session, agents_window)
        else:
            for command in select_tiled_layout_commands(tmux_bin, session, agents_window):
                run(command, check=True)
        if pane:
            label_role_pane(tmux_bin, pane, role)
            return pane
        pane = last_pane_id(tmux_bin, f"{session}:{agents_window}") or f"{session}:{agents_window}"
        label_role_pane(tmux_bin, pane, role)
        return pane

    role_window = tt_name(role)
    if tmux_window_exists(tmux_bin, session, role_window):
        command = role_shell_command(
            codex_bin,
            endpoint,
            role_worktree,
            config_path,
            role,
            role_yolo=role_yolo,
            role_profile=role_profile,
            role_launch_options=role_launch_options,
            launch_marker=launch_marker,
        )
        run(
            [tmux_bin, "respawn-window", "-k", "-t", f"{session}:{role_window}", "-c", str(role_worktree), command],
            check=True,
        )
        pane = first_pane_id(tmux_bin, f"{session}:{role_window}")
    else:
        result = run(spawn_command, check=True)
        pane = result.stdout.strip()
    if pane:
        label_role_pane(tmux_bin, pane, role)
        return pane
    return f"{session}:{role_window}"


def configure_agent_window(tmux_bin: str, session: str, agents_window: str) -> None:
    for command in configure_agent_window_commands(tmux_bin, session, agents_window):
        run(command, check=False)


def configure_agent_window_commands(tmux_bin: str, session: str, agents_window: str) -> list[list[str]]:
    target = f"{session}:{agents_window}"
    return [
        [tmux_bin, "set-window-option", "-t", target, "pane-border-status", "top"],
        [
            tmux_bin,
            "set-window-option",
            "-t",
            target,
            "pane-border-format",
            f"#{{pane_index}}: #{{{ROLE_PANE_OPTION}}}",
        ],
    ]


def select_tiled_layout_commands(tmux_bin: str, session: str, agents_window: str) -> list[list[str]]:
    return [[tmux_bin, "select-layout", "-t", f"{session}:{agents_window}", "tiled"]]


def label_role_pane(tmux_bin: str, pane: str, role: str) -> None:
    for command in label_role_pane_commands(tmux_bin, pane, role):
        run(command, check=False)


def label_role_pane_commands(tmux_bin: str, pane: str, role: str) -> list[list[str]]:
    return [
        [tmux_bin, "set-option", "-p", "-t", pane, ROLE_PANE_OPTION, role],
        [tmux_bin, "select-pane", "-t", pane, "-T", tt_name(role)],
    ]


def ensure_team_watchdog(config_path: Path, command: list[str]) -> None:
    store = Store(load_config(config_path))
    tick = "SELECT COALESCE(MAX(id),0) FROM events WHERE ref_id=? AND type='watchdog.runner_ran'"
    with closing(store.connect()) as conn:
        for runner in store.list_watchdog_runners(conn, limit=-1):
            state = watchdog_runner_display_state(runner, 60)
            if runner["name"] == TEAM_WATCHDOG and state in ("running", "paused", "stopped"):
                return
            if (
                state == "running"
                and not runner["scope_role"]
                and runner["delivery_method"] not in ("none", "report-only", "")
            ):
                return
        previous_tick = conn.execute(tick, (TEAM_WATCHDOG,)).fetchone()[0]
        run(command, check=True)
        deadline = time.monotonic() + 10
        while conn.execute(tick, (TEAM_WATCHDOG,)).fetchone()[0] == previous_tick:
            if time.monotonic() >= deadline:
                raise BootstrapError(
                    f"Watchdog {TEAM_WATCHDOG} did not record its first check. Inspect its pane in tt-watchdogs."
                )
            time.sleep(0.1)


def send_initial_goal(config_path: Path, goal: str) -> None:
    config = load_config(config_path)
    store = Store(config)
    with closing(store.connect()) as conn:
        message = store.create_message(
            conn,
            sender="operator",
            recipient="orchestrator",
            priority="normal",
            summary="initial team goal",
            body=goal,
            wake_method="auto",
        )
        result = TeamService(store).deliver_wake(conn, message.id, actor="operator", initial=True)
        if result is not None and not result.ok:
            raise BootstrapError(f"initial goal queued as {message.id}, but role wake failed: {result.details}")


def write_team_config(
    path: Path,
    runtime_dir: str,
    endpoint: str,
    role_bindings: dict[str, RoleBinding],
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: dict[str, RoleLaunchOptions],
    role_scratchpads: dict[str, str],
    *,
    force: bool,
    operator: OperatorConfig | None = None,
    agent_runtime: str = "codex",
    acp_tui_bin: str = "toad",
    acp_agent_command: str = "agent acp",
    acp_provider: str | None = None,
) -> None:
    if path.exists() and not force:
        raise BootstrapError(f"config already exists: {path} (use --force-config to replace)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_team_config(
            "tmux-team",
            runtime_dir,
            endpoint,
            role_bindings,
            role_yolo,
            role_profile,
            role_launch_options,
            role_scratchpads,
            operator=operator,
            agent_runtime=agent_runtime,
            acp_tui_bin=acp_tui_bin,
            acp_agent_command=acp_agent_command,
            acp_provider=acp_provider,
        ),
        encoding="utf-8",
    )


def write_role_env_files(config_path: Path, role_bindings: dict[str, RoleBinding]) -> None:
    roles_by_worktree: dict[Path, list[str]] = {}
    for role, binding in role_bindings.items():
        roles_by_worktree.setdefault(binding.worktree.resolve(), []).append(role)

    for role, binding in role_bindings.items():
        path = binding.worktree / ENV_FILE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"{CONFIG_PATH_ENV}={config_path}"]
        if len(roles_by_worktree[binding.worktree.resolve()]) == 1:
            lines.append(f"{ROLE_ENV}={role}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_role_scratchpads(config_path: Path, *, initial_goal: str | None) -> None:
    config = load_config(config_path)
    goal_summary = summarize_text(initial_goal)
    for role, role_config in config.roles.items():
        path = role_scratchpad_path(config, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            continue
        path.write_text(render_scratchpad_seed(config, role_config, goal_summary), encoding="utf-8")


def render_scratchpad_seed(config, role_config, goal_summary: str) -> str:
    runtime_session_id = role_config.capabilities.get("runtime_session_id")
    runtime_session = (
        f"ACP session: {runtime_session_id or 'unknown'}"
        if role_config.mode == "acp_tui"
        else f"Codex thread: {role_config.capabilities.get('codex_thread_id') or 'unknown'}"
    )
    pane = role_config.pane or "unknown"
    worktree = role_config.worktree or "unknown"
    return (
        f"# {role_config.name} Scratchpad\n\n"
        "Scratchpad memory preserves long-term goals across context compression, sleep/resume, and pane restarts. "
        "It is also an observability surface for this role, other agents, and the human overseer. "
        "Keep the most recent and important state at the top. Inbox messages remain authoritative for delivery.\n\n"
        "## Latest\n"
        f"Role: {role_config.name}\n"
        f"Worktree: {worktree}\n"
        "Commit: unknown\n"
        "Git status: unknown\n"
        "Active task: none yet\n"
        "Current blocker: none recorded\n"
        "Next action: read inbox before acting\n"
        f"Initial goal: {goal_summary or 'none recorded'}\n\n"
        "## Current State\n"
        "Running jobs: none recorded\n"
        "Owned reports/artifacts: none recorded\n"
        f"Runtime dir: {config.runtime_dir}\n"
        f"Pane: {pane}\n"
        f"{runtime_session}\n"
        "## Boundaries\n"
        "Do not launch: expensive, destructive, or external jobs unless explicitly instructed.\n"
        "Do not edit: outside this role's assigned worktree unless explicitly instructed.\n"
        "Do not sync unless: instructed by the orchestrator/operator or the task explicitly says so.\n\n"
        "## Stable Inputs\n"
        "Current stable commit: none recorded\n"
        "Dataset snapshot: none recorded\n"
        "Recently verified provider/router facts: none recorded\n\n"
        "## Next Action\n"
        "If woken with no new task: update this file only if state changed, then park.\n"
        "If current run finishes: record final result/artifact/blocker, then complete the inbox message.\n"
        "If blocker recurs: stop and report it to the orchestrator with evidence.\n"
    )


def render_team_config(
    team_name: str,
    runtime_dir: str,
    endpoint: str,
    role_bindings: dict[str, RoleBinding],
    role_yolo: bool = False,
    role_profile: str | None = None,
    role_launch_options: dict[str, RoleLaunchOptions] | None = None,
    role_scratchpads: dict[str, str] | None = None,
    operator: OperatorConfig | None = None,
    agent_runtime: str = "codex",
    acp_tui_bin: str = "toad",
    acp_agent_command: str = "agent acp",
    acp_provider: str | None = None,
) -> str:
    role_launch_options = role_launch_options or {}
    role_scratchpads = role_scratchpads or {}
    roles: dict[str, dict[str, object]] = {}
    for role, binding in role_bindings.items():
        launch_options = role_launch_options.get(role, RoleLaunchOptions())
        role_data: dict[str, object] = {
            "state": "active",
            "pane": binding.pane,
            "worktree": str(binding.worktree),
            "scratchpad": role_scratchpads.get(role, f".tmux-team/memory/{role}.md"),
            "instruction_profile": launch_options.instruction_profile or "guided",
        }
        runtime = agent_runtime_adapter(agent_runtime)
        if runtime.uses_control_socket:
            role_data.update(
                {
                    "mode": runtime.role_mode,
                    "notify_method": runtime.notify_method,
                    "control_socket": binding.control_socket,
                    "acp_tui_bin": acp_tui_bin,
                    "acp_agent_command": acp_agent_command,
                }
            )
            if binding.session_id:
                role_data["runtime_session_id"] = binding.session_id
            if binding.resume_supported is not None:
                role_data["acp_resume_supported"] = binding.resume_supported
            if acp_provider:
                role_data["acp_provider"] = acp_provider
            if binding.acp_config:
                role_data["acp_config"] = dict(binding.acp_config)
            if binding.acp_model is not None:
                role_data["acp_model"] = binding.acp_model
            if binding.acp_effort is not None:
                role_data["acp_effort"] = binding.acp_effort
            if binding.acp_mode is not None:
                role_data["acp_mode"] = binding.acp_mode
        else:
            role_data.update(
                {
                    "mode": runtime.role_mode,
                    "notify_method": runtime.notify_method,
                    "app_server_endpoint": endpoint,
                    "codex_thread_id": binding.thread_id,
                }
            )
            if role_yolo or launch_options.yolo:
                role_data["codex_yolo"] = True
            if launch_options.balanced:
                role_data["codex_balanced"] = True
            profile = launch_options.profile or role_profile
            if profile:
                role_data["codex_profile"] = profile
            if launch_options.model:
                role_data["codex_model"] = launch_options.model
            if launch_options.reasoning_effort:
                role_data["codex_reasoning_effort"] = launch_options.reasoning_effort
            if launch_options.config_overrides:
                role_data["codex_config"] = list(launch_options.config_overrides)
        roles[role] = role_data
    data: dict[str, object] = {"team": {"name": team_name, "runtime_dir": runtime_dir}, "roles": roles}
    operator_data = render_operator_config(operator)
    if operator_data:
        data["operator"] = operator_data
    return tomli_w.dumps(data)


def render_operator_config(operator: OperatorConfig | None) -> dict[str, object]:
    if operator is None:
        return {}
    data: dict[str, object] = dict(operator.capabilities)
    if operator.pane:
        data["pane"] = operator.pane
    if operator.codex_thread_id:
        data["codex_thread_id"] = operator.codex_thread_id
    return data


def wait_for_app_server(endpoint: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with AppServerClient(endpoint, timeout=1.0) as client:
                client.initialize()
            return
        except (AppServerError, OSError) as exc:
            last_error = exc
        time.sleep(0.2)
    raise BootstrapError(f"app-server did not become ready at {endpoint}: {last_error}")


def wait_for_role_thread(endpoint: str, launch_marker: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    with AppServerClient(endpoint, timeout=3.0) as client:
        client.initialize()
        while time.monotonic() < deadline:
            for thread_id in client.list_loaded_threads():
                try:
                    thread = client.read_thread(thread_id)
                except AppServerError:
                    continue
                preview = thread.get("preview")
                if (
                    thread.get("parentThreadId") is None
                    and thread.get("forkedFromId") is None
                    and isinstance(preview, str)
                    and (preview == launch_marker or preview.startswith(launch_marker + "\n"))
                ):
                    return thread_id
            time.sleep(0.2)
    raise BootstrapError("Codex role startup was not found in a loaded thread; inspect its tmux pane")


def wait_for_loaded_thread(endpoint: str, thread_id: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    with AppServerClient(endpoint, timeout=3.0) as client:
        client.initialize()
        while time.monotonic() < deadline:
            if thread_id in client.list_loaded_threads():
                return
            time.sleep(0.2)
    raise BootstrapError(f"Codex did not load saved thread {thread_id!r}; inspect its tmux pane")


def local_app_server_endpoint() -> str:
    socket_name = f"tmux-team-{secrets.token_hex(12)}.sock"
    directory = Path(tempfile.gettempdir())
    if len(os.fsencode(directory / socket_name)) >= 104:
        directory = Path("/tmp")
    return f"unix://{directory / socket_name}"


def detect_current_tmux_session(tmux_bin: str = "tmux") -> str | None:
    if "TMUX" not in os.environ:
        return None
    if shutil.which(tmux_bin) is None:
        return None
    result = run([tmux_bin, "display-message", "-p", "#{session_name}"], check=False)
    if result.returncode != 0:
        return None
    session = result.stdout.strip()
    return session or None


def detect_current_tmux_window_id(tmux_bin: str = "tmux") -> str | None:
    if "TMUX" not in os.environ:
        return None
    if shutil.which(tmux_bin) is None:
        return None
    result = run([tmux_bin, "display-message", "-p", "#{window_id}"], check=False)
    if result.returncode != 0:
        return None
    window_id = result.stdout.strip()
    return window_id or None


def detect_current_tmux_pane_id(tmux_bin: str = "tmux") -> str | None:
    if "TMUX" not in os.environ:
        return None
    if shutil.which(tmux_bin) is None:
        return None
    result = run([tmux_bin, "display-message", "-p", "#{pane_id}"], check=False)
    if result.returncode != 0:
        return None
    pane_id = result.stdout.strip()
    return pane_id or None


def tmux_session_exists(tmux_bin: str, session: str) -> bool:
    return run([tmux_bin, "has-session", "-t", session], check=False).returncode == 0


def tmux_window_exists(tmux_bin: str, session: str, window: str) -> bool:
    return (
        run([tmux_bin, "list-windows", "-t", session, "-F", "#{window_name}"], check=False)
        .stdout.splitlines()
        .count(window)
        > 0
    )


def new_window_command(
    tmux_bin: str,
    session: str,
    window: str,
    cwd: Path,
    command: str,
    *,
    print_pane: bool = False,
) -> list[str]:
    command_args = [tmux_bin, "new-window"]
    if print_pane:
        command_args.extend(["-P", "-F", "#{pane_id}"])
    command_args.extend(["-t", session, "-n", window, "-c", str(cwd), command])
    return command_args


def split_window_command(
    tmux_bin: str,
    target: str,
    cwd: Path,
    command: str,
    *,
    print_pane: bool = False,
) -> list[str]:
    command_args = [tmux_bin, "split-window"]
    if print_pane:
        command_args.extend(["-P", "-F", "#{pane_id}"])
    command_args.extend(["-t", target, "-c", str(cwd), command])
    return command_args


def app_server_new_session_command(
    tmux_bin: str,
    session: str,
    cwd: Path,
    command: str,
) -> list[str]:
    return [tmux_bin, "new-session", "-d", "-s", session, "-n", DEFAULT_APP_SERVER_WINDOW, "-c", str(cwd), command]


def control_plane_session_command(
    tmux_bin: str,
    session: str,
    cwd: Path,
    window: str,
    command: str,
    enable_truecolor: bool = True,
) -> list[str]:
    if enable_truecolor:
        # The first pane starts before its session environment can be configured.
        command = f"env -u NO_COLOR TERM=tmux-256color COLORTERM=truecolor {command}"
    return [tmux_bin, "new-session", "-d", "-s", session, "-n", window, "-c", str(cwd), command]


def control_agent_shell_command(
    agent_runtime: str,
    codex_bin: str,
    acp_tui_bin: str,
    acp_agent_command: str,
    project_root: Path,
    config_path: Path,
    control_socket: Path,
) -> str:
    if agent_runtime == "acp":
        return acp_control_shell_command(
            acp_tui_bin,
            acp_agent_command,
            project_root,
            config_path,
            control_socket,
        )
    return codex_control_shell_command(codex_bin, project_root, config_path)


def codex_control_shell_command(codex_bin: str, project_root: Path, config_path: Path) -> str:
    codex_args = [
        "env",
        f"{CONFIG_PATH_ENV}={config_path}",
        codex_bin,
        "--cd",
        str(project_root),
        control_startup_prompt(config_path),
    ]
    command = f"cd {shlex.quote(str(project_root))} && {' '.join(shlex.quote(part) for part in codex_args)}"
    if matching_projects([project_root], "trusted_roots"):
        prepare = shlex.join([sys.executable, "-I", "-m", "tmux_team.codex_trust", codex_bin, str(project_root)])
        command = f"{prepare} && {command}"
    return keep_open_command(command, DEFAULT_CONTROL_WINDOW)


def acp_control_shell_command(
    acp_tui_bin: str,
    acp_agent_command: str,
    project_root: Path,
    config_path: Path,
    control_socket: Path,
) -> str:
    tui_args = [
        acp_tui_bin,
        "acp",
        "--project-dir",
        str(project_root),
        "--title",
        "tmux-team control",
        "--control-socket",
        str(control_socket),
        "--compact-ui",
        acp_agent_command,
    ]
    env_args = ["env", f"{CONFIG_PATH_ENV}={config_path}", *tui_args]
    command = f"cd {shlex.quote(str(project_root))} && {' '.join(shlex.quote(part) for part in env_args)}"
    return keep_open_command(command, DEFAULT_CONTROL_WINDOW)


def control_startup_prompt(config_path: Path) -> str:
    return (
        "You are the tmux-team operator control agent in `tt-control`.\n"
        "Use the start-tmux-team skill now and read its invariants before operating the team.\n"
        f"The active config is `{config_path}` and is also available through TMUX_TEAM_CONFIG.\n"
        "You are not a managed role. Use `tmux-team status`, `tmux-team send`, and `tmux-team sleep` "
        "to supervise the team when the human asks. On review, check obligation owners and review times, watchdog "
        "status and last tick, and trace missed wakes. Send corrections through the ordinary orchestrator inbox "
        "command with current permissions. A denied wake after enqueue is retryable by the delivery watchdog. "
        "Use the returned message ID to trace it. Verify the "
        "result in durable state. For an external decision or team completion, check the launcher's handoff receipt "
        "with `tmux-team operator show` before declaring a pause healthy. Do not claim role inbox work unless "
        "explicitly instructed.\n"
    )


def coordination_roots(runtime_dir: Path, project_root: Path) -> tuple[Path, ...]:
    runtime_dir = runtime_dir.resolve()
    project_root = project_root.resolve()
    if any(
        path.is_relative_to(runtime_dir) for path in (project_root, Path.home(), Path(tempfile.gettempdir()).resolve())
    ):
        raise BootstrapError("Balanced permissions require a dedicated team runtime directory")
    memory = project_root / ".tmux-team" / "memory"
    if memory.resolve() != memory:
        raise BootstrapError("Balanced permissions require a project-local team memory directory")
    return (runtime_dir, memory)


def trust_server_worktrees(endpoint: str, paths: list[Path]) -> None:
    targets = matching_projects(paths, "trusted_roots")
    if targets:
        with AppServerClient(endpoint) as client:
            client.initialize()
            apply_project_trust(client, targets)


def permission_monitor_command(
    tmux_bin, config_path, endpoint, bindings, options, target=None, *, observe_settings=False
):
    roles = [role for role in bindings if options.get(role, RoleLaunchOptions()).balanced]
    args = [sys.executable, "-I", "-m", "tmux_team.codex_monitor", str(config_path), endpoint]
    args.extend(f"{bindings[role].thread_id}={role}" for role in roles)
    if observe_settings:
        for role, binding in bindings.items():
            if role not in roles:
                args.extend(["--observe-only", f"{binding.thread_id}={role}"])
    fallback = bindings[roles[0]] if roles else next(iter(bindings.values()))
    return [tmux_bin, "split-window", "-d", "-t", target or fallback.pane, shlex.join(args)]


def app_server_shell_command(codex_bin: str, endpoint: str, shared_dirs: tuple[Path, ...] = ()) -> str:
    args = [codex_bin]
    if shared_dirs:
        args.extend(["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(list(map(str, shared_dirs)))])
    args.extend(["app-server", "--listen", endpoint])
    return keep_open_command(
        shlex.join(args),
        DEFAULT_APP_SERVER_WINDOW,
    )


def acp_role_shell_command(
    acp_tui_bin: str,
    acp_agent_command: str,
    project_root: Path,
    config_path: Path,
    role: str,
    control_socket: str,
    session_id: str | None = None,
) -> str:
    tui_args = [
        acp_tui_bin,
        "acp",
        "--project-dir",
        str(project_root),
        "--title",
        f"tmux-team: {role}",
        "--control-socket",
        control_socket,
        "--compact-ui",
    ]
    if session_id:
        tui_args.extend(["--session-id", session_id])
    tui_args.append(acp_agent_command)
    env_args = ["env", f"{CONFIG_PATH_ENV}={config_path}", f"{ROLE_ENV}={role}", *tui_args]
    command = f"cd {shlex.quote(str(project_root))} && {' '.join(shlex.quote(part) for part in env_args)}"
    return keep_open_command(command, "ACP TUI role")


def role_shell_command(
    codex_bin: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    role: str,
    *,
    thread_id: str | None = None,
    role_yolo: bool = False,
    role_profile: str | None = None,
    role_launch_options: RoleLaunchOptions | None = None,
    launch_marker: str | None = None,
) -> str:
    role_launch_options = role_launch_options or RoleLaunchOptions()
    profile = role_launch_options.profile or role_profile
    codex_args = [codex_bin]
    if thread_id:
        codex_args.append("resume")
    if profile:
        codex_args.extend(["--profile", profile])
    if thread_id is None and (role_yolo or role_launch_options.yolo):
        codex_args.append("--dangerously-bypass-approvals-and-sandbox")
    elif thread_id is None and role_launch_options.balanced:
        codex_args.append("--approve-for-me")
    if role_launch_options.model:
        codex_args.extend(["--model", role_launch_options.model])
    if role_launch_options.reasoning_effort:
        codex_args.extend(["-c", f"model_reasoning_effort={json.dumps(role_launch_options.reasoning_effort)}"])
    for override in role_launch_options.config_overrides:
        if thread_id and is_codex_permission_override(override):
            continue
        codex_args.extend(["-c", override])
    codex_args.extend(["--cd", str(project_root)])
    codex_args.extend(["--remote", endpoint])
    if thread_id:
        codex_args.append(thread_id)
    else:
        prompt = role_startup_prompt(role, instruction_profile=role_launch_options.instruction_profile or "guided")
        if role_launch_options.balanced:
            prompt += (
                "\nIf Codex declines an action, continue in scope and coordinate a bounded alternative "
                "with your supervisor. Check job ownership and the authorized resource budget before "
                "submitting, resizing, or cancelling cluster work. A declined action must not be replayed "
                "under another role's privileges."
            )
        codex_args.append(f"{launch_marker}\n{prompt}" if launch_marker else prompt)
    env_args = ["env", f"{CONFIG_PATH_ENV}={config_path}", f"{ROLE_ENV}={role}", *codex_args]
    command = f"cd {shlex.quote(str(project_root))} && {' '.join(shlex.quote(part) for part in env_args)}"
    return keep_open_command(command, "role TUI")


def is_codex_permission_override(override: str) -> bool:
    root_key = override.partition("=")[0].split(".", 1)[0].strip().strip("\"'")
    return root_key in CODEX_RESUME_PERMISSION_KEYS


def role_startup_prompt(
    role: str,
    agent_runtime: str = "codex",
    instruction_profile: str = "guided",
) -> str:
    instruction_profile = normalize_instruction_profile(instruction_profile)
    if normalize_agent_runtime(agent_runtime) == "acp":
        agent_description = "ACP TUI"
        shell_description = "ACP agent tool shells"
        wake_description = "control-socket wake"
    else:
        agent_description = "Codex"
        shell_description = "Codex tool shells"
        wake_description = "app-server wake"
    if instruction_profile == "compact":
        return (
            f"You are the `{role}` role in a tmux-team managed {agent_description} team. "
            f"Role contract: {ROLE_CONTRACT_VERSION}; instruction profile: compact.\n"
            "Use the start-tmux-team skill now and read its invariants before acting. This skill load is mandatory.\n"
            f"Load durable state with `tmux-team memory show --role {role}`, then drain work with "
            f"`tmux-team inbox next --role {role}`. Ack claimed work, obey scratchpad boundaries, work only from "
            "the role worktree, update memory only for material durable changes, and complete concisely. Return "
            "delegated results once with `--reply-to-sender`. When no work remains, end the turn and wait for "
            f"{wake_description}; do not poll or invent work.\n"
            f"{orchestrator_unblock_first_guidance(role)}"
            f"{supervision_guidance(role)}"
        )
    return (
        f"You are the `{role}` role in a tmux-team managed {agent_description} team.\n"
        f"tmux-team role contract version: {ROLE_CONTRACT_VERSION}; instruction profile: guided.\n"
        "Use the start-tmux-team skill now. Read its invariants before acting. This skill load is mandatory.\n"
        f"Use the explicit role commands below. Short commands may work when role discovery succeeds, but {shell_description} do not always inherit TMUX_TEAM_ROLE and shared worktrees are ambiguous.\n"
        "Startup loop:\n"
        f"1. Run `tmux-team memory show --role {role}` to load durable role state.\n"
        "2. Append memory only for high-value durable changes: new active task, changed boundary, blocker, long-running work, final result, or next action. Do not append routine startup/parking/status chatter.\n"
        f"3. Run `tmux-team inbox next --role {role}`.\n"
        f"4. If there is no pending message, park and wait for {wake_description}. Do not invent work.\n"
        "5. If a message exists, ack it, compare it against scratchpad boundaries, do the work, update scratchpad only if durable state changed materially, then complete it concisely.\n"
        f"{orchestrator_unblock_first_guidance(role)}"
        f"{supervision_guidance(role)}"
        f"Use `tmux-team inbox ack <message-id> --role {role}` and `tmux-team inbox complete <message-id> --role {role} ...` for the claimed message.\n"
        "Use `--reply-to-sender` for delegated work results, but not for pure acknowledgement loops.\n"
        "After dispatching delegated work, end the turn and rely on wake delivery; do not poll the inbox.\n"
    )


def role_resume_prompt(role: str, instruction_profile: str = "guided") -> str:
    instruction_profile = normalize_instruction_profile(instruction_profile)
    return (
        f"You are resuming the `{role}` role in a tmux-team managed Codex team after sleep.\n"
        f"tmux-team role contract version: {ROLE_CONTRACT_VERSION}; instruction profile: {instruction_profile}.\n"
        "Use the start-tmux-team skill if the operating framework is not already loaded in this context; skill loading remains mandatory on a fresh context.\n"
        f"Run `tmux-team memory show --role {role}` to reload durable role state, then `tmux-team inbox next --role {role}`.\n"
        "If there is no pending message, park and wait for app-server wake. Do not invent work.\n"
        f"{orchestrator_unblock_first_guidance(role)}"
        f"{supervision_guidance(role)}"
    )


def supervision_guidance(role: str) -> str:
    follow_up = (
        f"Before parking with a promised follow-up, check `tmux-team obligation list --role {role}`. "
        "Start or update one obligation with its goal and next update. For an external decision, pause it with "
        "a reason and review time. Close it with evidence when resolved. Keep one-shot steps as inbox todos.\n"
        "Link the action with obligation start --task MESSAGE --next-update-in DURATION. "
        "Before parking on a running process, verify that its exit will trigger the next authorized step on success "
        "and return the failing step to its owner on error. Record the owner and fallback checkpoint. "
        "If an exit trigger is unavailable, keep an owner watching the process through its exit. "
        "Keep investigating safe alternatives while a risky action is on hold.\n"
    )
    if role == "orchestrator":
        follow_up += (
            "After delegating across roles, own the outstanding integration or acceptance checkpoint. "
            "Use send --related-to MESSAGE for child assignments. Use supervision wait for a confirmed external "
            "dependency and supervision close with acceptance evidence for a finished outcome. "
            "Trace any returned handoff notice and resolve failed delivery or missed pickup yourself. "
            "Check the delivery watchdog for unattended work when supervision is enabled. "
            "Check the assignment and its referenced decisions before escalating. If a recorded decision covers "
            "the action, cite it and continue. Otherwise name the precise missing authority or information and who owns it. "
            "When work needs an external decision, record one `milestone add --team --kind blocker` with the exact "
            "question, evidence and --ref ASSIGNMENT before parking. At final handoff use --team --kind completion "
            "--ref CLOSED_ROOT. Verify the "
            "dispatcher receipt via `tmux-team operator show` and escalate a missing route to tt-control. "
            "A queued handoff grants no approval.\n"
        )
    return follow_up


def normalize_instruction_profile(value: str) -> str:
    normalized = value.strip().lower()
    if normalized not in INSTRUCTION_PROFILES:
        raise BootstrapError(f"instruction profile must be one of: {', '.join(INSTRUCTION_PROFILES)}")
    return normalized


def orchestrator_unblock_first_guidance(role: str) -> str:
    if role != "orchestrator":
        return ""
    return (
        "Orchestrator unblock-first rule: when new operator or role information can safely unblock another role's setup, "
        "send a bounded gated handoff promptly before local review or bookkeeping. State any hold condition clearly, "
        "continue validation, then send approve/cancel/update follow-up.\n"
    )


def ensure_start_skill_available(codex_bin: str = "codex") -> None:
    skill_path = codex_home() / "skills" / "start-tmux-team" / "SKILL.md"
    if skill_path.exists():
        return
    if codex_plugin_skill_enabled(codex_bin):
        return
    raise BootstrapError(
        "start-tmux-team Codex skill is not installed in CODEX_HOME. "
        "Install the tmux-team Codex plugin with "
        "`codex plugin marketplace add PheelaV/tmux-team --ref main` and "
        "`codex plugin add tmux-team@tmux-team`, or install the legacy skill with "
        f"`just install-skill` from a tmux-team checkout into {skill_path.parent}"
    )


def codex_plugin_skill_enabled(codex_bin: str = "codex") -> bool:
    try:
        result = subprocess.run(
            [codex_bin, "plugin", "list", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return False
    installed = payload.get("installed", []) if isinstance(payload, dict) else []
    return any(
        isinstance(plugin, dict)
        and plugin.get("name") == "tmux-team"
        and plugin.get("installed") is True
        and plugin.get("enabled") is True
        for plugin in installed
    )


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def keep_open_command(command: str, label: str) -> str:
    script = (
        f"{command}\n"
        "status=$?\n"
        f"printf '\\n[tmux-team] {label} exited with status %s. Shell left open for inspection.\\n' \"$status\"\n"
        'exec "${SHELL:-/bin/sh}"\n'
    )
    shell = "bash" if shutil.which("bash") else "sh"
    return f"{shell} -lc {shlex.quote(script)}"


def role_spawn_command(
    tmux_bin: str,
    codex_bin: str,
    session: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    role: str,
    index: int,
    agent_layout: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: RoleLaunchOptions,
    *,
    print_pane: bool = False,
    launch_marker: str | None = None,
) -> list[str]:
    command = role_shell_command(
        codex_bin,
        endpoint,
        project_root,
        config_path,
        role,
        role_yolo=role_yolo,
        role_profile=role_profile,
        role_launch_options=role_launch_options,
        launch_marker=launch_marker,
    )
    return role_pane_spawn_command(
        tmux_bin, session, project_root, role, index, agent_layout, agents_window, command, print_pane=print_pane
    )


def acp_role_spawn_command(
    tmux_bin: str,
    acp_tui_bin: str,
    acp_agent_command: str,
    session: str,
    project_root: Path,
    config_path: Path,
    role: str,
    control_socket: str,
    index: int,
    agent_layout: str,
    agents_window: str,
    session_id: str | None = None,
    *,
    print_pane: bool = False,
) -> list[str]:
    command = acp_role_shell_command(
        acp_tui_bin,
        acp_agent_command,
        project_root,
        config_path,
        role,
        control_socket,
        session_id,
    )
    return role_pane_spawn_command(
        tmux_bin, session, project_root, role, index, agent_layout, agents_window, command, print_pane=print_pane
    )


def role_resume_spawn_command(
    tmux_bin: str,
    codex_bin: str,
    session: str,
    endpoint: str,
    project_root: Path,
    config_path: Path,
    role: str,
    thread_id: str,
    index: int,
    agent_layout: str,
    agents_window: str,
    role_yolo: bool,
    role_profile: str | None,
    role_launch_options: RoleLaunchOptions,
    *,
    print_pane: bool = False,
) -> list[str]:
    command = role_shell_command(
        codex_bin,
        endpoint,
        project_root,
        config_path,
        role,
        thread_id=thread_id,
        role_yolo=role_yolo,
        role_profile=role_profile,
        role_launch_options=role_launch_options,
    )
    return role_pane_spawn_command(
        tmux_bin, session, project_root, role, index, agent_layout, agents_window, command, print_pane=print_pane
    )


def role_pane_spawn_command(
    tmux_bin: str,
    session: str,
    project_root: Path,
    role: str,
    index: int,
    agent_layout: str,
    agents_window: str,
    command: str,
    *,
    print_pane: bool = False,
) -> list[str]:
    if agent_layout == "grouped":
        if index == 0:
            return new_window_command(tmux_bin, session, agents_window, project_root, command, print_pane=print_pane)
        return split_window_command(
            tmux_bin, f"{session}:{agents_window}", project_root, command, print_pane=print_pane
        )
    return new_window_command(tmux_bin, session, tt_name(role), project_root, command, print_pane=print_pane)


def first_pane_id(tmux_bin: str, target: str) -> str:
    result = run([tmux_bin, "list-panes", "-t", target, "-F", "#{pane_id}"], check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.splitlines()[0] if result.stdout.splitlines() else ""


def last_pane_id(tmux_bin: str, target: str) -> str:
    result = run([tmux_bin, "list-panes", "-t", target, "-F", "#{pane_id}"], check=False)
    if result.returncode != 0:
        return ""
    panes = result.stdout.splitlines()
    return panes[-1] if panes else ""


def run(command: list[str], check: bool) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if check and result.returncode != 0:
        raise BootstrapError(
            f"command failed: {shlex.join(command)}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def parse_roles(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_ROLES
    roles = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not roles:
        raise BootstrapError("role list is empty")
    for role in roles:
        if not role.replace("-", "").replace("_", "").isalnum():
            raise BootstrapError(f"invalid role name: {role}")
    return roles


def validate_role_launch_options(roles: tuple[str, ...], options: dict[str, RoleLaunchOptions]) -> None:
    unknown = set(options) - set(roles)
    if unknown:
        raise BootstrapError(f"Codex launch options specified for unknown role(s): {', '.join(sorted(unknown))}")


def validate_acp_launch_options(role_yolo: bool, options: dict[str, RoleLaunchOptions]) -> None:
    unsupported = [
        role
        for role, launch in options.items()
        if launch.model or launch.profile or launch.reasoning_effort or launch.config_overrides or launch.yolo
    ]
    if role_yolo or unsupported:
        suffix = f" for: {', '.join(sorted(unsupported))}" if unsupported else ""
        raise BootstrapError(
            "ACP runtimes do not interpret Codex launch options; put provider-specific flags in --acp-agent-command"
            + suffix
        )


def resolve_role_scratchpads(project_root: Path, roles: tuple[str, ...], overrides: dict[str, Path]) -> dict[str, str]:
    unknown = set(overrides) - set(roles)
    if unknown:
        raise BootstrapError(f"role memory specified for unknown role(s): {', '.join(sorted(unknown))}")
    scratchpads: dict[str, str] = {}
    for role in roles:
        raw_path = overrides.get(role)
        if raw_path is None:
            scratchpads[role] = f".tmux-team/memory/{role}.md"
            continue
        path = raw_path.expanduser()
        if not path.is_absolute():
            scratchpads[role] = str(path)
        else:
            scratchpads[role] = str(path.resolve())
    return scratchpads


def summarize_text(value: str | None, limit: int = 160) -> str:
    if not value:
        return ""
    summary = " ".join(value.split())
    if len(summary) <= limit:
        return summary
    return summary[: limit - 3].rstrip() + "..."


def prepare_role_worktrees(
    project_root: Path,
    roles: tuple[str, ...],
    overrides: dict[str, Path],
    *,
    create_missing_worktrees: bool,
    worktree_base_ref: str,
    allow_shared_worktree_groups: tuple[frozenset[str], ...],
    allow_dirty_roles: frozenset[str],
    dry_run: bool,
) -> tuple[dict[str, Path], list[list[str]]]:
    unknown = set(overrides) - set(roles)
    if unknown:
        raise BootstrapError(f"role worktree specified for unknown role(s): {', '.join(sorted(unknown))}")

    role_worktrees = {role: resolve_role_worktree(project_root, overrides.get(role)) for role in roles}
    validate_shared_worktrees(role_worktrees, set(overrides), allow_shared_worktree_groups)

    commands: list[list[str]] = []
    for role, worktree in role_worktrees.items():
        explicit = role in overrides
        if not explicit:
            continue
        if not worktree.exists():
            if not create_missing_worktrees:
                raise BootstrapError(f"worktree for role {role!r} does not exist: {worktree}")
            commands.append(["git", "-C", str(project_root), "worktree", "add", str(worktree), worktree_base_ref])
            if not dry_run:
                run(commands[-1], check=True)
            continue

        if not worktree.is_dir():
            raise BootstrapError(f"worktree for role {role!r} is not a directory: {worktree}")
        if dry_run:
            continue
        if not is_git_worktree(worktree):
            if create_missing_worktrees and not any(worktree.iterdir()):
                command = ["git", "-C", str(project_root), "worktree", "add", str(worktree), worktree_base_ref]
                commands.append(command)
                run(command, check=True)
                continue
            raise BootstrapError(f"worktree for role {role!r} is not a git worktree: {worktree}")
        if role not in allow_dirty_roles and has_dirty_tracked_files(worktree):
            raise BootstrapError(f"worktree for role {role!r} has dirty tracked files: {worktree}")

    return role_worktrees, commands


def resolve_role_worktree(project_root: Path, value: Path | None) -> Path:
    if value is None:
        return project_root
    worktree = value.expanduser()
    if not worktree.is_absolute():
        worktree = project_root / worktree
    return worktree.resolve()


def validate_shared_worktrees(
    role_worktrees: dict[str, Path],
    explicit_roles: set[str],
    allow_shared_worktree_groups: tuple[frozenset[str], ...],
) -> None:
    by_path: dict[Path, set[str]] = {}
    for role, worktree in role_worktrees.items():
        if role in explicit_roles:
            by_path.setdefault(worktree, set()).add(role)
    for worktree, shared_roles in by_path.items():
        if len(shared_roles) < 2:
            continue
        if any(shared_roles <= allowed for allowed in allow_shared_worktree_groups):
            continue
        roles = ", ".join(sorted(shared_roles))
        raise BootstrapError(
            f"roles share worktree {worktree}: {roles} "
            "(use --allow-shared-worktree ROLE,ROLE to allow this deliberately)"
        )


def is_git_worktree(path: Path) -> bool:
    result = run(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"], check=False)
    return result.returncode == 0 and result.stdout.strip() == "true"


def has_dirty_tracked_files(path: Path) -> bool:
    result = run(["git", "-C", str(path), "status", "--porcelain", "--untracked-files=no"], check=True)
    return bool(result.stdout.strip())


def dry_run_role_bindings(
    roles: tuple[str, ...],
    session: str,
    agent_layout: str,
    agents_window: str,
    role_worktrees: dict[str, Path],
    *,
    agent_runtime: str = "codex",
    role_control_sockets: dict[str, Path] | None = None,
) -> dict[str, RoleBinding]:
    role_control_sockets = role_control_sockets or {}
    bindings: dict[str, RoleBinding] = {}
    for index, role in enumerate(roles):
        pane = f"{session}:{agents_window}.{index}" if agent_layout == "grouped" else f"{session}:{tt_name(role)}"
        bindings[role] = RoleBinding(
            thread_id=f"dry-thread-{role}" if agent_runtime == "codex" else "",
            pane=pane,
            worktree=role_worktrees[role],
            session_id=f"dry-session-{role}" if agent_runtime == "acp" else "",
            control_socket=str(role_control_sockets.get(role, "")),
        )
    return bindings


def normalize_agent_runtime(value: str) -> str:
    return agent_runtime_adapter(value).name


def agent_runtime_adapter(value: str) -> AgentRuntimeAdapter:
    normalized = value.strip().lower().replace("_", "-")
    if normalized == "codex":
        return CODEX_RUNTIME
    if normalized == "acp":
        return ACP_RUNTIME
    raise BootstrapError(f"invalid agent runtime: {value} (expected codex or acp)")


def normalize_agent_layout(value: str) -> str:
    normalized = value.strip().lower().replace("_", "-")
    if normalized == "grouped":
        return "grouped"
    if normalized == "separate-windows":
        return "separate-windows"
    raise BootstrapError(f"invalid agent layout: {value} (expected grouped or separate-windows)")


def default_session_name(project_root: Path) -> str:
    name = project_root.resolve().name or "tmux-team"
    return tt_name("".join(char if char.isalnum() or char in ("-", "_") else "-" for char in name))


def tt_name(value: str) -> str:
    return value if value.startswith(TT_PREFIX) else f"{TT_PREFIX}{value}"
