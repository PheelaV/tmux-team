# Changelog

All notable user-visible changes should be recorded here. Keep migration notes concrete enough that an operator or agent can resume an older tmux-team session safely.

## 0.6.1 (unreleased)

- Added Kimi Code as an ACP provider. Use `--agent-runtime acp --acp-provider kimi` to launch `kimi acp`
  in visible Toad panes. Install the role skill with `just install-skill kimi`. Kimi Code's session can be
  restored with exact resume. [Setup and permissions](docs/acp-runtime.md)
- The Kimi Code live demo installs the role skill in its disposable worktrees and applies `mode=yolo` before the
  first turn. Override the demo permission mode with `LIVE_DEMO_ACP_MODE`.

## 0.6.0

- Senders can complete a native delivery notice with `--resolved-by MESSAGE` to link a verified result or accepted handoff. The periodic watchdog shows the outstanding pickup in its report and skips duplicate pressure for that handoff. Schema 15 supports the change. Resume the team on the updated installation at a planned checkpoint to refresh the watchdog and delivery process together.

- Delivery-enabled watchdogs check recorded obligation deadlines between full scans. A due checkpoint wakes its owner. A checkpoint still outstanding one runner interval later goes to the escalation role. Restarted runners reuse the durable notices.

- Role startup and recovery instructions now cover background job exits. Blocker handoffs ask the launcher to check the assignment and referenced approvals before requesting a decision.

- Native role-to-role delivery runs in the Codex control-plane process with watchdog supervision off. A missed pickup or persistent delivery failure returns to the sender with the original message ID. Recovered attempts move to dashboard history. Schema 15 requires upgrading the CLI and long-running processes together. For an existing native team, sleep with the current installation and resume with the upgrade at a planned handoff.

- Ordinary sleep preserves unrelated processes in mixed tmux windows. A surviving window gets a preserved name so resume can restore the team layout.
- Background database opens preserve current role bindings. Bootstrap, resume and rebind publish them. After hand-editing a role's pane or runtime settings in TOML, use `role resume ROLE` when ready to activate those settings.
- A committed send returns its inbox ID and proceeds with its wake when a local file export fails. Export failures appear in the log. A new urgent finding can now wake the owner while an earlier watchdog warning remains open.
- Schema 14 links supervised launcher questions and their answers. Active supervision sends one checkpoint reminder for an unanswered queued question. Finish linked assignments, obligations and required reviews before final closeout. Upgrade the CLI and long-running delivery processes together when adopting this schema. [Operating details](docs/task-supervision.md)

- Added observation-first task supervision, deduplicated owner escalation, and private incident and weekly improvement proposals with signed revision approval. Existing teams can enroll individual tasks. [Operation and research credits](docs/task-supervision.md)

- Paired team handoffs can now reach the local operator's native Codex thread through a Unix socket or Dumbpipe. Answers submitted from that thread return to the orchestrator inbox with a durable receipt. [Launcher relay](docs/launcher-relay.md)

- Added an isolated two-way handoff prototype with a repeatable disconnect and replay test. Run `just relay-smoke-test` or pass a Dumbpipe binary to the demo for a local QUIC round trip.

