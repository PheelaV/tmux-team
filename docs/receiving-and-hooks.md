# Receiving and Hooks

## Message Receiving

`tmux-team` uses app-server wake for Codex role panes and an explicit durable claim loop for work. Roles do not run hidden background pollers.

The durable message lives in SQLite. After startup, resume, or wake, a role receives work by running:

```bash
tmux-team memory show --role implementer
tmux-team inbox next --role implementer
tmux-team inbox ack <message-id> --role implementer
tmux-team todo add --role implementer --message <message-id> "Run focused regression"
tmux-team inbox complete <message-id> --role implementer --status fixed --summary "..." --body-file result.md --reply-to-sender
```

`inbox next` atomically moves the next claimable message from:

```text
queued/notified/retrying -> claimed
```

It claims one message. If a wake says there are multiple pending messages, the role should:

```text
memory show -> inbox next -> ack -> optional active todos -> do work -> memory update only for high-value durable changes -> complete todos -> complete --reply-to-sender -> inbox next again
```

and repeat until `inbox next` reports no pending messages. This keeps claim leases and completion evidence attached to one task at a time instead of letting a role hoard the whole backlog.

For read-only inspection, `tmux-team inbox list --state pending` uses the same
definition as `status pending=N`: queued, notified, retrying, and expired claimed
messages. A concrete-state filter such as `--state queued` is intentionally
narrow and must not be used as a drain check. `inbox next` remains the
authoritative claim-and-drain operation.

If `inbox next` reports no new pending messages but the role already has claimed or acknowledged work, it points at that active message and any open todos. Use `tmux-team todo recover --role <role>` after context reset to rebuild the active subplan from durable state.

Ordering is by priority first, then creation time:

```text
urgent -> high -> normal -> low
```

Messages blocked by role state, such as `blocked_by_role_paused`, are recorded but not claimable.

## Backing up message history

New deliveries store their UTF-8 body in SQLite. Identical bodies share one content hash. Large bodies use compression when it saves space. Message IDs, recipient state and reply links stay independent. The CLI still prints a readable Markdown path for existing integrations.

Before opening an older team with the new CLI, take a backup of its runtime directory with the team stopped. Schema version 10 introduces the body archive. To import existing file-backed messages, run these commands from the operator session:

```bash
tmux-team archive backfill
tmux-team archive verify
```

Backfill commits each imported body and can be rerun after interruption. If a legacy file is missing, the command reports its message ID and path. Restore the file and rerun both commands. Verification exits successfully when every message has a SQLite body with the expected checksum.

Once verification passes, a consistent SQLite backup contains the inbox history including message bodies. Use the SQLite online backup API or the sqlite3 shell's `.backup` command for a live database. Run verification on the restored database. A body read recreates a missing Markdown copy in the restored runtime directory. Back up team configuration, role scratchpads, and sleep snapshots separately for a full team restore.

## Wake-Up

Each queued task sent with wake delivery has a SQLite wake request. A two-minute lease makes an interrupted attempt retryable. An uncertain external submission can ring the same inbox twice. Claiming still operates on one durable message. Quiet sends have no wake request.

### Native handoffs

Native multi-role bootstrap and resume start delivery in the existing Codex control-plane pane, including with `--no-dashboard --no-watchdog`. For an active native recipient, a native sender commits the message and wake together. The control plane checks the queue every two seconds. It runs the configured notification hooks and submits the wake against the recipient's current binding. `trace MESSAGE` shows the transport receipt and the separate claim or acknowledgement.

After two failed attempts, a terminal delivery error, a recipient becoming inactive before pickup, or five minutes without pickup after a submitted wake, the sender gets one linked inbox notice. The original assignment stays available. Inspect its current state before retrying or reassigning it. The dashboard keeps recovered failures in history. A stale delivery heartbeat with outstanding handoffs appears in its alerts.

When you verify that another message contains the result or that a replacement owner has accepted the work, claim the delivery notice and record that message as evidence.

```bash
tmux-team inbox complete "$NOTICE" --resolved-by "$EVIDENCE_MESSAGE" --summary "Verified the recipient's replay"
```

Use an acknowledged or completed message you can trace. Messages with known task roots must share a root. When either root is missing, the evidence must involve a participant in the original handoff. `trace ORIGINAL` records the disposition and both message IDs. Completing the notice with an ordinary summary records only its closure.

For an outstanding pickup after a successful wake, the periodic watchdog gives the sender one runner interval from creation of the delivery notice to respond. An urgent handoff or an explicitly closed notice without evidence can receive pressure at the next scan. Once evidence is recorded, an unclaimed original remains in the watchdog report while its duplicate pickup wake is suppressed. Transport errors, review deadlines, and obligation checkpoints retain their own checks.

