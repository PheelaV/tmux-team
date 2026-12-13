---
name: start-tmux-team
description: Bootstrap and operate a pane-resident Codex or experimental external ACP TUI agent team with tmux-team. Use when the user asks to start, spawn, initialize, resize, or coordinate a tmux agent team; wants a default orchestrator/implementer/collector/trainer setup; or wants reliable agent wake delivery without tmux prompt injection.
---

# Start Tmux Team

Use `tmux-team` as the control plane for visible agent roles in tmux. The dispatching Codex thread can be outside the team. Check its return address with `tmux-team operator show`. Do not manually paste role work into panes with `tmux send-keys`.

## Reference Routing

For remote launches, capture the operator's local Codex thread and run `tmux-team relay listen` on the launcher. Bind the team with `--relay-key-file` at bootstrap. Relay an explicit answer with the command in the handoff, then verify the team message ID with `relay status`.

Use this file for ordinary bootstrap, role startup, and day-to-day operation.

Read `references/invariants.md` when changing tmux-team behavior, debugging delivery/layout/lifecycle/recovery, migrating an existing team, or resolving a conflict between runtime state and expectations. Read `references/team-shapes.md` only for non-default role shapes. Read `references/acp-runtime.md` before bootstrapping, operating, or switching an external ACP TUI runtime; Codex-only teams do not need it.

For full command details, use the repo docs: `docs/cli-reference.md`, `docs/receiving-and-hooks.md`, `docs/live-demo.md`, and `docs/invariants.md`.

## Preflight

Verify the CLI exists before running it:

```bash
command -v tmux-team
```

If it is missing, stop and tell the user:

```text
tmux-team CLI is not installed. Install it with:
uv tool install git+https://github.com/PheelaV/tmux-team.git

or:
pipx install git+https://github.com/PheelaV/tmux-team.git
```

## Bootstrap

Start from the target project root:

```bash
tmux-team bootstrap --project-root . --goal "USER_GOAL"
```

For an explicitly requested external ACP TUI team, read `references/acp-runtime.md`, complete its provider preflight,
and use its bootstrap and permission guidance. Do not apply ACP setup to the default Codex runtime.

Default roles:

```text
orchestrator, implementer, collector, trainer
```

Ask only when the project root, goal, or team shape is genuinely ambiguous. `--goal` and `--goal-file` are operator-to-orchestrator inputs only: objective, boundaries, and success criteria. Do not write them as role runbooks; the orchestrator decomposes work into role inbox messages.

For explicit shape or layout:

```bash
tmux-team bootstrap \
  --project-root /path/to/project \
  --session tt-my-team \
  --roles orchestrator,implementer,collector,trainer \
  --agent-layout grouped \
  --goal-file /path/to/goal.md
```

Use `--agent-layout separate-windows` only when the operator wants one tmux window per role.

For existing multi-worktree teams, preserve role worktrees:

```bash
tmux-team bootstrap \
  --project-root /repo/main \
  --session tt-my-team \
  --roles orchestrator,implementer,collector,trainer \
  --role-worktree orchestrator=/repo/main \
  --role-worktree implementer=/repo/main \
  --role-worktree collector=/repo/main-collector \
  --role-worktree trainer=/repo/main-trainer \
  --allow-shared-worktree orchestrator,implementer \
  --goal-file /path/to/goal.md
```

If user instructions or exports mention separate worktrees but no mapping is provided, stop and ask for the generic role-to-path mapping. Do not silently launch every role from `--project-root`.

For unattended native Codex roles, use `--codex-permissions balanced`. When the operator authorizes an unrestricted orchestrator, add `--orchestrator-yolo`. Inspect a blocked role with `tmux-team codex audit <role>`. Resolve its assignment within the authorized worktrees, job ownership and resource budget. The operator can declare recurring folder trust in `~/.config/tmux-team/codex.toml` using `trusted_roots`.

For a custom provider permission policy, select the operator's profile.

