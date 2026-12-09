# Supervise delegated outcomes

A worker can pause an action immediately. The accountable supervisor owns the outcome until another role accepts a next action, an external dependency explains the wait, or the supervisor closes the outcome with evidence. The watchdog uses structured task state. The supervisor decides which actions are safe and useful.

Teams start in observation mode. Inspect `tmux-team supervision list`, the dashboard and `tmux-team watchdog`. For a disposable pilot, set the following options in the existing team table and start the team-wide delivery runner on the updated installation. A long-running runner reads its configuration at startup.

```toml
[team]
supervision = "active"
improvement_reviews = true
review_sampling = false
```

`observe` records episodes and local reviews. `active` also delivers owner requests, overdue escalations and proposal digests. `off` disables the new automation. Set `improvement_reviews = false` to suspend the reviewer separately. The original inbox, watchdog lifecycle and dispatcher remain available. Existing runtimes can adopt a particular open task with `supervision enroll MESSAGE` and an existing obligation with `supervision link MESSAGE OBLIGATION`. Historical prose stays outside automatic linkage.

## Continue, wait or close

Before parking on a running process, the owner verifies what will happen on exit. Success starts the next approved step. Failure returns the failing step and its evidence to the owner. Record the owner and fallback checkpoint in the existing obligation. If the job has no exit notification, have an owner monitor it through exit.

Before raising an operator decision, check the assignment and the decisions it references. If an approval covers the same identity, action and resources, cite it and proceed. A previous successful run alone establishes no authority. If a decision is still needed, say what additional permission or information is missing and who can supply it.

Use the supervised assignment ID in a blocker or decision milestone's `--ref`. Once its launcher receipt is queued, `operator show` and the dashboard show that an answer is outstanding. In active mode, one reminder goes to the same launcher after one watchdog interval. Use the supplied reply command to keep the answer on the original outcome. An answer ends the reminder. The supervisor still owns the next action.

Before closing an outcome, complete its linked inbox assignments, settle its obligations and obtain any required candidate acceptance. Root completion can close the outcome automatically when the accountable owner finishes last. Record child evidence as a `result`. For the final team completion milestone, pass the closed root ID in `--ref`.

New operator tasks and assignments down the reporting line acquire a supervised task ID. Delegation from a single claimed or acknowledged supervised assignment inherits its root. Use the explicit parent ID when working on several outcomes. A worker records its own acceptance of a checkpointed action.

```bash
tmux-team send --to worker --related-to "$PARENT" --summary "Check the release path" --body "Return the verification receipt."
tmux-team --actor worker obligation start --task "$ASSIGNMENT" --summary "Check an existing release path" --next-update-in 10m
```

Once a role records obligations for the task, its active, accepted, future-dated actions provide coverage. For short work, an acknowledged inbox assignment supplies a one-hour checkpoint. Pausing or finishing the last action creates a durable unattended episode in the same transaction. An inbox acknowledgement of the watchdog alert records receipt. To settle the episode, accept a next action, document an external wait, or close the outcome.

```bash
tmux-team --actor orchestrator supervision wait "$PARENT" --dependency "Await external verification" \
  --party "service owner" --follow-up orchestrator --reference "$REQUEST" --review-at "$REVIEW_TIME_UTC"
tmux-team --actor orchestrator supervision resume "$PARENT" --evidence "Service owner returned the receipt"
tmux-team --actor orchestrator supervision close "$PARENT" --evidence "Verification accepted in the linked review"
```

Record an intermediate result with milestone kind `result`. Use team `completion` for a finished outcome. Link milestones with `--ref MESSAGE` so retrospective checks can distinguish child results. For a confirmed missed operational cutoff, record the deadline, observed time and evidence with `supervision cutoff MESSAGE --deadline TIME --observed-at TIME --evidence RECEIPT`. This declaration records an incident. External cleanup belongs to the authorized resource owner.