Other structured sends retain direct delivery and watchdog retry. The retry delay starts at five seconds and doubles to a five-minute cap. Retries wait while a role is paused.

At startup the control plane adopts outstanding native handoffs from an older installation. Existing wake attempts, retry times and successful submissions carry forward.

Run `tmux-team watchdog run --once --delivery app-server-turn` for a single recovery tick or keep a visible delivery-enabled runner active. A bare watchdog check reports findings. Aged wake-requested tasks produce `unclaimed_pending` findings, including normal priority. Pending reviews have their own deadline. With hierarchy enabled, a role-scoped escalation goes to its manager unless a notification target is configured. Verbose status shows the last wake attempt, the last recorded structured-runtime response, and the last task checkpoint separately. A runtime acknowledgement confirms transport activity.

For new completions, SQLite commits the result, requested linked reply, and wake intent together. Retry a completion with the same result and reply options after a disconnect. The recorded receipt identifies the existing reply. Changing the result on retry reports a conflict. Earlier completed tasks retain their original records. Earlier queued tasks without a recorded wake intent can still be woken with `tmux-team notify <role>`.

Non-app-server roles have two tmux notification modes, but only one should be considered safe by default.

### `display-message`

This is a human-visible tmux status-line marker:

```bash
tmux display-message -t <pane> "[tmux-team] N pending message(s). Run: tmux-team inbox next --role <role>"
```

It does not wake an idle agent because the agent does not see tmux status messages as user input.

This is the default for human-visible panes. It should be treated as a visible marker for the operator, not a delivery guarantee.

### `send-keys`

This is an explicit unsafe/debug wake-up path:

```bash
tmux send-keys -t <pane> "You have N pending tmux-team inbox message(s). Run ..." Enter
```

It still does not inject task content. It submits only a short inbox-check prompt, and the agent must claim durable task content from SQLite.

However, it can still collide with a human or agent composer. It is not safe as a default delivery mechanism for a human-visible Codex TUI pane.

The implementation now fails closed if tmux reports the pane is in a mode such as copy mode:

```text
notify_deferred: pane is in tmux copy/mode; not sending keys
```

The queued message remains claimable, and the notification attempt is recorded. This handles the known copy-mode edge case, but it still cannot prove that a Codex prompt composer is empty.

Use `send-keys` only when an operator or external pane-state guard has established that the pane is idle and the composer is empty:

```toml
[roles.implementer]
pane = "example-team:1"
notify_method = "send-keys"
```

Or force it from the CLI:

```bash
tmux-team notify implementer --method send-keys
tmux-team send --to implementer --summary "..." --body-file task.md --notify-method send-keys
```

## Correct Wake-Up Boundary

For wakeable Codex roles, the service should not wake an interactive TUI through tmux stdin.

Use Codex app-server remote TUI mode instead:

```text
tmux-team queue
  -> app-server queue (normal) or turn/start (urgent)
  -> pane-resident Codex TUI receives the wake
  -> service records submission status
```

The agent remains in the tmux pane. The difference is that the pane is connected to Codex through app-server, and `tmux-team` submits turns through the app-server control protocol instead of terminal keystrokes.

Normal wakes queue behind an active turn. Urgent wakes can steer an active turn at a safe point.
To bind a role to a dedicated server manually, set `endpoint` to an absolute Unix socket path.

```bash
codex app-server --listen "$endpoint"
codex --remote "$endpoint"
tmux-team codex bind implementer --endpoint "$endpoint" --thread-id <thread-id>
tmux-team send --to implementer --summary "..." --body-file task.md --notify-method app-server-turn
```

The normal startup path is `tmux-team bootstrap`, which creates role panes and discovers their app-server thread IDs for you.

### Experimental ACP TUI Boundary

The external ACP runtime launches one visible Toad TUI per role. Toad owns the configured ACP child command and
session state; tmux-team does not speak ACP directly:

```text
tmux-team queue
  -> private role Unix socket
  -> Toad's external prompt queue
  -> ACP session/prompt
  -> provider output and tool activity remain in the visible pane
  -> role claims durable inbox work
```

This avoids tmux stdin and preserves the human composer. Each role uses a unique mode-`0600` socket. Bootstrap waits
for versioned `ping` and `status` responses before sending the startup prompt. Wakes use `prompt` with the saved
`sessionId` and `coalesceKey="inbox"`. Toad prioritizes urgent work when dispatching queued prompts. ACP exact resume uses the
provider's negotiated `session/load` capability; explicit handoff resume creates a fresh session from durable state.

The same socket exposes live ACP session configuration when Toad advertises
`configOptions`/`setConfig`. `runtime options` is observational.
`runtime configure` is role-state-change authorized, requires idle and stable
session identity, and validates only the IDs, select values, and boolean types
advertised by Toad. Every confirmed full response replaces stored
`acp_config`, updates category summaries, and appends same-session lineage. It
does not send inbox data, quiesce for replacement, create a capsule, or start a
new provider session.

