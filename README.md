# tmux-team

![tmux-team banner](docs/assets/banner.png)

`tmux-team` is a tiny tmux-native control plane for visible agent teams. It runs Codex natively and Kimi Code through ACP.

Plain tmux is great until you have four agents: prompts collide, panes enter copy mode, messages disappear into scrollback, and nobody knows what is actually done.

`tmux-team` keeps the useful part of tmux: every agent remains visible, interruptible, and human-operable. It moves coordination out of pane text and into durable state: SQLite inboxes, ack/complete tracking, role-owned todos, obligations, scratchpad memory, structured wake delivery, milestones, watchdogs, and sleep/resume snapshots.

The bias is boring reliability: visible panes, explicit states, recoverable claims, and no terminal stdin as production transport.

## Feel The Magic

Install `just` to run the repeatable demo from a checkout.

```bash
just live-demo-setup
just live-demo-bootstrap
tmux attach -t tt-live-demo
just live-demo-verify
just live-demo-clean
```

The demo starts a visible Codex team, gives the orchestrator a failing test, routes implementation work, verifies the fix in a collector worktree, approves a stable commit, and exits with a clean inbox.

Run the same public-snapshot task through an external ACP TUI runtime with:

```bash
just live-demo-setup
TMUX_TEAM_RUN_LIVE_ACP=1 just live-demo-acp-bootstrap kimi '<model-id>'
tmux attach -t tt-live-demo
just live-demo-acp-start
just live-demo-sleep       # after role work completes
just live-demo-resume
just live-demo-verify
just live-demo-clean
```

The ACP path uses the same control interface for Kimi Code, Cursor, Codex, and Claude Code. Use
`LIVE_DEMO_ACP_AGENT_COMMAND` to override the local adapter command for the selected provider.

Expected shape:

```text
orchestrator: routed failing test to implementer
implementer: fixed regression and produced a commit
collector: verified the approved commit in a separate worktree
watchdog: no stale claims or overdue obligations
stable: approved commit recorded
verifier: LIVE DEMO VERIFY OK
```

## What This Is Not

`tmux-team` is not a general agent framework, a virtual office, or a hidden background daemon. It is a local control plane for a handful of visible coding agents working in tmux.

## What You Get

