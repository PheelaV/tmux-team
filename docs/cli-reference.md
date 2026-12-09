# CLI Reference

This is the operator-facing command map. Run `tmux-team <command> --help` for exact flags.

## Team Setup

Use `bootstrap` for the normal path. It starts the app-server, role panes, config, runtime store, scratchpads, and the initial orchestrator message.

```bash
tmux-team bootstrap --project-root . --goal "Fix the failing test and report the final verifier."
tmux-team bootstrap --project-root . --roles orchestrator,implementer,collector,trainer
tmux-team bootstrap --project-root . --agent-layout grouped
tmux-team bootstrap --project-root . --agent-layout separate-windows
tmux-team bootstrap --project-root . --no-truecolor
```

Experimental external ACP TUI roles use the same layout and durable inbox:

```bash
tmux-team bootstrap --project-root . --agent-runtime acp \
  --acp-tui-bin toad --acp-provider cursor \
  --goal "Inspect the failing test."
tmux-team acp status orchestrator
tmux-team acp wake orchestrator
tmux-team acp cancel orchestrator
```

The ACP prototype uses visible Toad panes. Toad owns the arbitrary ACP command and its session; tmux-team uses a
unique role control socket for readiness, status, compact prompts, cancellation, and advertised session
configuration. ACP sleep/resume supports explicit `exact` and `handoff` policies.
Install the temporary `tmux-team[acp]` extra with Python 3.14; the base package remains Python 3.11+.
Use a provider's explicit autonomous flag only when intended. For constrained Cursor roles, configure project-local
`.cursor/cli.json` permissions including `Shell(command)` and `Shell(tmux-team)`; see
[External ACP TUI Runtime](acp-runtime.md). tmux-team does not mutate global provider permission files.

Use `init` only when you want a config/runtime scaffold without launching Codex role panes.

```bash
tmux-team init --name example-team --runtime-dir .tmux-team/runtime
```

Use per-role launch options when roles need different worktrees, models, reasoning effort, or Codex profiles.

```bash
tmux-team bootstrap \
  --project-root /repo/main \
  --role-worktree orchestrator=/repo/main \
  --role-worktree implementer=/repo/main \
  --role-worktree collector=/repo/main-collector \
  --allow-shared-worktree orchestrator,implementer \
  --role-model 'orchestrator=<model-id>' \
  --role-reasoning-effort orchestrator=xhigh \
  --role-codex-profile implementer=tmux-team-role
```

Use `--create-missing-worktrees` when tmux-team should create missing git worktrees before launching roles.

```bash
tmux-team bootstrap \
  --project-root /repo/main \
  --role-worktree collector=/repo/main-collector \
  --create-missing-worktrees \
  --worktree-base-ref HEAD
```

Bootstrap enables truecolor and clears inherited `NO_COLOR` for the control pane and all subsequent team panes and windows. Use `--no-truecolor` to preserve the existing settings. Already-running processes retain the environment they started with.

## Status And Inspection

Use `status` for durable state first. It does not scrape panes.

```bash
tmux-team status
tmux-team status --verbose
```

`status --verbose` shows bounded active message summaries, open todo counts, obligations, watchdog runners, stale claimed work, and claimed-but-not-acknowledged warnings.

Bootstrap and resume open one live dashboard beside control by default. Use `--no-dashboard` to skip it. On recovery after losing the entire session, resume creates an operator shell beside the dashboard. Use `dashboard --once` for a plain-text snapshot.

Model, Effort, and Fast appear beside each role in both views. Native Codex reports its current thread settings on attachment and on settings changes. The dashboard keeps the last observation when the thread sleeps and uses explicit launch model and effort before the first observation. Fast is `on` for the priority service tier and `off` when Codex reports the default tier. ACP shows model, effort, and fast mode from its last confirmed adapter options. Unreported values appear as `unknown`.

```bash
tmux-team dashboard --once
tmux-team dashboard --once --provenance
tmux-team dashboard --refresh 2
tmux-team dashboard --no-pane-preview
```

