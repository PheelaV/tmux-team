# Testing Strategy

`tmux-team` needs three separate test layers.

## 1. Unit Tests

Purpose: verify deterministic local behavior with no tmux, no Docker, no Codex, no network.

Run:

```bash
just test
```

Coverage target:

- config loading;
- SQLite schema and state transitions;
- message lifecycle;
- role state changes;
- stable commit lookup;
- CLI parsing for common commands;
- fake Codex app-server WebSocket delivery for `app-server-turn`.
- fake ACP TUI control-socket delivery for `control-socket`.

The app-server delivery unit test uses `socketpair()` and a fake WebSocket JSON-RPC server. It verifies queued and urgent
wakes without opening a network listener, starting Codex, or using credentials.

The ACP TUI unit tests exercise the versioned Unix-socket client, readiness/status handshake, structured errors, and
SQLite wake routing without starting Toad or a provider. They verify that task bodies stay out of wake prompts.
Runtime-switch tests mock Toad readiness and tmux respawn while verifying
capsule redaction, idle/cancel gates, TOML preservation, failure-to-draining
behavior, recovery prompts, and append-only session lineage.
The same test module covers live option formatting, grouped select and boolean
validation, exact `configOptions`/`setConfig` requests, authoritative
model-dependent full-state replacement, session identity checks, confirmed
TOML/SQLite persistence, partial-success lineage, CLI behavior, and
authorization.
ACP lifecycle tests verify exact-session command generation and identity checks, explicit handoff override, pending
work re-wake, capability refusal, quiescence rollback, and snapshot metadata.

Use `just live-demo-bootstrap` for native Codex and `just live-demo-acp-bootstrap <provider> <model>` for ACP.
Use `just live-demo-acp-start` after attaching to submit the same durable goal. Every provider runs against the
same public snapshot and deterministic verifier.

Real ACP tests are cost-gated and use explicit provider-specific model/effort/fast settings before the first startup
prompt. Install/authenticate the selected local adapter first, then run for example:

```bash
just live-demo-setup
TMUX_TEAM_RUN_LIVE_ACP=1 just live-demo-acp-bootstrap codex '<advertised-model-id>'
tmux attach -t tt-live-demo
just live-demo-acp-start
# after role work completes:
just live-demo-sleep
just live-demo-resume
just live-demo-verify
just live-demo-clean
```

Codex and Claude adapters are local stdio processes. The tests do not require an ACP service URL. The Claude demo
writes ignored `bypassPermissions` settings only into its disposable role worktrees; the Codex demo uses the explicit
`INITIAL_AGENT_MODE=agent-full-access` process setting. Choose a model advertised by the adapter. Codex defaults to
medium reasoning and fast mode off. Claude defaults to medium effort.
Record `codex --version`, `toad --version`, and the selected adapter version with each live result. Each ACP provider
uses the same public snapshot, durable orchestration flow, exact sleep/resume check, and deterministic verifier.
ACP startup prompts must settle before the goal is released. The demo waits up to 180 seconds by default because adapter
startup and first skill loading vary by provider; override `LIVE_DEMO_ACP_STARTUP_TIMEOUT` when needed.
The ACP matrix uses the `compact` instruction profile by default so capable providers do not receive an unnecessarily
repeated startup runbook. Override `LIVE_DEMO_ACP_INSTRUCTION_PROFILE=guided` to exercise the expanded profile.

## 2. Deterministic Fake-Agent Smoke Test

Purpose: verify the tmux-backed control plane with fake deterministic agents.

Run locally:

```bash
just integration-test
just bootstrap-layout-smoke-test
just smoke-test
just one-based-index-smoke-test
just reviewed-delivery-smoke-test
just congestion-smoke-test
```

`integration-test` is the default local confidence suite. It runs:

- Ruff lint and format checks;
- unit tests;
- the real tmux bootstrap/sleep layout smoke;
- the basic fake-agent workflow;
- bootstrap/sleep and the basic workflow on isolated tmux servers with `base-index=1` and `pane-base-index=1`;
- the congestion/multiple-message workflow;
- a reviewed fix with independent Git worktrees, an interrupted wake, watchdog recovery, tmux sleep/resume, and verification of a restored SQLite backup. The scenario uses a fake Codex process. Unit tests also exercise retry delivery over both runtime protocols.

`bootstrap-layout-smoke-test` verifies the real bootstrap tmux shape with a fake Codex binary: `tt-control`, isolated `tt-app-server`, and one tiled `tt-agents` window with the default role panes. It then runs `tmux-team sleep`, verifies a TOML sleep snapshot, and confirms only `tt-control` remains.

Run in Docker:

```bash
just docker-test
just docker-smoke-test
just docker-congestion-smoke-test
```

This test creates a disposable project with a failing calculator unit test. Three shell-driven fake roles run inside tmux:

- `collector` finds the failing test and sends evidence to `orchestrator`;
- `orchestrator` claims the message, acknowledges it, and routes a task to `implementer`;
- `implementer` claims the task, fixes the code, runs tests, and completes the message.

The test verifies:

- final project tests pass;
- expected messages are `completed`;
- tmux notification records exist;
- all state is stored under the sandbox runtime directory.

This is the default confidence test. It must stay deterministic and credential-free.

The congestion variant adds:

- a paused role that blocks normal work;
- an urgent message that bypasses the paused-role block;
- multiple queued priorities for one role;
- canonical pending visibility after successful notification, before claim;
- multiple orchestrator inbox items;
- two independent code regressions;
- claim-order verification from the SQLite event ledger.

## 3. Real Codex Integration Test

Purpose: verify that a real Codex agent can consume a `tmux-team` inbox item, execute a task, and complete the message.

Run on the host:

```bash
TMUX_TEAM_RUN_CODEX=1 just codex-integration-test
```

This test is opt-in because it requires:

- a working `codex` executable;
- Codex authentication;
- provider network reachability;
- model/runtime availability;
- willingness to spend a real model call.

The test uses `codex exec`, not the interactive TUI. That is intentional: the test should verify the service protocol and task execution, not terminal keystroke automation.

### Docker as Filesystem and Verifier

For individual Pro accounts, prefer the pass-through mode:

```bash
TMUX_TEAM_RUN_CODEX=1 just codex-docker-fs-integration-test
```

This mode keeps Codex in user space on the host, so it can use the normal local ChatGPT login. The disposable project is a host directory under `/tmp`, and Docker bind-mounts that directory only for final verification:

```text
host Codex process
  edits /tmp/tmux-team-codex-fs-itest/project
Docker verifier
  mounts that same directory at /workspace
```

This avoids trying to copy host keychain or ChatGPT browser-login state into Linux Docker. Docker is the isolated filesystem/verifier, not the Codex runtime.