- Visible tmux panes for every role, plus a separate runtime-matched `tt-control` operator agent.
- Durable SQLite inboxes with claim, ack, complete, completion replies, and reclaimable stale work.
- Optional reporting lines and independent acceptance of a specific commit or artifact. [Routing and review examples](docs/cli-reference.md#reporting-lines)
- Runtime-appropriate structured wake delivery: Codex app-server turns or ACP TUI control sockets, never production
  `tmux send-keys`.
- Per-role scratchpad memory for long-lived state and active-message todos for reset-safe substeps.
- Operator timelines, obligations, watchdog runners, pane capture, and a live Textual dashboard beside the control pane.
- Sleep/resume snapshots so a team can stop and come back without losing role bindings or watchdog runners.

![tmux-team live dashboard preview](docs/assets/dashboard_preview.png)

## Install

Default-runtime prerequisites include `tmux`, an authenticated Codex CLI (validated against 0.170.0), and `uv` or `pipx`.
Trust the project and any role worktrees in Codex and resolve any model upgrade prompts before bootstrap.

Install the CLI from GitHub:

```bash
uv tool install git+https://github.com/PheelaV/tmux-team.git
# or
pipx install git+https://github.com/PheelaV/tmux-team.git
```

The experimental external ACP TUI runtime uses a pinned Toad build with Python 3.14. Base tmux-team
and Codex operation require Python 3.11 or later.

```bash
uv tool install --python 3.14 --with-executables-from batrachian-toad \
  "tmux-team[acp] @ git+https://github.com/PheelaV/tmux-team.git"
# or, from a checkout:
uv tool install --python 3.14 --with-executables-from batrachian-toad --force --editable ".[acp]"
```

### Runtime Setup Matrix

Install only the runtime and adapter you use. `tmux-team[acp]` supplies Toad transport; it does not install provider
CLIs, credentials, or every adapter.

| Runtime | Required local tools | Setup | tmux-team selection |
| --- | --- | --- | --- |
| Native Codex | `tmux`, [Codex CLI](https://developers.openai.com/codex/cli), tmux-team CLI/skill | Authenticate Codex locally | default; no ACP flags |
| Kimi Code ACP | Toad, [Kimi Code CLI](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-acp) | Run `kimi login` or configure a model provider in Kimi Code | `--agent-runtime acp --acp-provider kimi` |
| Cursor ACP | Toad, [Cursor Agent](https://cursor.com/docs/cli/installation) | `agent login`; use project policy for autonomous commands | `--agent-runtime acp --acp-provider cursor` |
| Codex ACP | Toad, `@agentclientprotocol/codex-acp` | Install the adapter with its bundled Codex binary and authenticate Codex | `--agent-runtime acp --acp-provider codex` |
| Claude ACP | Toad, `@agentclientprotocol/claude-agent-acp`, Claude credentials | Install the npm adapter or standalone bundle and authenticate Claude Code | `--agent-runtime acp --acp-provider claude` |

Preflight the selected runtime before bootstrap:

```bash
toad acp --help
agent status  # Cursor
codex --version
kimi acp --help

# Install only the adapter(s) you use:
npm install -g @agentclientprotocol/codex-acp       # Codex
npm install -g @agentclientprotocol/claude-agent-acp  # Claude
```

The ACP commands are `kimi acp` for Kimi Code, `agent acp` for Cursor, `codex-acp` for Codex, and `claude-agent-acp`
for Claude Code. Kimi Code ships its ACP command in the CLI.
Codex ACP uses local Codex/ChatGPT or API-key authentication. Claude ACP uses local Claude credentials and settings
through the Claude Agent SDK.

Startup instruction verbosity is configurable without changing the operating framework. Both profiles require every
spawned role to load the `start-tmux-team` skill and invariants:

```bash
tmux-team bootstrap --project-root . \
  --instruction-profile compact \
  --role-instruction-profile orchestrator=guided
```

Use `compact` for roles that follow a terse contract reliably and `guided` when a role benefits from the expanded loop.
Profiles are explicit configuration, not inferred from provider or model names, and are persisted for resume.

Use `agent --force acp` only for explicitly autonomous Cursor roles. For constrained roles, configure a project-local
`.cursor/cli.json` allowlist; tmux-team never edits the user's global provider policy. See
[External ACP TUI Runtime](docs/acp-runtime.md) for permission and worktree guidance.

Install the Codex plugin/skill from the public marketplace metadata:

```bash
codex plugin marketplace add PheelaV/tmux-team --ref main
codex plugin add tmux-team@tmux-team
```

You can also add the marketplace from Codex and install through `/plugins install`.

The plugin installs the `start-tmux-team` skill. The CLI is still installed separately with `uv` or `pipx`; the plugin does not mutate global Python tools.
Start a new Codex thread after installing or updating the plugin so Codex loads the skill. Verify both halves of the
installation with `tmux-team --version` and `codex plugin list`.

If the skill says `tmux-team` is missing, install the CLI with one of the commands above and retry.

Checkout fallback for the skill:

```bash
git clone https://github.com/PheelaV/tmux-team.git
cd tmux-team
just install-skill
# or select one or more Agent Skills homes explicitly:
just install-skill codex,kimi
just install-skill all
```

The default is `codex`. Provider-specific destinations honor `CODEX_HOME`, `KIMI_CODE_HOME`, `CURSOR_HOME`, and `CLAUDE_HOME`.
Installation copies the same skill and invariants to every selected provider.

## Getting Started: Fix A Failing Test

Start with a low-risk repo. The point is not to manually chat with four panes; give the orchestrator one durable goal and let roles pass work through the inbox.

```bash
cd /path/to/project
tmux new-session -s tt-my-project -c "$PWD"
codex
```

In that Codex control pane, ask:

```text
Use the start-tmux-team skill.

Goal:
Run the smallest failing test, route implementation work to the implementer,
and report the final test command and result. Keep changes inside this repo.
```

Equivalent direct command:

```bash
tmux-team bootstrap --project-root . --goal "Run the smallest failing test, route implementation work to the implementer, and report the final test command and result. Keep changes inside this repo."
```

If bootstrap is launched from inside tmux, it uses the current tmux session unless `--session` is provided. Otherwise it creates `tt-<project>` from the project directory name.

Bootstrap opens or adopts the team control window `tt-control` and starts an isolated `tt-app-server` on a private Unix socket.
It opens remote Codex TUIs in `tt-agents`, verifies each role's startup thread, and writes the thread IDs and pane
targets to `.tmux-team/team.toml`. It queues the initial goal in SQLite and submits a compact wake to Codex.

Native role-to-role assignments go through the control plane. A sender gets the inbox ID immediately and a linked inbox notice if delivery repeatedly fails or the recipient misses pickup. This works with `--no-watchdog`. [Delivery and pickup](docs/receiving-and-hooks.md#native-handoffs)

When the team includes an orchestrator and another role, bootstrap also starts `team-supervision` in `tt-watchdogs`. Every five minutes it checks outstanding work and reports actionable findings. Healthy checks run locally. Use `watchdog status team-supervision` to see the last check.

When a Codex conversation launches the team, it receives blocker, decision and team completion handoffs. The orchestrator records the question or outcome as a milestone. `tmux-team operator show` identifies the destination and shows delivery receipts. [Dispatcher handoffs](docs/cli-reference.md#dispatcher-handoffs)

An obligation records a promise that extends beyond a turn. For example, when several workers return evidence at different times, the orchestrator owns the acceptance decision and records when it will check again. Workers keep ordinary implementation steps as inbox tasks and todos.

`--goal` and `--goal-file` seed only the initial operator message to `orchestrator`. Keep them to the objective, boundaries, and success criteria; the orchestrator should decompose that into scoped role inbox messages.

Each spawned role starts with a small tmux-team bootstrap prompt: load the `start-tmux-team` skill, read scratchpad memory, then claim inbox work or park. Scratchpads keep latest operational state near the top so context compression or pane restart does not erase the role's long-term goal.

Watch progress from the control pane:

```bash
tmux-team status
tmux-team status --verbose
tmux-team inbox list --role orchestrator --state pending
tmux-team inbox list --role implementer
tmux-team pane capture implementer --lines 80 --offset 0
tmux-team milestone list --today
```

`--state pending` is the canonical read-only view of claimable work. It matches
the `pending=N` status count and includes queued, notified, retrying, and expired
claimed messages. Roles should still drain work with `inbox next`; a filtered
list is an observation surface, not the claim loop.

Stop the managed team without killing your control pane:

```bash
tmux-team sleep
tmux-team resume
```

## How It Works

Track a delegated outcome across worker pauses, inspect legitimate external waits and review private upgrade proposals. Enable active escalation after an observation pilot. [Task supervision and improvement reviews](docs/task-supervision.md)

`tmux-team` is a small Python CLI backed by SQLite, TOML config, and tmux windows. Codex roles use app-server wake
turns; experimental ACP roles use an external TUI control socket.

### Experimental External ACP TUI Roles

The ACP runtime launches one visible Toad TUI per role. Toad owns the ACP child command and session; tmux-team only
launches the TUI and sends compact prompts through its local control socket:

```bash
just install-skill kimi

tmux-team bootstrap \
  --project-root . \
  --agent-runtime acp \
  --acp-tui-bin toad \
  --acp-provider kimi \
  --goal "Inspect the smallest failing test and report the result."
```

Use `--acp-provider cursor`, `--acp-provider codex`, or `--acp-provider claude` to select another installed adapter. Pass
`--acp-agent-command` for flags, `npx`, or a pinned/local executable for the selected provider.

Use repeatable `--acp-initial-config ID=VALUE` when the first model turn must use an explicit model, effort, fast mode,
or permission preset. tmux-team applies and confirms those provider-advertised options before sending startup prompts.

The tmux layout uses a Toad/ACP operator agent in `tt-control` plus visible role panes in `tt-agents`; there is no
`tt-app-server` window. The control agent is visible and interactive but is not a managed role and receives no role
inbox work. Each role gets a unique mode-`0600` Unix socket under the runtime directory. Bootstrap waits for Toad's
`ping`/`status` handshake before sending startup prompts.

Production wake delivery does not type into the pane:

```text
SQLite inbox -> private Unix socket -> visible Toad TUI -> ACP session/prompt -> provider agent
```

The socket carries compact wakes addressed to the saved provider session. Durable task bodies remain in SQLite.
Inspect or control a role with
`tmux-team acp status|wake|cancel <role>`.
ACP sleep/resume uses explicit `exact` or `handoff` policy and never silently opens a blank provider session.

Inspect or change options advertised by an idle live ACP session without
starting a new provider conversation:

```bash
tmux-team runtime options implementer
tmux-team runtime configure implementer \
  --set '<config-id>=<advertised-value>' \
  --set '<boolean-id>=true'
```

IDs and values come from the live Toad `configOptions` response; tmux-team has
no provider model catalog or hard-coded config IDs. Each confirmed response
replaces the complete stored `acp_config` map, updates model/effort/mode
summaries by ACP category, and records same-session lineage. A failed later
`--set` does not roll back earlier confirmed changes. These commands require a
Toad build with `configOptions`/`setConfig`. The `tmux-team[acp]` extra pins the compatible revision.

Switch an idle ACP role to a new provider/model session without changing panes
or losing durable work context:

```bash
tmux-team runtime prepare implementer \
  --summary "Focused fix passes; full verification remains."

tmux-team runtime switch implementer \
  --provider claude \
  --model sonnet \
  --handoff-file .tmux-team/runtime/handoffs/implementer/<handoff>.md
```

The handoff capsule contains bounded role, inbox, todo, memory, and Git state,
but never durable task bodies or a full transcript. The replacement Toad process starts in the same tmux pane,
confirms any requested model or effort, and receives a recovery prompt pointing to the capsule and current
worktree. Inspect current and previous
provider sessions with `tmux-team runtime show <role>`.

See [External ACP TUI Runtime](docs/acp-runtime.md) for installation, constrained permissions, delivery mechanics,
provider handoffs, and current lifecycle limits.

### Native Codex permissions

For unattended teams, use balanced permissions. Workers can edit their worktree and use the shared team runtime and memory. Codex reviews escalations automatically. A visible listener records approval events and hands blockers to the worker's supervisor. Add `--orchestrator-yolo` when the orchestrator has explicit authority to work outside the sandbox.

```bash
tmux-team bootstrap --project-root . --codex-permissions balanced
tmux-team bootstrap --project-root . --codex-permissions balanced --orchestrator-yolo
tmux-team codex audit implementer --limit 20
```

To apply this on every team launch under your work directory, put these settings in `~/.config/tmux-team/codex.toml`.

```toml
trusted_roots = ["~/work"]
balanced_roots = ["~/work"]
```

`trusted_roots` records your folder trust decision for matching projects and worktrees when tmux-team launches native Codex. Codex stores exact project entries. Paths are resolved before matching. An explicit untrusted ancestor or a linked checkout outside the grant keeps its native trust flow. `balanced_roots` selects the worker execution policy independently. Use `--codex-permissions inherit` for a launch that should use your existing Codex settings. Explicit role profiles and permission overrides take precedence over the directory default.

The native reviewer assesses operations that Codex sends for approval. Cluster job ownership, allocation limits and spending caps still depend on scheduler credentials and quotas. Give a privileged orchestrator only the cluster authority its assignments need. See [how blockers are recorded and resolved](docs/receiving-and-hooks.md#native-permission-events).

You can also select a named Codex profile or enable full access for all managed roles.

```bash
tmux-team bootstrap --project-root . --role-profile tmux-team-role
tmux-team bootstrap --project-root . --role-yolo
```

`--role-profile` selects a named Codex profile file at `$CODEX_HOME/<name>.config.toml` for each managed role TUI.
Use `on-request` or `never` for `approval_policy`. `--role-yolo` applies Codex
`--dangerously-bypass-approvals-and-sandbox` when creating new managed role threads. Use it only when the roles
already run within an external sandbox you accept.

Set role-specific Codex launch options when roles need different models, reasoning effort, or profiles:

```bash
tmux-team bootstrap \
  --project-root . \
  --role-model 'orchestrator=<model-id>' \
  --role-reasoning-effort orchestrator=xhigh \
  --role-model 'collector=<model-id>' \
  --role-reasoning-effort collector=high \
  --role-codex-profile implementer=tmux-team-role
```

For advanced Codex config, pass repeatable per-role `-c` overrides:

```bash
tmux-team bootstrap --project-root . --role-codex-config collector='model_reasoning_effort="high"'
```

tmux-team records Codex launch settings in `team.toml` and sleep snapshots. Resume reuses model, reasoning effort,
profile, and compatible config overrides. Codex restores permissions from the saved thread. tmux-team verifies that
thread before reactivating the role and sending its recovery wake. Running watchdogs are reinstantiated on resume.
After an abrupt shutdown, tmux-team can reconstruct a snapshot from `team.toml` and SQLite. Check the dashboard for the last observed model, reasoning effort, and fast mode of each role.

Bootstrap and resume enable truecolor throughout the team session. Newly launched panes inherit `TERM=tmux-256color` and `COLORTERM=truecolor` with `NO_COLOR` cleared. Use `--no-truecolor` to keep the existing terminal settings.

The default agent layout is grouped:

```bash
tmux-team bootstrap --project-root . --agent-layout grouped
```

Use separate role windows only when you explicitly want that layout:

```bash
tmux-team bootstrap --project-root . --agent-layout separate-windows
```

Use per-role worktrees when roles need isolated checkout state:

```bash
tmux-team bootstrap \
  --project-root /repo/main \
  --roles orchestrator,implementer,collector,trainer \
  --role-worktree orchestrator=/repo/main \
  --role-worktree implementer=/repo/main \
  --role-worktree collector=/repo/main-collector \
  --role-worktree trainer=/repo/main-trainer \
  --allow-shared-worktree orchestrator,implementer
```

`project_root` remains the control/config root and the default role worktree. Each role with `--role-worktree ROLE=PATH` launches its Codex TUI with tmux `-c <path>` and Codex `--cd <path>`, and the generated `.tmux-team/team.toml` records `worktree = "..."` for the role.

To create missing worktrees before launch:

```bash
tmux-team bootstrap \
  --project-root /repo/main \
  --role-worktree collector=/repo/main-collector \
  --create-missing-worktrees \
  --worktree-base-ref HEAD
```

Bootstrap refuses explicitly mapped missing worktrees, non-git directories, dirty tracked files, and duplicated role worktrees unless allowed. Use `--allow-dirty-role ROLE` or `--allow-shared-worktree ROLE,ROLE` only when that is intentional.

## Common Operations

After bootstrap, most operator work uses a small command set. Use the full [CLI Reference](docs/cli-reference.md) when you need less common flags.

```bash
tmux-team status --verbose
tmux-team dashboard --once --provenance
tmux-team send --to implementer --summary "Fix failing parser test" --body-file task.md
tmux-team inbox next --role orchestrator --auto-ack
tmux-team inbox complete <message-id> --role orchestrator --summary "routed" --reply-to-sender
tmux-team todo recover --role collector
tmux-team obligation start --role collector --summary "Monitor verification" --next-update-in 15m
tmux-team pane capture collector --lines 120 --offset 40
tmux-team watchdog
tmux-team watchdog run --once --delivery app-server-turn --notify-role orchestrator
tmux-team watchdog start --name default --interval 15m --notify-role orchestrator --delivery app-server-turn
tmux-team watchdog update default --interval 10m --goal "Escalate stale work"
tmux-team watchdog pause default --reason "blocked by prerequisite" --review-in 30m
tmux-team watchdog resume default
tmux-team milestone add --team --kind routing --summary "Team started"
tmux-team milestone list --today
tmux-team sleep
tmux-team resume
tmux-team operator bind --pane %0 --codex-thread-id <thread-id>
```

Bootstrap and resume open the live dashboard to the right of the operator and reuse its pane if present. Pass `--no-dashboard` to skip opening it. The role table shows Model, Effort, and Fast. Native Codex reports settings from the bound thread. ACP uses the options confirmed by its adapter. A missing value appears as `unknown`. The dashboard saves its theme and view preferences in `.tmux-team/runtime/dashboard_preferences.json`.

The important loop is durable and one-message-at-a-time:

```text
send -> app-server wake -> inbox next -> ack -> work -> complete -> optional reply-to-sender
```

Use scratchpad memory for long-lived role state, todos for active-message substeps, milestones for operator summaries, obligations for long-running commitments, and pane capture only for live observation. Pane text is never the source of truth for delivery or completion.

## Tests

Unit tests:

```bash
just lint
just test
```

The unit suite includes a fake app-server WebSocket test for `app-server-turn` delivery.

Deterministic fake-agent smoke test:

```bash
just integration-test
just bootstrap-layout-smoke-test
just smoke-test
just one-based-index-smoke-test
just congestion-smoke-test
just relay-smoke-test
```

`just integration-test` is the default local confidence suite. It runs Ruff, unit tests, the real tmux
bootstrap/sleep layout smoke, the basic fake-agent workflow, bootstrap and workflow checks on isolated tmux servers
with one-based window and pane indexes, the congestion/multiple-message workflow, and a reviewed fix carried through wake recovery, sleep/resume, and database restore.

### Two-way launcher relay

The local experiment sends a decision milestone from a disposable team to a launcher inbox and returns the operator's answer to the orchestrator. Each endpoint has a private SQLite database. A receipt follows the receiving transaction. A stable question ID lets either side replay a delivery after a disconnect and recover the original receipt. The paired endpoints authenticate each frame and correlate each response with its request.

```bash
just relay-smoke-test
uv run python scripts/relay_smoke.py --dumbpipe /path/to/dumbpipe
uv run python scripts/relay_smoke.py --interactive --dumbpipe /path/to/dumbpipe
```

The first command uses a private Unix socket. With Dumbpipe 0.40.2 the launcher connects through a loopback TCP listener and the VM side forwards to a private Unix socket. Dumbpipe can contact iroh's relay infrastructure during setup. The automated test rejects an unpaired launcher, restarts the launcher before its handoff receipt, discards a reply receipt and restarts both endpoints before replay. The interactive demo lets you type both sides of an exchange.

Both demo modes create a fresh temporary team and launcher. To exercise the operational bridge with real, disposable Codex threads, run `uv run python scripts/native_relay_smoke.py`, optionally with `--dumbpipe /path/to/dumbpipe`. This verifies that the original launcher receives the question and the orchestrator receives the correlated answer and a native wake.

For ordinary same-host teams, bootstrap binds the launching Codex thread automatically. For a remote team, use the paired relay and a Dumbpipe tunnel. [Set up the launcher and team endpoints](docs/launcher-relay.md)

Visible tmux run:

```bash
tmux new-session -s tt-sandbox -c "$PWD"
```

Then, from another terminal:

```bash
cd /path/to/tmux-team
uv run --with-editable . python scripts/sandbox_demo.py --session tt-sandbox --root /tmp/tmux-team-sandbox --force
```

Dockerized deterministic smoke test:

```bash
just docker-test
just docker-smoke-test
just docker-congestion-smoke-test
```

Repeatable live Codex dogfood scenario:

```bash
just live-demo-setup
just live-demo-bootstrap
tmux attach -t tt-live-demo
just live-demo-verify
just live-demo-clean
```

The live demo clones a public snapshot, seeds a real failing test, opens the dashboard beside `tt-control`, and asks a
visible runtime-selected team to diagnose, fix, approve, and verify the change across separate role worktrees. It
remains a readable demo, but still includes the dashboard snapshot, sleep/resume, watchdog pressure, obligations,
milestones, stable approval, completion replies, notice broadcasts, correlation-key discipline, truecolor session
setup, and clean final inbox state. See [docs/live-demo.md](docs/live-demo.md).

Opt-in real Codex integration:

```bash
TMUX_TEAM_RUN_CODEX=1 just codex-integration-test
```

The real Codex test uses `codex exec` against a disposable project. It is skipped unless `TMUX_TEAM_RUN_CODEX=1` is set because it requires auth, network, model availability, and a real model call.

Pro-friendly Docker filesystem pass-through:

```bash
TMUX_TEAM_RUN_CODEX=1 just codex-docker-fs-integration-test
```

This runs Codex on the host, using your normal local Codex auth, while Docker only sees the bind-mounted sandbox filesystem for final verification.

## Docs

Read the human docs before changing bootstrap or delivery behavior:

- [docs/index.md](docs/index.md)
- [docs/invariants.md](docs/invariants.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)

Agent-facing design memory lives in [kb/00_index.md](kb/00_index.md).