Replacing an ACP provider/model command is a controlled session boundary.
`runtime prepare` drains the role before confirming an idle, empty TUI queue and captures bounded durable role state
without task bodies. `runtime switch` accepts only that role's latest unchanged capsule for the same source session,
atomically quiesces external Toad prompts, respawns Toad in the same pane, waits for a new session, records lineage,
and sends one recovery prompt. A switch never
injects a full transcript or treats provider conversation IDs as role identity.

ACP inbox wakes intentionally share `coalesceKey="inbox"`; they only signal that durable work exists. Notice wakes use
`coalesceKey="notice:<message-id>"`, preserving distinct announcements while allowing retries of one notice to coalesce.

`app-server-turn` submits a short wake turn that tells the role durable inbox work exists. The wake turn is deliberately blunt. It does not restate the skill, command syntax, scratchpad rules, ack/complete syntax, or role boundaries. Role panes spawned by bootstrap already received the startup prompt and have the `start-tmux-team` skill available; the wake is only an interrupt that says "claim durable inbox work now."

The wake does include a compact subject line for the highest-priority pending message: sender, priority, summary, total pending count, and urgent count. It never includes the durable task body. If the highest-priority message is urgent, the wake explicitly tells the role to stop at the current safe point, claim the urgent message before continuing other work, then drain by priority.

Role panes spawned by bootstrap are bound to team config and role, but Codex tool shells do not always inherit pane-local env. Bootstrap therefore gives each role startup prompt explicit `--role <role>` commands. Short commands are still supported when discovery works. The fast path is `TMUX_TEAM_CONFIG` and `TMUX_TEAM_ROLE`; fallback discovery uses the role worktree `.tmux-team/team.env` pointer, tmux pane role option, and cwd inference when that is unambiguous. Shared worktrees intentionally do not get a single role value in `.tmux-team/team.env`.

Each spawned role also receives a startup prompt that tells it to load the `start-tmux-team` skill, read scratchpad memory, then claim inbox work or park. Scratchpads are top-loaded operational memory, not transport: use them for long-term goals, role boundaries, current task, blocker, stable inputs, owned artifacts, and next action. Use `tmux-team memory append --body "..."` only for high-value durable updates; it records the newest note near the top of the file. Routine startup, parking, no-pending, and "still waiting" notes should not be appended.

Role todos are the durable active-message checklist. They are useful when work has several execution steps that should survive context compression, pane restart, or sleep/resume, but they are not a second inbox and they do not wake other roles. Mark real finished steps with `todo done`; use `todo supersede` when a step is obsolete and replaced by a new one. Open todos block `inbox complete` unless the caller explicitly passes `--allow-open-todos`.

If the wake says `N pending` with `N > 1`, the role follows its loaded tmux-team role loop and drains one durable inbox message at a time until `inbox next` returns no pending work.

`--reply-to-sender` is the lazy conversational path: completion is recorded on the original message, and a reply message is queued back to the sender when the sender is a managed role. Use `--summary` for the concise result and `--body` or `--body-file` for evidence, test output, or handoff detail that should travel with the completion reply.

Completion notices are local bookkeeping until the goal owner reconciles them. If a non-orchestrator role receives a completion notice that changes team-level state, stable commit readiness, blocker state, external run status, or an operator-visible result, it should forward a concise result to `orchestrator` or complete the still-active orchestrator-owned task with `--reply-to-sender`. Do not rely on a p2p completion notice alone to close team-level work.

Broadcast is just repeated durable send:

```bash
tmux-team broadcast --from orchestrator --summary "checkpoint" --body "Report status and blockers." --exclude orchestrator
tmux-team broadcast --from orchestrator --summary "collector check" --body "Report test status." --only collector
```

It creates one message per recipient. Each recipient has a separate message id, claim, ack, completion, and reply path. The orchestrator should use those per-role states rather than treating a broadcast as one shared task. Use either `--only` for a positive role filter or `--exclude` for a negative role filter; those switches are mutually exclusive.

For live supervision, the orchestrator or operator can inspect recent pane output:

```bash
tmux-team pane capture collector --lines 120 --offset 40
```

Pane capture is observation, not delivery. Use `--lines` or `--limit` for how much history to print, and `--offset` to page back from the newest output. It is useful for intermediate progress, approval prompts, visible test output, or stuck turns that have not yet been summarized in scratchpad memory or inbox completion. It must not be used to decide that a message was delivered or completed.

## Codex Reset Recovery

The initial role spawn prompt remains the normal first-turn instruction. It tells the role to load the `start-tmux-team` skill, read memory, then claim inbox work or park.