```bash
tmux-team bootstrap --project-root . --role-profile tmux-team-role
tmux-team bootstrap --project-root . --role-yolo
```

Use `--role-yolo` only when the operator accepts Codex allow-all/no-sandbox mode for every managed role pane.

Codex bootstrap creates or updates:

- `tt-control` for the runtime-matched operator agent, not a managed role: Codex for Codex teams, Toad for ACP teams;
- `tt-app-server` for isolated `codex app-server` transport;
- visible role panes in grouped `tt-agents` by default;
- per-role Codex remote TUI sessions launched with `codex --cd <role-worktree> --remote ...`;
- `.tmux-team/team.toml`, `team.sqlite`, pane metadata, env discovery files, and scratchpad memory;
- the initial orchestrator inbox message and app-server wake when a goal is provided.

ACP TUI bootstrap runs a Toad operator agent in `tt-control`, visible `tt-agents` panes, and private role control
sockets; the control agent is not a role and receives no inbox work. The detailed runtime contract is in
`references/acp-runtime.md`.

For ACP teams, `--acp-provider kimi|cursor|codex|claude` selects the local stdio adapter. Use `--acp-agent-command`
for flags or a pinned executable for the selected provider. Keep provider credentials and permissions external.

After startup, report the tmux session, config path, app-server endpoint, role thread IDs, and attach command:

```bash
tmux attach -t <session>
```

## Operator Commands

Use durable state first:

```bash
tmux-team status --verbose
tmux-team send --to implementer --summary "..." --body-file task.md --notify-method app-server-turn
tmux-team broadcast --from orchestrator --summary "checkpoint" --body "Report status and blockers." --exclude orchestrator
tmux-team inbox list --role orchestrator --state pending --verbose
tmux-team pane capture collector --lines 120 --offset 40
tmux-team milestone list --today
tmux-team obligation start --role collector --summary "Monitor verification" --next-update-in 15m
tmux-team watchdog start --name default --interval 15m --notify-role orchestrator --delivery app-server-turn
tmux-team role pause trainer
tmux-team runtime show implementer
tmux-team runtime options implementer
tmux-team runtime configure implementer --set '<config-id>=<advertised-value>'
tmux-team sleep
tmux-team resume
```

Inside managed role panes, prefer short commands such as `tmux-team memory show` and `tmux-team inbox next` when role discovery works. Use explicit `--role <role>` or `--config <path>` when running from scripts, shared worktrees, or uncertain shells.

## Role Runtime Contract

Each spawned role must have this skill available in its active agent's skill directory (`CODEX_HOME` for Codex;
provider-specific for ACP). The role startup prompt loads the skill, reads scratchpad memory, then claims inbox work
or parks.

Bootstrap supports `compact` and `guided` instruction profiles. Both require this skill and its invariants to be loaded;
the profile controls repeated startup-prompt detail only. Do not infer a profile from provider or model names. Use
`--instruction-profile` for the team default and `--role-instruction-profile ROLE=PROFILE` for explicit role overrides.

Use Codex `SessionStart` hooks for `startup|resume|clear|compact` recovery. The hook should print `tmux-team codex session-context`; that output restores the role, config, scratchpad path, pending count, contract version, and loop. It is not a task body.

Do not reread the full skill on ordinary app-server wakes when the role contract and loop are already loaded. Reread on first startup, resume after sleep, SessionStart recovery, explicit operator request, or contract/version mismatch.

App-server wakes are blunt interrupts. They say durable inbox work exists; the task body must be claimed from SQLite inbox state.

ACP provider replacement is a lifecycle boundary, not an ordinary wake. Follow the prepare/switch/recovery contract in
`references/acp-runtime.md`.

For a same-session ACP option change, inspect `runtime options` first and use
only advertised IDs and values. `runtime configure` requires an idle,
non-quiesced session, applies repeated `--set` values sequentially, and keeps
earlier confirmed changes if a later one fails. It does not create a runtime
handoff or a new provider session.