Dashboard output is read-only. It labels source classes such as `runtime-db`, `todo`, `milestone-jsonl`, `memory-excerpt`, and best-effort `pane-capture`. Use `--provenance` for row-level source/confidence labels. Role filtering scopes roles, active work, obligations, milestones, memory, pane previews, role notification alerts, and watchdog runners whose scope or notify target matches the role.

The live dashboard has two pages. The work/supervision page shows active work, obligations, and watchdog runners. The context/history page shows milestones, memory excerpts, and alert history. Pane preview is off by default in live mode because the operator is already in tmux; toggle it from the dashboard when you need a full-width pane tail. The live dashboard stores local preferences such as theme and concise/verbose item mode in `.tmux-team/runtime/dashboard_preferences.json`.

![tmux-team live dashboard preview](assets/dashboard_preview.png)

The live dashboard supports `r` refresh, modal `h` help, `escape` team overview, `f` filter to the focused role row, `1`-`9` and `0` role shortcuts, `[`/`]` page switching, `v` concise/verbose item mode, and direct jumps from the full `Ctrl-P` key menu. Sections are independently scrollable; the top alert panel shows recent pressure while the alert-history section keeps the longer bounded list. Use inbox, obligations, milestones, and memory commands to mutate durable state.

## Tracing a message

Use the ID returned by `send` to inspect one handoff. Trace follows the same read permissions as the recipient's inbox list. It opens a read-only SQLite snapshot, including when pointed at a restored database.

```bash
tmux-team trace <message-id>
tmux-team trace <message-id> --json
```

The task events show claims, acknowledgements, completion, and any review decisions. A completion receipt includes the linked reply ID, which has its own trace. The wake list shows which attempts this message triggered, the transport, timestamps, failure codes, and any provider response. One wake can alert a role to several queued items. Look for a claim or acknowledgement in the task events to establish that a role picked up the particular item.

For example, `#1 notify_failed` with `binding_missing`, followed by `#2 submitted`, means the runtime accepted the second wake after the role acquired a binding. A `timeout` records what the sender observed. The runtime may already have accepted the wake. An unfinished attempt appears as `in_progress` while its retry lease is active, then as `outcome_unknown` if no result was recorded. Quiet tasks have no attempts.

A new wake attempt records `transport_permission_denied` when its process lacks permission to access the transport. Inspect the next attempt on the same message after a delivery-enabled watchdog ticks. Older attempts retain their recorded code and error details.

Schema 12 records new attempts as they happen. On older histories, trace reports how many attempts have only an aggregate count when that count is available. Manual role-wide notifications stay in the role history. Run the following query against the runtime database to count recurring failures across messages.

```sql
SELECT role, method, failure_code, COUNT(*) AS failures
FROM notifications
WHERE attempt IS NOT NULL AND failure_code IS NOT NULL
GROUP BY role, method, failure_code
ORDER BY failures DESC;
```

## Messages And Routing

Use `send` for one durable message to one role. The body is stored in the runtime store; wake delivery does not type into the pane.

```bash
tmux-team send --to implementer --summary "Fix failing parser test" --body-file task.md
tmux-team send --to collector --summary "Collect failing evidence" --body "Run the focused test and report output."
```

Use correlation metadata when work belongs to a known thread. Reuse one stable `--correlation-key` for retries, follow-ups, and verification of the same logical work.

```bash
tmux-team send \
  --to collector \
  --summary "Verify parser fix" \
  --body-file verify.md \
  --correlation-key parser-regression
```

Use `broadcast` when the same instruction should become one independent message per recipient.

```bash
tmux-team broadcast --from orchestrator --summary "checkpoint" --body "Report status and blockers." --exclude orchestrator
tmux-team broadcast --from orchestrator --summary "collector check" --body "Report test status." --only collector
```

`--only` and `--exclude` are mutually exclusive. Broadcast is not a shared task; every recipient gets its own message id, claim, ack, completion, and optional reply.

Use `broadcast --notice` for durable announcements that should not create claimable inbox work.

