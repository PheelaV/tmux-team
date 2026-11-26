# Deliver handoffs to the local Codex conversation

On one machine the native dispatcher already queues team decisions in the conversation that launched the team. An existing team can use `operator bind-dispatcher "$CODEX_THREAD_ID"` from the intended conversation. [Local dispatcher binding](cli-reference.md#dispatcher-handoffs)

For different machines, the following setup keeps Codex on the launcher machine. The team serves one private Unix socket. The launcher connects through Dumbpipe and queues each decision in the bound local Codex thread. The key pairs one team with one launcher state directory. Use a fresh key and directory per team.

### Team host

Create a private directory and key. Provision a copy of the key on the launcher through your existing secure file-transfer mechanism, keeping the file owner-only.

```bash
mkdir -m 700 .team-relay
tmux-team relay keygen .team-relay/pair.key
```

For a new team include `--relay-key-file .team-relay/pair.key` in its bootstrap command. This captures handoffs even before the launcher connects. Start the following two long-running commands in separate processes, using the team's config and the same working directory.

```bash
tmux-team --config .tmux-team/team.toml --actor operator operator serve-relay \
  --key-file .team-relay/pair.key --socket .team-relay/team.sock

dumbpipe listen-unix --socket-path .team-relay/team.sock
```

`serve-relay` can bind an existing unbound team. To move an already-bound team's future handoffs to this pair, explicitly add `--replace-dispatcher`. Pending notices on the former route are superseded. Review earlier milestones separately. Save the Dumbpipe ticket for the launcher. For unattended tunnel restarts, provision a persistent Dumbpipe identity using its `IROH_SECRET` setting.

### Launcher host

Start a loopback forwarding port with the ticket. Use a free port of your choice.

```bash
dumbpipe connect-tcp --addr 127.0.0.1:7419 "$TEAM_TICKET"
```

Start the listener **from the local Codex thread that should receive the decisions**, or pass that thread's UUID with `--thread`. Keep it running in the background. This example captures the thread and account before detaching. Choose a private state directory in a workspace where your launcher can persist replies.

```bash
mkdir -m 700 .launcher-relay
nohup tmux-team relay listen --thread "$CODEX_THREAD_ID" \
  --state "$PWD/.launcher-relay" --key-file /path/to/pair.key --port 7419 \
  >.launcher-relay/listener.log 2>&1 </dev/null &
```

On the same host, you can exercise the paired path without Dumbpipe by replacing `--port 7419` with `--socket /path/to/team.sock`. The listener pins the native thread and endpoint on first use. A later start from an ordinary shell can reuse that binding. Use `--endpoint` on first bind for a custom local Codex app-server.

### Answer and verify

The local agent surfaces a blocker or decision. After you answer, it uses the command embedded in that handoff. The stable notice ID links the answer to the original decision.

```bash
tmux-team relay answer --state .launcher-relay "$NOTICE_ID" --body "Use the staging candidate."
tmux-team relay status --state .launcher-relay
```

The listener keeps the answer locally across disconnects. The team persists one orchestrator inbox item and its wake request together with the reply receipt. Replay of the same answer returns the same message ID. A conflicting answer is rejected. On the team, `operator show` distinguishes waiting for transport (`relay_pending`), saved on the launcher (`relay_received`) and queued in Codex (`queued`). On the launcher, `relay status` shows the team message ID after the return trip. A native queue receipt confirms delivery to Codex. An operator answer is a separate event.

When running unattended, supervise the team endpoint, launcher listener and both Dumbpipe processes using the hosts' existing service managers. Restart them with the same pairing key, launcher state and transport identity. The bridge also supports `relay listen --once` to perform a single sync for diagnostics.