The active team runner consumes outstanding episodes between full checks. It sends one request to the accountable role per episode. The owner gets one supervision interval from the first recorded wake receipt, or from the attempted handoff when the runtime is unreachable. Overdue episodes move up the reporting line to the bound launcher. Scope-filtered checks and bare watchdog reports are observational for this feature. The operator can pause the team-wide runner for intentional downtime.

## Private improvement proposals

The owner can register a resource deadline in advance with `supervision deadline MESSAGE --reference REF --deadline TIME`. When the worker obtains the release evidence, it records `supervision receipt MESSAGE --reference REF --observed-at TIME --evidence RECEIPT`. The service compares the timestamps and opens a review on a late outcome. A missing receipt alone supplies insufficient evidence to declare a miss.

A confirmed cutoff or an escalated unattended episode starts an incident review. A weekly scan groups repeated pauses or premature completions across at least three distinct tasks. Optional sampling selects one apparently healthy completed outcome per week using a persisted seed. The reviewer runs locally alongside the team-wide delivery runner. It uses deterministic candidate rules, synthetic replay fixtures and bounded evidence references. Its model-call cost is zero.

```bash
tmux-team improvement cases
tmux-team improvement list
tmux-team improvement show "$DIGEST"
tmux-team improvement metrics
```

The review directory under the private runtime is owner-only. Raw conversation transcripts are unnecessary. A candidate records the change, triggering evidence IDs, eligible cohort, code-base fingerprint, replay results, limitations, prior art and rollback. Counterexamples include another investigator continuing and an external wait with an owner. Repeated evidence joins the same pattern. Use `improvement revise PATTERN --instruction TEXT --condition FIELD ...` to stage a new revision after inspecting the current candidate. The supervisor's live work continues independently of the review.

### Operator decision

For signed decisions, the host administrator provisions `/etc/tmux-team/improvement-allowed-signers` with an OpenSSH allowed-signers entry such as `operator ssh-ed25519 PUBLIC_KEY`. The file and its containing directories must be root-owned and protected from group and public writes. Detection, proposal generation and inspection work before a signer is provisioned. Keep the private key outside team access. A separate operator machine can sign the statement. The runtime retains the exact signature and statement for independent verification during integration.

```bash
tmux-team improvement statement "$DIGEST" approve > decision.json
ssh-keygen -Y sign -f "$OPERATOR_KEY" -n tmux-team-improvement decision.json
tmux-team improvement decide "$DIGEST" approve --signature decision.json.sig
```

Inspect the candidate and statement before signing. Use a fresh statement and signature for each decision. Signatures bind the runtime, digest and decision. Approval requires the current base and passing replay outcomes. An edited candidate requires its own approval. Rejection retains the evidence. An approved artifact goes through ordinary maintainer integration. Use the signed `applied` and `reverted` decisions to record rollout history. Replay scores measure synthetic behavior. Use observed unattended minutes, escalations and task counts to assess an actual pilot.

## Credits

- Nous Research and Hermes Agent contributors inspired periodic background curation, staged skill edits and retaining baseline and candidate artifacts. [Hermes Curator](https://hermes-agent.nousresearch.com/docs/user-guide/features/curator) · [Hermes skill system](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills) · [Self-Evolution implementation](https://github.com/NousResearch/hermes-agent-self-evolution/blob/0a929e3aa20e15cf04dc7c28492a7d41a5139125/evolution/skills/evolve_skill.py)
- John Lunney and Sue Lueder's Google SRE chapter describes defining incident-review triggers in advance. [Postmortem Culture](https://sre.google/sre-book/postmortem-culture/)
- Lakshya A. Agrawal and coauthors describe using execution traces to propose and test revisions. Yanhong Li, Chenghao Yang and Allyson Ettinger report mixed results from reflection without external feedback. These informed the requirement to evaluate each proposed rule on independent examples. [GEPA](https://arxiv.org/abs/2507.19457) · [When Hindsight is Not 20/20](https://aclanthology.org/2024.findings-naacl.237/)