Role loop on startup or wake:

1. Confirm the tmux-team role contract is loaded; after a Codex context reset, run `tmux-team codex session-context`.
2. Run `tmux-team memory show` before claiming work.
3. Run `tmux-team inbox next`.
4. If no message exists, park without writing routine idle memory.
5. Ack the claimed message.
6. Compare message instructions with scratchpad boundaries; ask orchestrator on conflict.
7. Use `tmux-team todo` for active-message substeps that should survive reset.
8. Do the work from the role worktree.
9. Before long work, completion, or parking, update memory only for material durable state changes.
10. Complete or supersede open todos, then complete the inbox message with a concise result.
11. Repeat `tmux-team inbox next` until no pending work remains.

Only `inbox next` is the role's drain check. Do not declare an inbox clear from
a concrete-state list. For read-only supervision, `inbox list --state pending`
matches `status pending=N` and includes queued, notified, retrying, and expired
claimed work.

Submit control corrections using the ordinary `send` command with current permissions. If it returns a message ID and a socket error, the inbox entry is durable. Trace that ID and let the team delivery watchdog retry its wake. Asking for elevated socket access before enqueue can leave the entire correction waiting on a prompt.

Before asking the operator, check the assignment and referenced decisions. Relay an existing answer with its reference when it covers the same action and scope. Otherwise name the missing authority or information and its owner in `milestone add --team --kind blocker --summary "…"`. For final handoff use `--team --kind completion`. Check the printed dispatcher receipt. Keep the gated obligation open for the owner's answer. If delivery is unbound or uncertain, involve tt-control and inspect `operator show`.

After dispatching delegated work, end the current turn and rely on the configured
wake transport. Do not shell-poll `inbox next`, sleep in a polling loop, or keep a
turn busy while waiting. Polling can claim a completion before its queued wake is
delivered, causing a redundant empty turn and delaying exact sleep.

## Memory, Todos, And Milestones

Scratchpad memory is mandatory durable role state. Keep the newest and most important state near the top. Use it for long-term goals, role boundaries, current task, blockers, running jobs, stable inputs, owned artifacts, and next action.

Append memory only when the update is likely to matter after context reset, sleep/resume, or operator handoff. As a rule of thumb, append for active-task, blocker, boundary, long-running-job, or final-result changes; do not append routine startup, no-pending, "still waiting", command transcripts, temporary search output, or full report bodies.

Use todos only for the active inbox message:

```bash
tmux-team todo add --message <message-id> "Run focused regression"
tmux-team todo done <todo-id>
tmux-team todo supersede <todo-id> "Run broader verification instead"
tmux-team todo recover
```

`tmux-team inbox complete` refuses open todos unless `--allow-open-todos` is explicit. Supersede obsolete todos instead of marking undone work as done.

Milestones are the broad operator timeline. The operator/control plane and orchestrator record them by default; other roles report evidence through inbox completion. Record team start, task routing, accepted evidence, blockers found/resolved, tests passing, stable commit approval, sleep/resume, and role resize.

```bash
tmux-team milestone add --kind result --summary "Targeted tests passed after implementer fix" --subject-role implementer --tag test
tmux-team milestone add --kind routing --summary "Team started" --team
```

## Messaging And Supervision

In a hierarchy-enabled team, send new work to your manager, direct reports, or configured peers. Return delegated results with `--reply-to-sender`. When an inbox task names a reviewer, use `review submit <task-id> --candidate <full-sha-or-digest>` after claiming it. The reviewer checks the criterion and uses `review decide` with the same candidate, evidence, and an `accept` or `changes` verdict. Complete the original task after acceptance. The operator can inspect the history with `review show`.

After a disconnected completion, retry with the same result and reply options. For a native role-to-role handoff, the control plane delivers the wake independently of watchdog supervision. Keep the message ID. On a delivery or missed-pickup notice, trace that assignment, then retry, reassign or escalate according to its current state. The sender owns that decision.