- Team-wide delivery watchdogs pick up due socket-permission retries between supervision ticks. A sandboxed worker can leave its completion in SQLite and continue.
- Codex launches now save the dispatching thread. Blockers, decisions and team completion milestones queue a handoff there. The dashboard flags outstanding handoffs and the team delivery watchdog retries them. For an existing team, use `operator bind-dispatcher` and restart its delivery watchdog on the updated code. [Dispatcher handoffs](docs/cli-reference.md#dispatcher-handoffs)
- Bootstrap starts a visible five-minute delivery watchdog for teams with an orchestrator and at least one other role. It verifies the first check before dispatching the initial goal. Use `--no-watchdog` for manual supervision. Existing teams can use `watchdog start` without restarting their roles.
- Role startup and recovery now cover outstanding follow-ups and cross-role acceptance. The control agent checks delivery and obligation evidence when reviewing a team. In the operator context, `obligation list` now shows all owners by default.
- New wake attempts distinguish a transport permission denial from an unavailable transport in `trace`.

- Bootstrap and resume open a live dashboard beside the control pane by default. The base install includes Textual. Use `--no-dashboard` to skip the split. New team panes and windows inherit truecolor even when the launching environment sets `NO_COLOR`.
- The dashboard and `dashboard --once` show Model, Effort, and Fast for every role. Native Codex settings follow the bound thread, including changes made in the TUI. ACP displays its confirmed adapter settings.

- Native Codex bootstrap supports `--codex-permissions balanced`, `--orchestrator-yolo` and operator-configured trusted directory trees. Balanced teams record native review and permission-hook events, escalate blockers and recover stalled turns. Inspect them with `tmux-team codex audit <role>`. [Native Codex permissions](README.md#native-codex-permissions)
- `tmux-team trace <message-id>` shows task events, linked replies, and individual wake attempts, with JSON output available. Schema 12 preserves new attempts and their failure codes through retries. [Tracing a message](docs/cli-reference.md#tracing-a-message)
- Completion and a requested linked reply now commit together. Matching retries return the saved result. Delivery-enabled watchdogs retry failed structured wakes and report aged unclaimed work.
- Teams can enable reporting lines with `team.policy.hierarchy` and configure a role's `reports_to` and peer destinations. Native resume preserves role and team policies.
- A sender can designate a reviewer and acceptance criterion. The assignee submits a candidate hash, and the reviewer records a verdict and evidence for that revision. See [reviewed work](docs/cli-reference.md#reviewed-work).
- New deliveries store deduplicated, checksummed message bodies in SQLite. When upgrading an existing team,
  back up the runtime first, then run `tmux-team archive backfill` and `tmux-team archive verify`
  before relying on a database-only message backup. See [message backups](docs/receiving-and-hooks.md#backing-up-message-history).
- Native Codex now uses a private Unix socket by default. Existing loopback WebSocket bindings still work with Codex 0.170.0.
  Bootstrap verifies each role's startup thread. Normal wakes queue and urgent wakes start or steer a turn.
- Native resume verifies every saved thread before reactivating roles and sending recovery wakes. Codex restores the
  saved thread's permissions. Use `--role-yolo` when bootstrapping new threads. Remove it from resume scripts.
- ACP wakes target the saved provider session. Switch applies and confirms requested model and effort before the
  recovery prompt. Resume refreshes options from the resumed session. The ACP extra pins the compatible Toad revision.
- Contributor commands now use `just`. Run `just integration-test` for the full local suite and
  `just install-skill codex,cursor,claude` for skill installation. The live ACP demo takes a provider and an
  adapter-advertised model as arguments, for example `just live-demo-acp-bootstrap claude '<model-id>'`.
  Set `TMUX_TEAM_RUN_LIVE_ACP=1` to enable provider calls.
- The Claude Code demo accepts fast-mode overrides and checks the adapter's `fast` option separately from Ultracode.
- ACP demos fall back to the default Toad executable name when the checkout lacks a local Toad binary.
- Removed Poolside presets, skill installation, and demo targets. ACP supports Cursor, Codex, and Claude Code.
  Switch a running Poolside role to a supported provider before sleeping it. For an already-slept Poolside team,
  retain its snapshot and durable state and use the previous tmux-team version to restore the role for migration.

## 0.5.1 - 2026-07-24

- Fixed native Codex bootstrap preflight so an enabled `tmux-team` Codex plugin satisfies skill availability; the
  preflight previously recognized only the legacy skill copied directly into `CODEX_HOME/skills`.
- Removed zero-based pane assumptions from production fallbacks and the deterministic fake-agent workflow. Added an
  isolated integration test with both `base-index=1` and `pane-base-index=1`.
- Clarified that Codex must start a new thread after plugin installation and documented commands that verify both the
  CLI and plugin halves of the installation.

## 0.5.0 - 2026-07-11

- Added a minimal Codex/ACP runtime adapter boundary while keeping Codex as the default built-in runtime.
- Added experimental `--agent-runtime acp` support that launches a visible external Toad TUI per role with an
  arbitrary `--acp-agent-command`, unique private control socket, readiness/status handshake, and compact
  control-socket wake delivery.
- Added generic ACP config and `tmux-team acp status/wake/cancel` controls.
- Added the temporary `tmux-team[acp]` package extra for the Toad control-socket branch. The extra requires Python
  3.14; base tmux-team and Codex operation remain Python 3.11+.
- Made completion replies, initial goals, and MCP sends use each recipient role's configured delivery method.
- Added `make install-cursor-skill` for the shared `start-tmux-team` skill.
- Added separate Codex and provider-agnostic ACP live-demo bootstrap paths over the same reproducible public fixture.
- Made the real ACP live demo require explicit provider-usage opt-in and task-model selection before goal dispatch.
- Made `tt-control` a runtime-matched operator agent: Codex for Codex teams and Toad/ACP for ACP teams, outside managed role routing.
- Made ACP bootstrap discover Toad inside the tmux-team uv tool environment when dependency executables are not exposed on the user PATH.
- Made managed Toad panes start with compact, reversible chrome and added a post-startup socket stabilization check so provider-triggered TUI crashes fail bootstrap instead of appearing healthy.
- Made Toad compact mode keep the single-session tab bar hidden after session startup.
- Made compact managed Toad panes use full-width content and runtime-neutral terminal titles.
- Made role-scoped stable approvals resolve abbreviated Git revisions to canonical commit object IDs before persistence.
- Added `tmux-team runtime show/prepare/switch` for safe ACP provider/model
  session replacement through draining, bounded handoff capsules, recovery
  prompts, and append-only session lineage.
- Added `tmux-team runtime options/configure` for capability-driven,
  same-session ACP configuration. Confirmed full option state is persisted in
  TOML and SQLite, and each successful change records lineage without creating
  a handoff or new provider session.
- Closed SQLite connections deterministically in CLI, bootstrap, MCP, and
  dashboard refresh paths instead of relying on process or garbage-collector cleanup.
- Added ACP sleep/resume with exact `session/load` restoration, verified provider session identity, durable pending-work
  re-wake, and explicit handoff fallback. Sleep quiescence rolls back safely before teardown on failure.
- Moved ACP-only preflight, permission, and runtime-switch instructions into an on-demand skill reference so Codex-only
  teams do not load that provider-specific context.
- Updated package, CLI, plugin, and marketplace metadata for 0.5.0.
- Added an explicit `live-demo-acp-start` step so operators can attach before releasing the deferred scenario goal.
- Bound ACP runtime switches to the latest unchanged role/session handoff, serialized concurrent config updates,
  atomically quiesced new external prompts, rejected non-empty provider queues, bounded handoff bodies, and preserved
  distinct coalesced notices.
- Made the ACP live goal validate the configured provider instead of assuming Cursor.
- Added canonical Cursor, Codex, Claude, and Pool ACP provider presets with missing-executable install diagnostics; explicit
  commands still support arbitrary stdio adapters. The ACP package extra installs Toad transport, not every provider
  adapter; operators install only the adapters they select.
- Added cost-gated Cursor/Codex/Claude orchestrated demo entry points over the same public fixture, exact-resume
  lifecycle, and deterministic verifier, with explicit provider-specific model/effort and advertised fast-mode defaults.
- Added repeatable `--acp-initial-config ID=VALUE`; bootstrap confirms these options after ACP session creation and
  before the first startup prompt, preventing an unintended provider default from consuming the initial turn.
- Made ACP demo startup readiness configurable with a conservative 180-second default for slower provider initialization
  and first skill loading.
- Clarified that dispatchers must end their turn and rely on wake delivery instead of polling the inbox, and that workers
  return a delegated result once through `--reply-to-sender` rather than duplicating it as a new task.
- Added persisted `compact` and `guided` startup instruction profiles with team defaults and per-role overrides. Both
  profiles keep mandatory `start-tmux-team` skill/invariant loading; no profile is inferred from provider/model names.
- Added provider-selectable skill installation with `make install-skill SKILL_PROVIDERS=...` for Codex, Cursor,
  Claude, and Pool, plus documented Pool project-local `.poolside/skills/` / `.agents/skills/` alternatives.

Prototype limits:

- ACP roles require the temporary Toad config-options branch pinned by the
  `tmux-team[acp]` extra. It provides the generic control socket, exact session
  loading, and `configOptions`/`setConfig` actions.

ACP runtime, layout, and notification values accept their documented canonical spellings only.

## 0.4.2 - 2026-07-10

- Fixed notified inbox work becoming invisible to a plausible drain check: `inbox list --state pending` now matches the `status pending=N` definition and includes queued, notified, retrying, and expired claimed work.
- Reject unknown inbox state filters instead of silently returning an empty list.
- Clarified that roles drain with `inbox next`; concrete-state lists are diagnostic observation surfaces only.
- Updated package, CLI, plugin, and marketplace metadata for 0.4.2.

Migration notes:

- Replace scripts that use `inbox list --state pending` as though `pending` were a stored state. The command now intentionally selects all claimable work. Role loops should use `inbox next` until it reports no pending work.

## 0.4.1 - 2026-07-08

- Reworked the optional live Textual dashboard into two operator pages: work/supervision for active work, obligations, and watchdog runners; context/history for milestones, memory excerpts, and alert history.
- Made live dashboard pane previews opt-in with the pane preview toggle, while keeping `dashboard --once` and explicit pane-preview CLI behavior intact.
- Added dashboard-local preferences in `.tmux-team/runtime/dashboard_preferences.json` for theme and concise/verbose item mode.
- Added concise/verbose row rendering for obligations and watchdog runners, cleaner live headings, theme-aware semantic styling, role-table Codex chips for known structured launch settings, and scratchpad mtime timestamps for memory excerpts.
- Made dashboard alert panels distinguish recent live alerts from stale notification failures; older notification failures move into alert history with age and timestamp context instead of staying in the current-pressure panel.
- Made `bootstrap` and `resume` set tmux truecolor session options by default, including `COLORTERM=truecolor`; use `--no-truecolor` for unusual terminal stacks.
- Kept `/fast` out of dashboard role-table metadata because it is not durable structured tmux-team state today.
- Updated repo-local marketplace metadata to install the upcoming `v0.4.1` plugin tag.

Migration notes:

- Existing dashboard users should upgrade the optional `tmux-team[dashboard]` install. The first live launch uses concise mode with pane previews off; operators can toggle verbosity and pane previews from the dashboard, and preferences are saved under the runtime directory.
- New bootstrap/resume runs set tmux truecolor options on the managed session. Pass `--no-truecolor` if your terminal/tmux stack mis-renders color.

## 0.4.0 - 2026-07-08

- Reworked README and docs navigation so quickstart/demo guidance stays concise and the full command map lives in `docs/cli-reference.md`.
- Simplified watchdog/dashboard internals by sharing runner command construction and display formatting helpers.
- Compressed MCP and permission-roadmap docs into a single experimental-surfaces note.
- Updated repo-local marketplace metadata to install the upcoming `v0.4.0` plugin tag.
- Replaced the long-running supervision `watch` command surface with `obligation`, including optional `--goal` metadata and obligation labels in status/dashboard/docs.
- Added watchdog pressure delivery: delivery-enabled `watchdog run --once` and watchdog runners create durable inbox escalation messages, wake the target role, and suppress duplicate active escalations by correlation key.
- Added watchdog runner `--description`, `--goal`, `--notify-role`, one-shot `--once`, and `watchdog update` for interval/scope/delivery/target changes.
- Added non-terminal pause/resume lifecycle commands for obligations and watchdog runners, with review-due findings in `tmux-team watchdog`.
- Surfaced paused obligations/runners in `status --verbose`, `obligation list`, `watchdog list/status`, and `dashboard`.
- Added operator recovery metadata through `[operator]`, `tmux-team operator show/bind`, and sleep snapshots.
- Made `tmux-team resume` replay configured role Codex launch settings from sleep snapshots, including model, reasoning effort, profile, raw Codex config overrides, and YOLO mode.
- Made `tmux-team sleep` snapshot and tear down running watchdog runner panes, and made `tmux-team resume` reinstantiate running watchdog runners from the sleep snapshot.
- Made `tmux-team resume` fall back to a recovery snapshot assembled from `team.toml` and SQLite runtime state when no graceful sleep snapshot exists.
- Changed `watchdog start` to place runners as titled panes in one `tt-watchdogs` window instead of creating one tmux window per runner.
- Expanded the live demo with an operator-triggered sleep/resume phase, resumed watchdog interval nudge, and a post-resume test operation.
- Added dashboard provenance/source labels, `dashboard --provenance`, safe Textual escaping for memory and pane preview text, tmux pane metadata in previews, role shortcut filtering, scoped watchdog/notification alerts, recent plus scrollable alert history, independently scrollable live sections, section jump keys, and a help overlay.
- Fixed live dashboard role shortcuts to follow the displayed role order, and fixed role-filtered dashboard views so implicit team watchdog pressure targets appear under the effective recipient role.
- Added milestone subject classification with `recorded_by`, `scope`, `subject_roles`, `milestone add --subject-role/--team`, and matching list filters.
- Clarified role guidance so material p2p completion notices must be reconciled upward to the orchestrator instead of terminating at an intermediate role.
- Slimmed the `start-tmux-team` runtime skill and made `references/invariants.md` a conditional reference instead of mandatory ordinary-startup context.

Migration notes:

- Replace `tmux-team watch ...` usage with `tmux-team obligation ...`. Old command names are not kept as compatibility aliases.
- Existing `team.sqlite` stores migrate additively to schema version 9 when opened. Legacy dogfooded `watches` rows are copied into `obligations` on first open with their existing ids and status. New obligation ids use the `obligation_` prefix. Obligations and watchdog runners include pause/review metadata, and watchdog runners gain description, goal, and notify-role metadata.
- Bare `tmux-team watchdog` remains report-only. Use `watchdog run --once --delivery app-server-turn --notify-role <role>` or `watchdog start ... --delivery app-server-turn --notify-role <role>` when you want durable inbox pressure.
- Watchdog runner tmux layout changed: new runners default to panes inside `tt-watchdogs` with pane titles like `tt-watchdog-<name>`. If an existing dogfooded session has old per-runner windows such as `tt-watchdog-default`, sleep/resume or restart the runner to normalize the layout.
- Existing sessions may add `[operator]` manually or with `tmux-team operator bind --pane <pane> --codex-thread-id <thread-id>`. Role `codex_model`, `codex_reasoning_effort`, `codex_profile`, `codex_config`, and `codex_yolo` values in `team.toml` are now included in sleep snapshots and replayed by `resume`; TUI-only state such as `/fast` remains unknown unless mapped through explicit Codex config.
- Running watchdog runners are now part of lifecycle recovery. If a host or tmux session ends abruptly before `tmux-team sleep`, `tmux-team resume` can rebuild a recovery snapshot from current `team.toml` role bindings and SQLite watchdog runner rows, then restart the role panes and running watchdog panes.
- Existing `milestones.jsonl` entries remain readable. New entries include `recorded_by`, `scope`, and `subject_roles`; legacy `role` remains as a single-subject compatibility field.
- Update the installed plugin/skill after pulling this release. Ordinary role startup now loads the compact runtime skill and reads invariants only for behavior changes, lifecycle/delivery debugging, migration, or state-conflict resolution.

## 0.3.1 - 2026-07-04

- Fixed the live Textual dashboard crash when pane previews are enabled by avoiding a `pane_lines` name collision in the refresh path.

Migration notes:

- Users of the optional live dashboard should upgrade the CLI and plugin to 0.3.1. `tmux-team dashboard --once` and `tmux-team dashboard --no-pane-preview` were not affected.

## 0.3.0 - 2026-07-04

- Removed `tmux-team dashboard --split`; open the dashboard manually in a tmux window/pane or through the control pane instead.
- Simplified dashboard rendering internals while keeping `dashboard --once` and the optional Textual live dashboard behavior.
- Added native watchdog runner lifecycle commands: `watchdog run`, `watchdog start`, `watchdog stop`, `watchdog list`, and `watchdog status`.
- Added durable watchdog runner state in SQLite and surfaced it in `status --verbose`, `dashboard`, and `pane list --all`.
- Hardened watchdog runners so duplicate running names are rejected and stopped runner state is observed by long-running loops.
- Allowed orchestrator strict-policy supervision to inspect cross-role inbox lists/reclaimable work and approve stable commits without breakglass mode.
- Added unblock-first orchestrator guidance so safe downstream prep work is routed promptly with explicit gates instead of waiting for local review/bookkeeping to finish.
- Added role-owned active-message todos with `tmux-team todo add/list/done/reopen/supersede/clear/recover`.
- Added `todo supersede` so obsolete checklist steps can be terminalized while creating a replacement step for the same message.
- Made `tmux-team inbox complete` refuse messages with open todos unless `--allow-open-todos` is passed.
- Made `inbox next`, `status --verbose`, and `codex session-context` surface active claimed/acknowledged work and open todos for reset recovery.
- Added `tmux-team dashboard --once` for deterministic read-only operator snapshots and an optional live Textual dashboard via `tmux-team[dashboard]`.
- Updated role skill guidance so spawned agents treat todos as active execution state, not inbox transport, scratchpad memory, or milestones.

Migration notes:

- Existing `team.sqlite` stores migrate additively to schema version 6 when opened; the new `watchdog_runners` table is created automatically.
- Existing `team.sqlite` stores migrate additively to schema version 5 when opened; the new `todos` table is created automatically.
- Replace ad hoc watchdog shell loops with `tmux-team watchdog start --name <name> --interval <duration>` when you want native visible scheduling.
- Install the optional `tmux-team[dashboard]` extra to use the live dashboard; base installs can still run `tmux-team dashboard --once`.
- Update the installed plugin/skill after pulling this release so role startup and `SessionStart` recovery prompts mention active-message todos.

## 0.2.1 - 2026-07-03

- Fixed `pane list --all` for managed roles stored as tmux `%pane_id` targets.
- Fixed MCP `team_status` pending counts so stale claimed work remains visible as reclaimable pending work.
- Hardened `pane capture --summary` by sending the prompt to `codex exec` through stdin, capping captured text bytes, and enforcing a summary timeout.

## 0.2.0 - 2026-07-03

- Added a versioned tmux-team role contract marker to role startup/resume prompts and `codex session-context` to avoid full skill rereads on ordinary wakes.
- Added single-shot `tmux-team watchdog` for durable-state supervision findings.
- Added `tmux-team pane capture --summary` to summarize bounded pane output through `codex exec` as compact JSON.
- Added `tmux-team pane list --all` to show managed role panes and unmanaged panes in managed windows.
- Added `tmux-team broadcast --notice` for durable announcements that do not create pending inbox tasks.
- Added `tmux-team inbox next --auto-ack` and verbose status warnings for claimed-but-not-acknowledged messages.
- Added `completion_notice` message kind for completion replies and `tmux-team inbox complete-replies` for closing acknowledged completion notices.
- Added optional `send` message correlation metadata (`--correlation-key`, `--related-to`, `--supersedes`) with warning-only active duplicate detection.
- Added `tmux-team watch start/list/update/complete` for long-running supervision tasks with heartbeat-style status.
- Added `tmux-team status --verbose` with bounded active message summaries per role.
- Added `tmux-team inbox reclaimable` and `stale_claimed` status visibility so expired claimed messages are surfaced as recoverable work.
- Added a repeatable public-snapshot live demo scenario with `make live-demo-setup`, `make live-demo-bootstrap`, `make live-demo-verify`, and `make live-demo-clean`.
- Tightened live demo verification to cover stable correlation-key discipline, completion replies, notice broadcasts, watches, milestones, stable approval, and clean final inbox state.

Migration notes:

- Existing `team.sqlite` stores migrate additively to schema version 4 when opened; the new `watches` table, message correlation columns, and message kind column are created automatically.

## 0.1.3 - 2026-07-03

- Added `tmux-team pane capture <role>` for read-only live supervision of managed role pane output, with `--lines`/`--limit` and `--offset` for paging history.
- Added `tmux-team broadcast` to queue one durable message per recipient while preserving individual ack/completion state; recipient shaping now uses mutually exclusive `--only` or `--exclude` filters.
- Added priority/sender/summary context to app-server wake prompts, with explicit preemption wording for urgent messages.
- Added `tmux-team resume` to restore managed role panes from sleep snapshots using `codex resume <saved-session>`.
- Fixed role startup prompts to use explicit `--role <role>` commands so Codex tool shells that do not inherit `TMUX_TEAM_ROLE` still follow the documented loop.
- Wrote `TMUX_TEAM_ROLE` into `.tmux-team/team.env` only for unique role worktrees; shared worktrees remain config-only to avoid ambiguous role discovery.
- Preferred `bash -lc` for managed tmux wrapper commands when bash is available, reducing shell-profile noise on environments that expect bash features.

## 0.1.2 - 2026-07-02

- Added append-only milestones via `tmux-team milestone add/list` and `.tmux-team/runtime/milestones.jsonl`.
- Documented milestone usage as the operator timeline for "what happened today?" and "what changed in the last 4h?" summaries.
- Restricted default milestone writes to the operator/control plane and orchestrator; non-orchestrator roles report evidence through inbox completion.
- Added detailed completion results with `tmux-team inbox complete --body/--body-file`; `--summary` remains the concise result.
- Added `tmux-team codex session-context` so Codex `SessionStart` hooks can restore role/framework context after startup, resume, clear, or compact without competing with the initial role spawn prompt.
- Clarified that `--goal` and `--goal-file` seed only the initial operator message to orchestrator, not role startup prompts.
- Shortened app-server wake prompts so they are blunt interrupts instead of repeating the role workflow.
- Tightened scratchpad memory guidance with a score threshold to avoid startup/parking/status spam.
- Added root agent guidance in `AGENTS.md` and a `CLAUDE.md` pointer to keep contributor instructions consistent.

Migration notes:

- Existing teams can keep running. New milestone logging starts when agents or operators begin using `tmux-team milestone add`.
- Update installed skills after pulling these changes so spawned agents receive the milestone and scratchpad instructions.
- If you add the optional Codex `SessionStart` recovery hook, review/trust it through Codex's normal hook trust flow before relying on it for reset recovery.