```bash
tmux-team broadcast --notice --summary "Policy updated" --body "Read current operating notes." --exclude orchestrator
```

### Reporting lines

To give a team a reporting structure, add the following settings to its existing `team.toml`.

```toml
[team.policy]
hierarchy = true

[roles.trainer.policy]
reports_to = "implementer"
can_send_to = ["collector"]
```

The root is `orchestrator`. Each other role reports to it by default. A role can message itself, its manager, its direct reports, and the peers in its own `can_send_to` list. In this example the trainer can initiate work with the collector. The collector can return a linked result for that delegation. Each peer direction for new work is explicit. Configuration loading checks the reporting tree for cycles and unknown managers.

The rules apply to cooperating agents sharing a local workspace. CLI commands use the actor from the role binding or an explicit global `--actor`. An operator working outside the bound control pane can use `--actor operator`. Bind an MCP server to its role with `TMUX_TEAM_ROLE` in the process environment. A sender label identifies the author in the message. The policy checks the bound actor, including the final destination after a routing hook. Broadcast preflight checks every destination before creating the first delivery. Teams retain their existing routing policy until they enable the hierarchy.

### Reviewed work

The issuer chooses one independent configured role it can contact and states what that role should verify. Here the orchestrator assigns a fix to the implementer and its verification to the collector.

```bash
tmux-team --actor orchestrator send --to implementer --summary "Fix the parser" \
  --reviewer collector --criterion "The parser regression passes in the collector worktree" --review-window 1h
tmux-team --actor implementer inbox next --auto-ack
tmux-team --actor implementer review submit <task-id> --candidate <full-sha>
tmux-team --actor collector inbox next --auto-ack
tmux-team --actor collector review decide <task-id> --candidate <full-sha> \
  --verdict accept --evidence "Ran the parser regression on this revision"
tmux-team --actor implementer inbox complete <task-id> --summary "Verified fix" --reply-to-sender
tmux-team --actor orchestrator review show <task-id>
```

Submission takes a full Git object ID or SHA-256 artifact digest. It queues one linked assignment for the reviewer and starts the review window, which defaults to one hour. The reviewer inspects that exact revision and supplies evidence. Use `--verdict changes` to request another candidate. Submitting a different revision requires a new verdict. Repeating a submission or an identical decision returns the recorded result. The assignee can finish the original task once its latest revision is accepted. Task acceptance and `stable approve` have separate records.

An operator can decide on an outstanding candidate or override its verdict on an active task with `--actor operator`, `--evidence`, and `--reason`. Participants can inspect submissions, decisions, and overrides with `review show`. MCP exposes the same operations through `team_send` (`reviewer`, `criterion`, `review_seconds`) and `team_review` (`show`, `submit`, `decide`). A task that has no designated reviewer follows the ordinary completion flow.

## Inbox Work Loop