For context resets, use Codex's native `SessionStart` hook to inject the same role contract again from durable state. Configure it for `startup|resume|clear|compact` and have it print `tmux-team codex session-context` output:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "tmux-team codex session-context",
            "statusMessage": "Loading tmux-team role context"
          }
        ]
      }
    ]
  }
}
```

This hook is not a replacement for the startup prompt and is not a task. It only restores the role/framework context, current scratchpad excerpt, pending count, config path, and role loop after Codex starts, resumes, clears, or compacts a session. User messages, system/developer instructions, and claimed inbox task bodies still take precedence.

Do not rely on `PostCompact` for role-contract injection. Current Codex hook behavior supports model-context injection through `SessionStart`; the `compact` SessionStart source is the reset-safe path after compaction.

Milestones are the broad operator timeline, separate from the inbox and scratchpads. Record only durable achievements or state changes:

```bash
tmux-team milestone add --kind result --summary "Targeted tests passed" --subject-role implementer --tag test
tmux-team milestone list --today
tmux-team milestone list --since -4h
```

By default, non-orchestrator roles do not write milestones. They complete their inbox message with evidence; the orchestrator records a milestone only if the result is important enough for the operator timeline. Use `--subject-role` for role-scoped events and `--team` for team-wide events so dashboard filtering can distinguish writer from subject.

The agent reads the task body through the durable inbox after it claims the message.

## Role Permissions

Wake delivery through app-server solves prompt-composer corruption, but it does not by itself authorize a role agent to run local control commands.

If a role is expected to send or notify other roles, launch the managed role panes with an appropriate Codex profile or explicit YOLO mode:

```bash
tmux-team bootstrap --project-root . --role-profile tmux-team-role
tmux-team bootstrap --project-root . --role-yolo
```

`--role-profile` passes `--profile <name>` to each managed role TUI. Use this for a narrower policy when one is available.

`--role-yolo` passes Codex `--dangerously-bypass-approvals-and-sandbox` to each managed role TUI. This prevents command approval and sandbox prompts from parking role-to-role messaging, but it is all-or-nothing for those role panes. Use it only when the project/worktree itself is the accepted external sandbox.

Current Codex CLI supports non-interactive session resume:

```bash
codex exec resume <session-id> "prompt text"
```

That prompts a saved conversation through a separate Codex process. The pane-resident path uses app-server wake delivery.

## Test Harness Driving

The deterministic smoke tests also use `tmux send-keys ... Enter` to drive fake shell agents.

That is test automation. The production `send-keys` wake-up path sends only the inbox-check prompt, not task bodies.

## Hooks

There is now a first project-local extension hook implementation for message and notification operations.

Project extensions live under:

```text
.tmux-team/extensions/<extension-id>/extension.toml
```

The current executable-hook surface includes:

- `message.before_create`;
- `message.created`;
- `message.before_claim`;
- `message.claimed`;
- `message.acknowledged`;
- `message.before_complete`;
- `message.completed`;
- `notification.before`;
- `notification.after`;
- `notification.failed`.

Hooks run through the shared `TeamService`, so CLI and MCP message paths use the same extension behavior. Validate extensions with:

```bash
tmux-team ext list
tmux-team ext doctor
```

### Native permission events

With balanced permissions, tmux-team starts a visible listener in the app-server window. With an externally supplied server it shares a managed role's window. It attaches to the launched role thread IDs over the native protocol, reconnects after a disconnect and receives pending requests again. Sleep and resume restore the listener with the saved roles. Codex 0.170 supports these events. The listener needs no globally installed shell hook.

- Automatic review start and completion record the turn, item, review ID, action kind, risk and decision. A denial, timeout or aborted review opens a supervisor inbox item. The worker can continue the turn.
- Native `PermissionRequest` hook runs and blocked hook outcomes are recorded when Codex emits them. The audit excludes command arguments, hook output, prompts and review rationale. The native thread retains the detailed context.
- For a remaining interactive shell, file or permission grant, the listener declines the action or returns an empty grant. The request, response sent and native resolution have separate audit events. Human-only checkpoints and requests for input are escalated. After two minutes of continuous waiting on the same turn, the listener saves a recovery submission and interrupts that turn. Codex pauses automatic queue dispatch after interruption, so the listener explicitly starts the saved submission when the thread is idle. The worker can park the affected step and continue independent work. The original assignment stays in SQLite.
- The event log is in SQLite and in the runtime's `events.jsonl`. Use `tmux-team codex audit implementer --json` to inspect one role. Listener attachment and disconnects are visible there. Codex can replay pending requests after a disconnect. Completed transient events during a disconnect may be absent.

The team-owned app-server exposes the shared runtime directory and the standard `.tmux-team/memory` directory as writable roots for workspace-write roles. Custom scratchpads outside those locations need their own native permission configuration. An externally supplied app-server owns its folder trust and additional writable roots. Resumed threads keep their saved native permissions.
