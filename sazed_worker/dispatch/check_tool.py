"""run_check: the stdio MCP server that runs the approved plan's check for an unattended agent."""

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sazed_worker.dispatch.workspace import edited_line, fresh_scratch, remove_path  # noqa: E402
from sazed_worker.jail import run_jailed  # noqa: E402

TOOL = "run_check"
PROTOCOL = "2025-06-18"
TAIL = 4000
SHELL = "/bin/sh"
DESCRIPTION = (
    "Run this task's checks (the commands the approved plan names, in order) on your worktree "
    "and return pass or fail, naming the check that failed, with the end of its output. It "
    "takes no arguments."
)


def snapshot(root: Path, tracked: list[str]) -> dict[str, bytes | None]:
    """A digest of each tracked path as it is on disk, read without git: this server runs as
    the agent, whose git would read a .git the agent may not reach."""
    found: dict[str, bytes | None] = {}
    for rel in tracked:
        path = root / rel
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                found[rel] = b"link:" + os.fsencode(os.readlink(path))
            elif stat.S_ISREG(mode):
                found[rel] = hashlib.sha256(path.read_bytes()).digest()
            else:
                found[rel] = b"other"
        except FileNotFoundError:
            found[rel] = None
        except OSError:
            found[rel] = b"unreadable"
    return found


def present(root: Path) -> set[str]:
    """Every path under root, without following links."""
    found: set[str] = set()
    for top, dirs, files in os.walk(root):
        rel = Path(top).relative_to(root)
        found.update(str(rel / name) for name in (*dirs, *files))
    return found


def sweep(root: Path, start: set[str]) -> None:
    """Remove every path under root that is not in start."""
    removed: list[str] = []
    for rel in sorted(present(root) - start):
        if not any(rel.startswith(f"{gone}/") for gone in removed):
            remove_path(root / rel)
            removed.append(rel)


def run(spec: dict[str, Any]) -> tuple[bool, str]:
    """(passed, text for the agent) of the task's checks in order in the untrusted jail; the
    first that fails, or that changes a tracked file, stops the run and is named. Each check
    starts on the worktree as the agent left it and an empty scratch."""
    timeout = int(spec["timeout_s"])
    cwd, tracked = Path(spec["cwd"]), list(spec["tracked"])
    before, start = snapshot(cwd, tracked), present(cwd)
    passed: list[str] = []
    out = err = ""
    for name, command in spec["checks"]:
        fresh_scratch(Path(spec["scratch"]))
        try:
            code, out, err = run_jailed(
                [SHELL, "-c", command],
                cwd,
                Path(spec["root"]),
                timeout,
                dict(spec["env"]),
                [Path(p) for p in spec["writable"]],
                [Path(p) for p in spec["read_only"]],
            )
        finally:
            sweep(cwd, start)
        if code is None:
            why = f"it was stopped after {timeout} s" if err.endswith("timed out") else err.strip()
            return False, "".join(passed) + f"{name} failed: {why}"
        if code != 0:
            return False, "".join(passed) + f"{name} failed (exit {code})\n{(out + err)[-TAIL:]}"
        after = snapshot(cwd, tracked)
        edited = [rel for rel in tracked if after[rel] != before[rel]]
        if edited:
            return False, "".join(passed) + edited_line(name, edited)
        passed.append(f"{name} passed (exit 0)\n")
    return True, "".join(passed) + (out + err)[-TAIL:]


def _result(text: str, failed: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(message: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any] | None:
    """The reply to one JSON-RPC message, or None for a notification."""
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        return None
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        reply["result"] = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "dispatch-check", "version": "1"},
        }
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        reply["result"] = {
            "tools": [{"name": TOOL, "description": DESCRIPTION, "inputSchema": schema}]
        }
    elif method == "tools/call":
        if params.get("name") != TOOL:
            reply["result"] = _result(f"there is no tool {params.get('name')!r}", True)
        elif params.get("arguments"):
            reply["result"] = _result(f"{TOOL} takes no arguments", True)
        else:
            try:
                passed, text = run(spec)
            except OSError as e:
                passed, text = False, f"check failed: it could not start: {e}"
            reply["result"] = _result(text, not passed)
    else:
        reply["error"] = {"code": -32601, "message": f"method not found: {method}"}
    return reply


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    args = parser.parse_args()
    if os.geteuid() == 0:
        sys.exit("run_check runs as the agent user, never as root")
    spec = json.loads(Path(args.spec).read_text())
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            reply: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }
        else:
            reply = handle(message, spec) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