Operators can run `tmux-team archive backfill` to import legacy message files, then `tmux-team archive verify` to check every stored body. See [backing up message history](receiving-and-hooks.md#backing-up-message-history).

Roles process inbox work one message at a time.

```bash
tmux-team inbox next --role collector
tmux-team inbox ack <message-id> --role collector
tmux-team inbox complete <message-id> --role collector --summary "Focused test reproduced" --body-file result.md --reply-to-sender
```

Use `--auto-ack` when a role wants claim and acknowledgement to be one step before starting work.

```bash
tmux-team inbox next --role collector --auto-ack
```

Use the verbose and reclaimable surfaces to inspect active or expired work.

```bash
tmux-team inbox list --role collector --verbose
tmux-team inbox list --role collector --state pending
tmux-team inbox reclaimable --role collector
```

`--state pending` is a derived selector with exactly the same meaning as the
`pending=N` status field: queued, notified, retrying, and expired claimed work.
Concrete selectors such as `--state notified` remain available for diagnosis.
Unknown state names are rejected instead of returning a misleading empty list.

Only `inbox next` proves there is nothing left to claim. Do not infer that an
inbox is drained from a narrower concrete-state query.

Use `--reply-to-sender` for delegated role work so the original sender receives a completion notice and wake. A completion notice is local bookkeeping until the goal owner reconciles it. If a non-orchestrator role receives a material delegated result, it should send a concise upward report to `orchestrator` or complete the still-active orchestrator-owned task with `--reply-to-sender`.

After reading acknowledged completion notices, close pure bookkeeping with:

```bash
tmux-team inbox complete-replies --role orchestrator
```

## Active Todos

Use `todo` for role-owned substeps of the active inbox message. Todos are durable execution state for the role that owns the message; they are not assignments and they do not wake other roles.

```bash
tmux-team todo add --role collector --message <message-id> "Run focused test"
tmux-team todo list --role collector --message <message-id>
tmux-team todo done --role collector <todo-id>
tmux-team todo reopen --role collector <todo-id>
tmux-team todo supersede --role collector <todo-id> "Run broader regression"
tmux-team todo recover --role collector
```

Open todos block `inbox complete` by default. Complete, reopen, supersede, or clear the checklist before finishing the message; pass `--allow-open-todos` only as an explicit override.

## Memory And Milestones

Use scratchpad memory for durable role state: long-term goals, current task, blockers, boundaries, stable inputs, owned artifacts, and next action.

```bash
tmux-team memory show --role collector
tmux-team memory append --role collector --body "Active task: reproduce failing parser test; next action: run focused pytest."
```

Append only high-value durable updates near the top. Avoid routine startup, parking, no-pending, command transcript, or "still waiting" notes.

Use milestones for the operator timeline.

```bash
tmux-team milestone add --kind result --summary "Targeted test fixed and passed" --subject-role implementer --tag test
tmux-team milestone add --kind routing --summary "Team started" --team
tmux-team milestone list --today
tmux-team milestone list --subject-role implementer
tmux-team milestone list --team
tmux-team milestone list --since -4h
```

By default, the operator/control plane and orchestrator record milestones. Other roles report evidence through inbox completion and let the orchestrator decide what deserves a milestone. New milestones separate the writer (`recorded_by`) from the subject (`--subject-role`, repeated or comma-separated, or `--team`). The older `--role` flag remains as a legacy single-subject alias.

## Obligations And Watchdogs

Use `obligation` for long-running role commitments that should not stay as acknowledged inbox tasks for hours.

Before parking on an external decision, artifact, or review, the owner checks for an existing obligation, records the next update or review time, and closes it with evidence. From `tt-control`, `obligation list` shows all owners. A role's unqualified list shows its own commitments.

```bash
tmux-team obligation start --role collector --summary "Monitor external run" --goal "Report terminal result" --next-update-in 15m
tmux-team obligation update <obligation-id> --role collector --summary "Heartbeat ok" --next-update-in 15m
tmux-team obligation pause <obligation-id> --role collector --reason "Blocked by prerequisite" --review-in 30m
tmux-team obligation resume <obligation-id> --role collector --summary "Prerequisite resolved" --next-update-in 15m
tmux-team obligation complete <obligation-id> --role collector --summary "Run terminalized"
```

Paused obligations keep their previous summary, store a pause reason and optional review time, and do not count as overdue. When the review time passes, `watchdog` reports `obligation_review_due`. Use `obligation complete --status cancelled` when the obligation is truly terminal.

Use `watchdog` for built-in durable-state checks and optional pressure delivery.

Bootstrap starts one team-wide delivery runner for a multi-role team with an orchestrator. The default `team-supervision` interval is five minutes. `--no-watchdog` leaves runner setup to the operator. Resume restores runners recorded as running in the snapshot. For a team already in flight, use `watchdog list`, then reuse a delivery-enabled team-wide runner or start one with the example below. In an ACP team use `--delivery control-socket`. Check `watchdog status` for the first run and `trace <message-id>` for the retry on the original message.

```bash
tmux-team watchdog
tmux-team watchdog --json
tmux-team watchdog run --once --delivery app-server-turn --notify-role orchestrator
tmux-team watchdog start --name default --interval 15m --description "Keep team state fresh" --goal "Escalate stale work" --notify-role orchestrator --delivery app-server-turn
tmux-team watchdog update default --interval 10m --goal "Escalate stale collector obligations"
tmux-team watchdog pause default --reason "Operator review" --review-in 30m
tmux-team watchdog resume default
tmux-team watchdog list
tmux-team watchdog status default
tmux-team watchdog stop default
```

`watchdog start` opens or reuses a visible tmux window named `tt-watchdogs`. Each runner gets its own titled pane such as `tt-watchdog-default`, and the window is tiled after each spawn. Runner state is stored in SQLite, appears in `status --verbose` and `dashboard`, and `pane list --all` marks watchdog panes as `infrastructure=watchdog`.

Bare `watchdog` reports findings. A delivery-enabled `watchdog run --once` or `watchdog start` can retry due wakes and queue an escalation. Use `--notify-role` to choose who receives it. A scoped runner defaults to the role's manager when hierarchy is enabled, or the scoped role otherwise. A team-wide runner defaults to `orchestrator` if configured, then the first role. An active escalation with the same correlation key suppresses duplicate messages while its failed wake remains eligible for retry.

Paused watchdog runners remain non-terminal, preserve the last finding summary, suppress repeated findings from that runner, and surface review-due reminders through single-shot `tmux-team watchdog`. Use `watchdog stop` when the runner should end.

Use `inbox complete NOTICE --resolved-by EVIDENCE_MESSAGE --summary "Verified result"` after checking the evidence for a native pickup alert. The watchdog keeps the original in its report and `trace ORIGINAL` shows why it stopped generating pickup pressure. [Delivery notice handling](receiving-and-hooks.md)

For an active or blocked obligation, `--next-update-in` records the checkpoint the runner can act on. A delivery-enabled runner checks on its five-second delivery poll and on each full scan. After any configured `--obligation-grace-seconds`, it queues one reminder to the obligation owner. If the same deadline is still outstanding one runner interval after enqueue, it queues one escalation to `--notify-role` or the owner's supervisor when that is a different configured role. An inbox acknowledgement alone leaves the deadline outstanding. Updating the deadline, pausing or finishing the obligation retires unclaimed notices for the old deadline. Active outcome supervision can reuse the same notices as it follows the reporting line.

## Pane Supervision

Use pane commands only for live observation. Pane output is not proof of delivery, acknowledgement, or completion.

```bash
tmux-team pane list --all
tmux-team pane capture collector --lines 120 --offset 40
tmux-team pane capture collector --summary --lines 120 --summary-timeout 60 --summary-max-bytes 20000
```

`pane capture --summary` asks `codex exec` for compact JSON from bounded pane output; it sends the prompt through stdin, caps captured text with `--summary-max-bytes`, and bounds the call with `--summary-timeout`.

## Codex Context And Wake Delivery

For Codex context resets, configure a `SessionStart` hook with matcher `startup|resume|clear|compact` that runs:

```bash
tmux-team codex session-context
```

Bootstrap connects managed TUIs to a private Codex app-server Unix socket. For a manual binding, set `endpoint` to
an absolute Unix endpoint such as `unix:///path/to/app-server.sock`.

```bash
codex app-server --listen "$endpoint"
codex --remote "$endpoint"
tmux-team codex bind implementer --endpoint "$endpoint" --thread-id <thread-id>
tmux-team send --to implementer --summary "..." --body-file task.md --notify-method app-server-turn
```

`app-server-turn` queues a normal wake to the role's thread. An urgent wake starts or steers a turn immediately.

ACP TUI delivery uses `control-socket`: `tmux-team send` writes the durable task to SQLite, sends a compact wake to
the role's private Unix socket, and Toad queues an ACP `session/prompt`. The task body is never sent through the
socket. Urgent wakes are marked urgent and repeated inbox wakes use `coalesceKey="inbox"`.

## ACP Same-Session Configuration

List every option advertised by a live ACP role:

```bash
tmux-team runtime options implementer
```

The output includes each option ID, category, type, current value, and select
choices. Unknown categories and grouped choices remain visible.

Change one or more advertised options without starting a new session:

```bash
tmux-team runtime configure implementer \
  --set '<config-id>=<advertised-value>' \
  --set '<boolean-id>=true'
```

`runtime configure` requires an idle, non-quiesced Toad session and uses the
role-state-change authorization policy. It accepts only exact advertised
select values and lowercase `true` or `false` for booleans. Changes are sent
sequentially. Each returned complete option list is authoritative, must retain
the same session ID, and must confirm the requested value. Confirmed state is
persisted in `acp_config`; the first `model`, `thought_level`, and `mode`
categories also update `acp_model`, `acp_effort`, and `acp_mode`. A later
failure preserves earlier confirmed changes and their audit events; no rollback
or new session is claimed.

These commands require Toad's `configOptions`/`setConfig` control actions. The
`tmux-team[acp]` extra pins the compatible Toad revision.

## ACP Runtime Handoffs

Inspect the current provider session and lineage:

```bash
tmux-team runtime show implementer
```

At an idle safe point, create a provider-neutral handoff capsule and put the
role into draining:

```bash
tmux-team runtime prepare implementer \
  --summary "Parser fix is implemented; focused test passes; run the full parser suite next." \
  --body-file result.md
```

Replace the ACP provider/model session in the same visible pane:

```bash
tmux-team runtime switch implementer \
  --acp-agent-command 'claude-agent-acp' \
  --provider claude \
  --model sonnet \
  --effort high \
  --handoff-file .tmux-team/runtime/handoffs/implementer/<handoff>.md
```

The supported provider presets are `cursor` (`agent acp`), `codex` (`codex-acp`), and `claude`
(`claude-agent-acp` for Claude Code).

Startup guidance can be selected team-wide with `--instruction-profile compact|guided` and overridden per role with
`--role-instruction-profile ROLE=PROFILE`. Both profiles mandate loading the same `start-tmux-team` skill and invariants;
the profile changes repeated prompt detail, not the operating contract. Resume accepts the same switches as overrides.
Put provider-specific flags in `--acp-agent-command`. `--model` and
`--effort` must match values advertised by the replacement session. Switch confirms them before sending recovery. Use
`--dry-run` to inspect the `tmux respawn-pane` command without mutation. An
active turn is refused by default; `--cancel-active` requests cooperative
cancellation and still requires the TUI to reach idle.

Only the latest capsule emitted by `runtime prepare` for that role is accepted. Its digest and source session must
still match; arbitrary, edited, stale, or cross-role files are rejected. Optional handoff bodies are capped at 16,000
characters. Before pane replacement, Toad's control socket atomically quiesces new external prompts; an idle status
check alone is not treated as a safe boundary.

The switch creates a new provider conversation. Use `runtime configure`, not a
handoff, for options advertised by the current session.

## Runtime State

Config lives at `.tmux-team/team.toml` by default. Runtime state lives in the configured runtime directory and includes:

- `team.sqlite` for messages, todos, obligations, role state, notifications, events, and stable commits;
- `events.jsonl` for append-only audit;
- `milestones.jsonl` for append-only operator milestones;
- `messages/*.md` for message bodies;
- `sleeps/*.toml` for operator-facing sleep/restart snapshots.
- `handoffs/<role>/*.md` and `handoffs/<role>/lineage.jsonl` for bounded ACP
  runtime-switch continuity and provenance.

Persistent storage defaults to `.tmux-team/runtime`. Override it with `--runtime-dir`, `TMUX_TEAM_HOME`, or `[team].runtime_dir` in `.tmux-team/team.toml`; that is also the precedence order.

## Sleep And Resume

Use `sleep` to snapshot and stop managed role, app-server, and watchdog windows without killing `tt-control`.

```bash
tmux-team sleep
tmux-team sleep --dry-run
tmux-team sleep --acp-resume-policy exact
```

Use `resume` to restore from `.tmux-team/runtime/sleeps/latest.toml` or a chosen snapshot. If no graceful sleep snapshot exists, `resume` builds a recovery snapshot from durable `team.toml` and SQLite runtime state when the role thread ids, app-server endpoints, worktrees, and running watchdog rows are available.

For ACP, `exact` requires saved and currently advertised `session/load` capability and verifies the restored session
ID. `handoff` is an explicit fresh-session recovery from the saved capsule. Override only intentionally:

```bash
tmux-team resume --acp-resume-policy handoff
```

```bash
tmux-team resume
tmux-team resume --dry-run
tmux-team resume --snapshot .tmux-team/runtime/sleeps/<snapshot>.toml
tmux-team resume --no-reactivate-roles
tmux-team resume --no-truecolor
```

Resume verifies saved Codex threads, restores their model, reasoning effort, profile, and compatible config overrides,
and reinstates running watchdogs. Codex restores permissions from the saved thread. Set permissions when creating new
role threads with `bootstrap`. The dashboard displays the last service tier reported by each bound thread after reconnection.

Resume also reapplies the default tmux truecolor session options unless `--no-truecolor` is passed.

Record or inspect operator recovery metadata:

```bash
tmux-team operator show
tmux-team operator bind --pane %0 --codex-thread-id <thread-id>
```

The `[operator]` table is metadata for the human/control pane. It is not a managed role and does not receive inbox work.

### Dispatcher handoffs

For a team on the same machine, use the native route. Run the following **from the Codex conversation you use to direct the team**, with the team's config path. The local account's app-server validates that thread. Future blockers, decisions and team completions appear there. Each decision carries the return command for relaying the operator's answer to the orchestrator.

```bash
tmux-team --config /path/to/team.toml --actor operator operator bind-dispatcher "$CODEX_THREAD_ID"
```

Bootstrap captures the invoking Codex process's `CODEX_THREAD_ID` and its account's local app-server socket under `CODEX_HOME`. For another local app-server pass `--dispatcher-thread` and `--dispatcher-endpoint`. A shell launch can run unbound. The binding lives in the runtime SQLite database and survives sleep/resume. For existing teams, bind the launching conversation explicitly. Use its own Codex account or pass its local endpoint.

```bash
tmux-team operator bind-dispatcher <launching-thread-uuid>
tmux-team milestone add --team --kind blocker --summary "Which destination can receive the build?" --ref "$ASSIGNMENT"
tmux-team milestone add --team --kind completion --summary "Candidate verified and accepted" --ref "$CLOSED_ROOT"
tmux-team operator show
```

An operator or orchestrator milestone of kind `blocker` or `decision` sends one handoff, including when the subject is a single role. `completion` and `complete` send only for team scope. Use `result` for intermediate progress. Include the exact question or outcome in the summary and use a reference for detailed evidence. The receiver gets a bounded excerpt of the milestone body. Keep approvals in the owner's conversation.

The milestone and its handoff intent commit together in SQLite. A native Codex queue receipt appears as `queued`. An offline or inaccessible endpoint leaves the notice `pending` for a team-wide delivery watchdog. If a receipt is lost, the watcher checks the destination queue and recent turns before reporting it as `uncertain`. An operator can run `operator retry-dispatch <notice-uuid>` immediately. Use `--confirmed-absent` only after checking the original thread for that notice ID. The dashboard and verbose status flag outstanding handoffs.

Native role-to-role sends use the control-plane delivery queue independently of the watchdog. Other sends can use the delivery watchdog's five-second check for due socket permission retries. A decision notice includes the local inbox command for relaying the owner's answer to the orchestrator and its correlation key. [Native delivery and pickup](receiving-and-hooks.md#native-handoffs)

Binding a thread sends future handoffs. Use `retry-dispatch` on an individual `unbound` notice to forward it after binding. Rebinding supersedes still-pending notices for the previous destination. Milestones recorded before the upgrade are historical and require a fresh handoff if still actionable.

## Extensions

Project-local extensions live under `.tmux-team/extensions/<name>/extension.toml`.

```bash
tmux-team ext list
tmux-team ext doctor
```

See [Extensions](extensions.md).
