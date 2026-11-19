"""Observe native Codex permission events on managed role threads."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path

from .app_server import AppServerClient, AppServerError
from .config import load_config
from .policy import supervisor
from .service import TeamService
from .store import Store, message_transaction

LOG = logging.getLogger(__name__)
DECLINES = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
}
INPUT_REQUESTS = {"item/tool/requestUserInput", "mcpServer/elicitation/request"}
REVIEW_EVENTS = {"item/autoApprovalReview/started", "item/autoApprovalReview/completed"}
WAIT_FLAGS = {"waitingOnApproval", "waitingOnUserInput"}
WAIT_GRACE_SECONDS = 120


class PermissionMonitor:
    def __init__(self, store, conn, threads, observe_only=()):
        self.store = store
        self.conn = conn
        self.threads = threads
        self.observe_only = frozenset(observe_only)
        self.requests = {}
        self.waiting = {}
        self.recoveries = {}
        for event, raw in conn.execute(
            "SELECT type,payload_json FROM events WHERE type IN "
            "('codex.recovery_queued','codex.recovery_started','codex.recovery_dequeued') ORDER BY id"
        ):
            data = json.loads(raw)
            key = data["thread_id"], data["turn_id"]
            if key[0] in threads and event == "codex.recovery_queued":
                self.recoveries[key] = data["submission_id"]
            else:
                self.recoveries.pop(key, None)

    def can_unblock(self, thread):
        if thread in self.observe_only:
            return False
        role = self.threads[thread]
        row = self.store.get_role(self.conn, role)
        if row is None or row["state"] != "active" or row["mode"] == "acp_tui":
            return False
        binding = self.store.resolve_role_app_server(self.conn, role, row)
        return binding is not None and binding[1] == thread

    def record(self, role, event, payload, *, escalate=False):
        """Commit the receipt and its supervisor handoff together, including on replay."""
        turn = payload.get("turn_id")
        thread = payload["thread_id"]
        identity = (
            payload.get("review_id") or payload.get("hook_id") or payload.get("approval_id") or payload.get("item_id")
        )
        # RPC ids are connection/server scoped. Include native item or review
        # identity whenever available to keep reconnects idempotent.
        key = f"{thread}/{turn}/{identity or payload.get('request_id')}/{event}"
        message = None
        with message_transaction(self.conn) as exports:
            seen = (
                identity
                and self.conn.execute(
                    "SELECT 1 FROM events WHERE type=? AND ref_id=? AND json_extract(payload_json,'$.key')=? LIMIT 1",
                    (f"codex.{event}", role, key),
                ).fetchone()
            )
            if not seen:
                self.store.record_event(
                    self.conn, f"codex.{event}", "codex", role, {**payload, "key": key}, after_commit=exports
                )
            recipient = supervisor(self.store.config, role) or role
            if recipient not in self.store.config.roles:
                recipient = role
            correlation = f"codex-blocker/{thread}/{turn or identity or payload.get('request_id')}"
            if (
                escalate
                and self.can_unblock(thread)
                and not self.conn.execute(
                    "SELECT 1 FROM messages WHERE correlation_key=? AND recipient=? LIMIT 1", (correlation, recipient)
                ).fetchone()
            ):
                message = self.store.create_message(
                    self.conn,
                    sender="permission-monitor",
                    recipient=recipient,
                    priority="high",
                    summary=f"Permission blocker for {role}",
                    body=f"Codex reported {event} for {role} on thread {thread}, turn {turn or 'unknown'}. "
                    "Inspect the role's task and native review. Give the worker an in-scope alternative or handle "
                    "a bounded, independently authorized step. Verify resource ownership and budget before "
                    "changing shared infrastructure. A denial does not authorize privileged replay.",
                    correlation_key=correlation,
                    wake_method="auto",
                    after_commit=exports,
                )
        if not seen:
            LOG.info("%s %s (turn %s)", role, event, turn)
        if message:
            TeamService(self.store).deliver_wake(self.conn, message.id, actor="permission-monitor")

    @staticmethod
    def active_turn(client, thread):
        turns = client.request("thread/turns/list", {"threadId": thread, "limit": 1})["data"]
        return next((t["id"] for t in turns if t.get("status") == "inProgress"), None)

    def status(self, thread, status, client):
        role = self.threads[thread]
        flags = sorted(WAIT_FLAGS.intersection(status.get("activeFlags") or []))
        if flags and thread not in self.waiting:
            turn = self.active_turn(client, thread)
            self.waiting[thread] = (time.monotonic(), turn)
            self.record(role, "waiting", {"thread_id": thread, "flags": flags, "turn_id": turn})
        elif not flags and self.waiting.pop(thread, None):
            self.record(role, "wait_ended", {"thread_id": thread})

    def check_waits(self, client):
        # A managed checkpoint can hide the request itself from automation.
        # Withdraw only the still-pending turn and keep its assignment durable.
        for thread, (since, original_turn) in list(self.waiting.items()):
            if time.monotonic() - since < WAIT_GRACE_SECONDS or not self.can_unblock(thread):
                continue
            # Read only the latest turn summary. An established thread can have
            # a large transcript containing private tool inputs.
            turn = self.active_turn(client, thread)
            self.status(thread, client.read_thread(thread).get("status", {}), client)
            if thread not in self.waiting:
                continue
            if not turn or turn != original_turn:
                self.waiting[thread] = (time.monotonic(), turn)
                continue
            data = {"thread_id": thread, "turn_id": turn, "item_id": turn}
            self.record(self.threads[thread], "waiting_for_operator", data, escalate=True)
            if (thread, turn) not in self.recoveries:
                client_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tmux-team/replan/{thread}/{turn}"))
                # Reconcile a lost enqueue response before submitting another copy.
                queued = self.queued_recovery(client, thread, client_id)
                if queued is None:
                    queued = client.queue_message(
                        thread,
                        "Your previous turn was waiting on permission or human input. "
                        "Park that step, preserve any claimed assignment, and continue independently "
                        "authorized work. Your supervisor has a blocker report. If nothing else can "
                        "proceed, wait for their reply. Do not replay the blocked action.",
                        client_id,
                    ).submission_id
                self.record(self.threads[thread], "recovery_queued", {**data, "submission_id": queued})
                self.recoveries[thread, turn] = queued
            client.request("turn/interrupt", {"threadId": thread, "turnId": turn})
            self.record(self.threads[thread], "replan_requested", data)
            self.waiting.pop(thread, None)

    @staticmethod
    def queued_recovery(client, thread, client_id):
        cursor = None
        while True:
            page = client.request("thread/queue/list", {"threadId": thread, "cursor": cursor, "limit": 100})
            for item in page["data"]:
                if item.get("clientUserMessageId") == client_id:
                    return item["id"]
            cursor = page.get("nextCursor")
            if not cursor:
                return None

    def dispatch_recoveries(self, client, attached):
        # Codex deliberately skips queue dispatch after an interrupted turn.
        # Start just our saved submission. The server checks idleness atomically.
        for (thread, turn), submission in list(self.recoveries.items()):
            if (
                thread not in attached
                or not self.can_unblock(thread)
                or client.read_thread(thread)["status"]["type"] != "idle"
            ):
                continue
            data = {"thread_id": thread, "turn_id": turn, "item_id": turn, "submission_id": submission}
            try:
                result = client.request("thread/queue/start", {"threadId": thread, "queuedSubmissionId": submission})
            except AppServerError as exc:
                if "already has an active or pending turn" in str(exc):
                    continue
                if "queued submission not found" not in str(exc):
                    raise
                self.record(self.threads[thread], "recovery_dequeued", data)
            else:
                self.record(self.threads[thread], "recovery_started", {**data, "new_turn_id": result["turn"]["id"]})
            del self.recoveries[thread, turn]

    def observe_settings(self, thread, settings):
        observed = {key: settings[key] for key in ("model", "reasoningEffort", "serviceTier") if key in settings}
        if "effort" in settings:
            observed["reasoningEffort"] = settings["effort"]
        if observed:
            with message_transaction(self.conn) as exports:
                previous = self.store.codex_thread_settings(self.conn, thread)
                current = previous | observed
                if current != previous:
                    self.store.record_event(
                        self.conn, "codex.settings_observed", "codex", thread, current, after_commit=exports
                    )

    def handle(self, client, message):
        params = message.get("params") or {}
        thread = params.get("threadId")
        if thread not in self.threads:
            return
        role = self.threads[thread]
        method = message.get("method")
        if method == "thread/settings/updated":
            self.observe_settings(thread, params.get("threadSettings") or {})
            return
        if thread in self.observe_only:
            return
        data = {"thread_id": thread, "turn_id": params.get("turnId")}
        if method == "thread/status/changed":
            self.status(thread, params["status"], client)
        elif method in {"hook/started", "hook/completed"}:
            hook = params.get("run") or {}
            if hook.get("eventName") == "permissionRequest" or hook.get("status") == "blocked":
                data.update(hook_id=hook["id"], hook=hook.get("eventName"), status=hook.get("status"))
                self.record(role, "hook_" + method.rsplit("/", 1)[1], data, escalate=hook.get("status") == "blocked")
        elif method in REVIEW_EVENTS:
            review = params.get("review") or {}
            data.update(
                review_id=params["reviewId"],
                item_id=params.get("targetItemId"),
                status=review.get("status"),
                risk=review.get("riskLevel"),
                authorization=review.get("userAuthorization"),
                decision_source=params.get("decisionSource"),
                started_at_ms=params.get("startedAtMs"),
                completed_at_ms=params.get("completedAtMs"),
                action=(params.get("action") or {}).get("type"),
            )
            denied = data["status"] in {"denied", "timedOut", "aborted"}
            self.record(role, "review_" + method.rsplit("/", 1)[1], data, escalate=denied)
        elif (method in DECLINES or method in INPUT_REQUESTS) and "id" in message:
            request_id = message["id"]
            data.update(
                request_id=request_id, item_id=params.get("itemId"), approval_id=params.get("approvalId"), method=method
            )
            self.requests[thread, request_id] = data
            self.record(role, "approval_requested" if method in DECLINES else "input_requested", data, escalate=True)
            if method in DECLINES and params.get("kind") != "humanCommand" and self.can_unblock(thread):
                client.reply(request_id, DECLINES[method])
                self.record(role, "decline_sent", data)
        elif method == "serverRequest/resolved":
            request = self.requests.pop((thread, params.get("requestId")), None)
            if request:
                self.record(role, "request_resolved", request)

    def listen(self, endpoint):
        backoff = 1
        while True:
            attached = set()
            try:
                with AppServerClient(endpoint, listen=True) as client:
                    client.initialize()
                    self.requests.clear()
                    refresh = 0.0
                    while True:
                        if time.monotonic() >= refresh:
                            loaded = set(client.list_loaded_threads()) & self.threads.keys()
                            for thread in self.waiting.keys() - loaded:
                                self.status(thread, {}, client)
                            attached.intersection_update(loaded)
                            for thread in loaded - attached:
                                result = client.request("thread/resume", {"threadId": thread, "excludeTurns": True})
                                if result["thread"].get("id") != thread:
                                    raise AppServerError("unexpected Codex subscription binding")
                                self.observe_settings(thread, result)
                                if thread not in self.observe_only:
                                    self.record(self.threads[thread], "listener_attached", {"thread_id": thread})
                                    self.status(thread, result["thread"]["status"], client)
                                attached.add(thread)
                            self.check_waits(client)
                            self.dispatch_recoveries(client, attached)
                            if self.threads.keys() - self.observe_only:
                                TeamService(self.store).retry_wakes(self.conn, None, sender="permission-monitor")
                            refresh = time.monotonic() + 10
                            backoff = 1
                        message = client.next_event(max(0, refresh - time.monotonic()))
                        if message:
                            self.handle(client, message)
            except (OSError, AppServerError, sqlite3.OperationalError) as exc:
                self.conn.rollback()
                with suppress(sqlite3.OperationalError, OSError):
                    for thread in attached - self.observe_only:
                        self.record(self.threads[thread], "listener_disconnected", {"thread_id": thread})
                LOG.warning("Permission listener reconnecting (%s)", type(exc).__name__)
                time.sleep(backoff)
                backoff = min(30, 2 * backoff)


def listen(config_path: Path, endpoint: str, threads: dict[str, str], observe_only=()) -> None:
    store = Store(load_config(config_path))
    with closing(store.connect()) as conn:
        conn.commit()
        PermissionMonitor(store, conn, threads, observe_only).listen(endpoint)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    # The launcher supplies its discovered bindings. Never subscribe to every
    # thread on a shared app-server, even if other threads use the same cwd.
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("endpoint")
    parser.add_argument("bindings", nargs="*")
    parser.add_argument("--observe-only", action="append", default=[], metavar="THREAD=ROLE")
    args = parser.parse_args()
    observers = dict(value.split("=", 1) for value in args.observe_only)
    managed = dict(value.split("=", 1) for value in args.bindings)
    listen(args.config, args.endpoint, managed | observers, observers)