If the result has already arrived or another owner has accepted the handoff, verify the evidence message and complete the delivery notice with `inbox complete NOTICE --resolved-by EVIDENCE_MESSAGE --summary "Verified result or handoff"`. The original trace records the disposition, and the periodic watchdog stops duplicating that pickup alert.

Complete delegated work with `tmux-team inbox complete ... --reply-to-sender` so the sender receives a normal durable completion notice. Do not also send the same result as a new task; send another message only when it represents genuinely separate follow-up work. Do not use completion replies for pure bookkeeping that would create reply loops.

If a delegated result affects the team goal, stable commit, blocker state, external run state, or operator-visible outcome, relay it to the orchestrator. Follow configured reporting lines or complete the issuer's active task with `--reply-to-sender`.

Use one stable `--correlation-key` per logical work thread across retries, follow-ups, and verification. Check `status --verbose` or `inbox list --verbose` before sending duplicate-looking work.

Use `tmux-team broadcast` for the same checkpoint or instruction to multiple roles. It creates one durable message per recipient. Use either `--only` or `--exclude`, not both.

Use `tmux-team pane capture <role> --lines N --offset N` to inspect live pane output when memory and messages are insufficient. Pane capture is observation only; it is not proof of delivery, acknowledgement, or completion.

Use `tmux-team watchdog` for report-only durable-state checks. Use delivery-enabled `watchdog run --once` or `watchdog start` when findings should create durable inbox pressure and wake a role. Runners are visible panes in `tt-watchdogs`, not role agents; change them with `watchdog update/pause/resume/stop`.

Before parking with a promised follow-up, look up the owner's obligations. Record the next update or pause with a review time, then close the obligation with evidence. After fan-out, the orchestrator owns any remaining integration checkpoint. Bootstrap supplies one team-wide delivery runner unless the operator opts out with `--no-watchdog`. During a supervision review, check its scope, delivery method and last tick. Trace missed replies by their existing message IDs. Send a correction through the orchestrator to the affected owners, then verify the receipts and record the outcome in a milestone.

For a background job, verify that exit will start the next authorized step or return the failing step to its owner. Record the owner and a fallback checkpoint. If exit notification is unavailable, keep an owner watching through exit.

Put the promised time in the obligation with `--next-update-in`. The delivery watchdog checks it between full scans and wakes the owner. On receipt, record the result, the next checkpoint, or a dated pause. An unchanged deadline escalates after one runner interval.

Carry parent message IDs with `send --related-to` and `obligation start --task MESSAGE --next-update-in DURATION`. Keep an investigator on safe next steps during a hold. The accountable supervisor records a genuine external dependency with `supervision wait` and closes the outcome with evidence. Use result milestones for intermediate work. Private improvement drafts are advisory and require the operator's signed decision on the exact revision.

Reference the supervised assignment in a decision or blocker milestone. Return the operator's answer with the supplied command. Finish the linked assignments, obligations and required reviews before closing the outcome, then use the closed root ID as the final completion milestone's reference.

Use `tmux-team sleep` to snapshot bindings, watchdogs, and launch settings. Use `tmux-team resume` to verify and
restore saved sessions before reactivating roles. Codex restores the saved thread's permissions.

Bootstrap and resume open the dashboard beside control and enable truecolor for new team panes. Use `--no-dashboard` or `--no-truecolor` when the operator requests it. Check Model, Effort, and Fast in the role table for the last reported runtime settings.

## Safety Rules

- Keep agents in visible tmux panes.
- Keep `tt-control`, runtime infrastructure, and role panes isolated by purpose.
- Codex queues normal wakes and starts or steers a turn for urgent wakes. ACP wakes target the saved session through its control socket.
- Never use `tmux send-keys` as the production wake path.
- Keep task bodies in the inbox, not wake prompts or scratchpads.
- Preserve user takeover: role panes and infrastructure panes stay inspectable.
- If bootstrap partially fails, report the failed command and current tmux session name.
