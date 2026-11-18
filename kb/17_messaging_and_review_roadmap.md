# Reliable messaging and reviewed tasks

Both milestones are implemented on the local development branch targeting 0.6.0. The second milestone adds optional reporting lines and per-task acceptance. The common starting point incorporates the plugin and one-based tmux fixes, Codex and ACP runtime updates, and contributor tasks implemented with just. [PR 30](https://github.com/PheelaV/tmux-team/pull/30) · [PR 33](https://github.com/PheelaV/tmux-team/pull/33) · [PR 34](https://github.com/PheelaV/tmux-team/pull/34)

## 0.6.0 · Messaging and recovery

- [x] **1. Reconstruct the message history from a database backup.** Keep every envelope, and store identical letters once.
  - Store immutable body bytes by content hash in SQLite. Each recipient keeps an independent message ID, state, sender, priority, timestamps, reply links, and completion record. Replies carry their own text. Compress a body when the saving warrants it.
  - Backfill file-backed messages incrementally and make interruption and rerun safe. Report missing originals by message ID. Use one body reader for the CLI, MCP, and reply detection. Maintain readable file paths for existing callers.
  - Restore an online backup in a different directory without the original Markdown files. Check exact bytes for empty bodies, Unicode, line endings, repeated broadcasts and completion replies. Verify links, state, and distinct deliveries. Exercise concurrent senders and an interrupted import.
  - Measure storage and read time on broadcasts, ordinary threads, and near-identical revisions. Consider Git-style packing only if measurements justify the maintenance cost. A pack would store a full base and bounded deltas. Repacking must verify all historical hashes before atomically replacing a representation. Check reconstruction after interruption. Provider transcripts, worktrees, and scratchpads have their own recovery contracts.
- [x] **2. Commit completion and the promised reply together.** Checking off the job also puts its answer in the sender's mailbox.
  - A local fault-injection probe found a committed completion without its requested reply. Retrying the same command then failed because the task was already complete.
  - Commit the result, unique linked reply, and pending wake in a single SQLite transaction. Submit the wake after commit. Make matching retries return the same result and reject conflicting retries. Preserve hooks, quiet sends, blocked recipients, and the existing rules for operator-originated work and reply loops.
  - Inject failures before commit, after commit, and before wake. Retry from two connections. Expect exactly one completion and one promised reply. The reply must be readable while the receiver is offline.
- [x] **3. Retry the doorbell without duplicating the parcel.** A sleeping recipient gets another ring, and the operator can see what is waiting.
  - A normal queued task with a failed wake produced zero watchdog findings. The existing watchdog duplicate-suppression test also skips a second delivery after an alert's own wake failed.
  - Record pending attempts and next retry time durably. Use an existing visible runner for bounded backoff. Respect explicit quiet sends and paused roles. Report aged eligible work, including normal priority. Show last wake attempt, last runtime activity where available, and last recorded task progress as distinct observations.
  - Drop delivery, tick twice, restart, restore the binding, and claim one task. Repeat for the watchdog's own alert, a timeout after successful external submission, and a quiet send. Allow repeated wake notifications while preserving one inbox item.

## Second milestone · Reporting lines and acceptance

- [x] **4. Bound who can contact whom.** A worker can answer the person who assigned a job. Other conversations follow the team's reporting lines.
  - Build an opt-in hierarchy on the existing role policy and recipient lists. Preserve current team configuration on upgrade. Allow the lead to delegate, workers to report back, and explicit peer routes. A linked completion may return once to the original sender.
  - Check the effective actor and final destination through CLI, MCP, notices, broadcasts, and hook-modified sends. Preflight every broadcast recipient before delivery. Route watchdog escalations to the configured responsible role. These rules govern cooperation inside a trusted local team.
  - Test permitted and denied routes, ambiguous role identity, a permitted reply to a delegation, and a mixed-recipient broadcast with zero partial deliveries.
- [x] **5. Give a reviewed task an accountable acceptor.** The worker hands in a revision. The named reviewer signs off on that exact version.
  - The issuer names one eligible reviewer and states an acceptance criterion. A submission queues the review once, providing the first concrete task dependency. Record the candidate SHA or artifact digest, reviewer, evidence, and verdict. A reviewer can request changes. Record the operator and reason on an override.
  - Use tests or CI for executable criteria, and a named reviewer with a rubric for subjective goals. The watchdog checks for missing or overdue review. The result is a separate decision from promoting a stable Git revision.
  - Test an ordinary one-step assignment, independently reviewed work, rejection and resubmission, stale evidence, and an operator override. Acceptance of revision A must never imply acceptance of B. Verify the documented rules from both CLI and MCP.

## Integration and release checks

Run focused regression tests during implementation, then `just lint`, `just test`, and `just integration-test`. Preserve both default and one-based tmux coverage. Run the shared delivery scenario against Codex and ACP fixtures. Update the changelog and operator docs as features land. For workflow changes, update the startup skill and its reference invariants together.

The end-to-end scenario delegates a fix, loses and retries a wake, submits a candidate, verifies it in the collector's worktree, sleeps and resumes the team, then restores the conversation from a database backup.

The first follow-up is a small CI adapter once a team uses reviewed tasks. Route a failed check to the owner of the exact SHA. Delivering the same CI event twice should create one actionable item. Revisit general task dependencies when a second recurring workflow requires someone to release work manually after its prerequisites finish. [Upgrade proposal #35](https://github.com/PheelaV/tmux-team/issues/35)

## Archive implementation checkpoint

Schema 10 stores immutable message bodies by SHA-256. Payloads of at least 1 KiB use zlib when smaller. The CLI and MCP read archived bodies through the same store. Operators can backfill older messages and verify every digest. Regression tests cover a live database backup restored to a new directory, concurrent senders, reply linkage, corruption, missing originals, and interruption during import. [Archive tests](../tests/test_message_archive.py) · [Operator instructions](../docs/receiving-and-hooks.md#backing-up-message-history)

A local synthetic measurement used 200 deliveries per fresh database and one warm read of every message, with compatibility files present. Database size includes envelope metadata and SQLite pages after a WAL checkpoint. Payload bytes count only the archived body data. Markdown compatibility files and JSONL exports consume additional disk space.

| Workload | Distinct bodies | Payload bytes | Database bytes | Read 200 messages |
| --- | ---: | ---: | ---: | ---: |
| Same 4 KiB body sent 200 times | 1 | 2,406 | 249,856 | 4.3 ms |
| Short distinct verification messages | 200 | 20,490 | 307,200 | 2.7 ms |
| Same 4 KiB base with a different revision suffix | 200 | 485,293 | 1,085,440 | 4.7 ms |

The base body comprised 64 newline-separated hexadecimal hashes. The revision workload shows the upper pressure from repeated near-copies. Measure how often real teams send those before implementing delta packing.

## Delivery and review verification

Schema 11 records the completion receipt, linked reply, and wake request in one transaction. Regression tests interrupt both sides of the commit, race two clients, and lose an acknowledgement after the provider accepts a wake. Two wake attempts still lead to one claim. The same retry and claim scenario passes against Codex app-server and ACP control-socket fixtures. [Workflow tests](../tests/test_reliable_workflow.py) · [Recovery instructions](../docs/receiving-and-hooks.md#wake-up)

CLI and MCP checks cover actor identity, reporting lines, a linked return, a denied mixed-recipient broadcast, and a hook changing a destination. Review checks cover a missing assignment, an overdue verdict, changes requested, a superseded candidate, and an operator override. The original verdict and its evidence remain visible after the override. [Routing and review instructions](../docs/cli-reference.md#reporting-lines)

`just integration-test` passed Ruff, 245 unit tests, and the tmux smoke scenarios on default and one-based indexes. The reviewed scenario reproduced a failing check, recovered the wake, verified the submitted commit in a collector worktree, slept and resumed the team, and read the acceptance and reply from a restored SQLite backup. It uses real Git and tmux with a simulated provider. [Reviewed delivery scenario](../scripts/reviewed_delivery_smoke.py) · [Test commands](../docs/testing.md)

## Design references

- SQLite already supplies short transactions, concurrent reads, and consistent live backups on a single host. Measure writer contention before changing databases. Git packfiles illustrate how storage can be reorganized while preserving object identity. [SQLite WAL](https://sqlite.org/wal.html) · [SQLite backup](https://sqlite.org/backup.html) · [Git packfiles](https://git-scm.com/book/en/v2/Git-Internals-Packfiles)
- A transactional outbox keeps state changes and the intent to send a notification atomic. Symphony reconciles worker activity with tracked work. [Transactional outbox](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html) · [Symphony specification](https://github.com/openai/symphony/blob/main/SPEC.md)
- Claude Code teams model dependencies and completion gates. Agent Orchestrator routes CI and review feedback to branch owners. The existing local demo already verifies the collector's actual checkout against the implementer's revision. [Claude Code teams](https://code.claude.com/docs/en/agent-teams) · [Agent Orchestrator](https://github.com/OrchestratorInc/agent-orchestrator) · [Evaluating agent outcomes](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) · [Local demo verifier](../scripts/live_demo_scenario.py)
