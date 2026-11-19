"""Apply an operator's trusted-directory policy to exact native Codex project keys."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from .app_server import AppServerClient, AppServerError


def operator_policy() -> dict:
    policy = Path.home() / ".config" / "tmux-team" / "codex.toml"
    if not policy.exists():
        return {}
    return tomllib.loads(policy.read_text(encoding="utf-8"))


def matching_projects(paths: list[Path], setting: str) -> list[Path]:
    values = operator_policy().get(setting, [])
    if not isinstance(values, list) or any(
        not isinstance(v, str) or not Path(v).expanduser().is_absolute() for v in values
    ):
        raise ValueError(f"Codex {setting} must be an array of absolute paths")
    roots = [Path(v).expanduser().resolve() for v in values]
    return sorted({p for path in paths if (p := path.resolve()).is_dir() and any(p.is_relative_to(r) for r in roots)})


def apply_project_trust(client: AppServerClient, paths: list[Path]) -> None:
    if not paths:
        return
    for attempt in range(3):
        try:
            write_project_trust(client, paths)
            return
        except AppServerError as exc:
            if attempt == 2 or "configVersionConflict" not in str(exc):
                raise


def write_project_trust(client: AppServerClient, paths: list[Path]) -> None:
    config = client.request("config/read", {"includeLayers": True})
    # Only the user config can record this decision. Use its version for a
    # compare-and-swap so a concurrent operator edit can't be overwritten.
    user = next((layer for layer in config.get("layers") or [] if layer["name"]["type"] == "user"), None)
    projects = (user["config"] if user else {}).get("projects", {})
    edits = []
    for path in paths:
        # Linked worktrees can load .codex settings from the main checkout.
        # The operator's subtree grant must cover that source as well.
        common = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
        )
        sources = [path]
        if common.returncode == 0:
            checkout = Path(common.stdout.strip()).resolve().parent
            if not matching_projects([checkout], "trusted_roots"):
                continue
            sources.append(checkout)
        if any(
            projects.get(str(p), {}).get("trust_level") == "untrusted"
            for source in sources
            for p in (source, *source.parents)
        ):
            continue
        if projects.get(str(path), {}).get("trust_level") != "trusted":
            edits.append(
                {
                    "keyPath": f"projects.{json.dumps(str(path), ensure_ascii=False)}.trust_level",
                    "value": "trusted",
                    "mergeStrategy": "replace",
                }
            )
    if edits:
        client.request(
            "config/batchWrite",
            {"edits": edits, "expectedVersion": user["version"] if user else None, "reloadUserConfig": True},
        )


def trust_local_projects(codex_bin: str, paths: list[Path]) -> None:
    paths = matching_projects(paths, "trusted_roots")
    if not paths:
        return
    # Run in the same operator environment as the local TUI. A private Unix
    # socket avoids publishing a configuration writer on a TCP port.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tt-trust-") as tmp:
        endpoint = f"unix://{tmp}/codex.sock"
        with subprocess.Popen(
            [codex_bin, "app-server", "--listen", endpoint],
            cwd=tmp,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as server:
            try:
                deadline = time.monotonic() + 10
                while not os.path.exists(f"{tmp}/codex.sock"):
                    if server.poll() is not None or time.monotonic() >= deadline:
                        raise AppServerError("local Codex config service did not start")
                    time.sleep(0.05)
                with AppServerClient(endpoint) as client:
                    client.initialize()
                    apply_project_trust(client, paths)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()


if __name__ == "__main__":
    trust_local_projects(sys.argv[1], [Path(p) for p in sys.argv[2:]])
