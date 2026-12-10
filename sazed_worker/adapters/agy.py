"""Antigravity (`agy`): its command line and how its stream-json events are read."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config
from .contract import PermissionDenied, RunSpec, ToolCall, tool_kind

if TYPE_CHECKING:
    from ..run import Run

NAME = "agy"
CAPABILITIES = frozenset({"research", "review"})
RESUMES = True
TOOL_POLICY = "print_mode_denial"  # pinned by test_worker_launch_pins
READS_CONTEXT = ("AGENTS.md", "GEMINI.md")
PERMISSION_MODES = frozenset({"default", "bypassPermissions"})
DENIAL_MARK = "user denied permission"


def available() -> bool:
    return Path(config.AGY).exists()


def extra_env() -> dict[str, str]:
    return {}


def command(spec: RunSpec) -> list[str]:
    if spec.permission_mode not in PERMISSION_MODES:
        raise ValueError(f"agy can't set permission mode {spec.permission_mode!r}")
    job = spec.argv_layout == "job"
    cmd = [*spec.binary]
    if job:
        cmd.append(f"--prompt={spec.prompt}")
    cmd += ["--output-format=stream-json", f"--model={spec.model}"]
    if spec.print_timeout_s is not None:
        cmd.append(f"--print-timeout={spec.print_timeout_s}s")
    if spec.effort:
        cmd.append(f"--effort={spec.effort}")
    if spec.permission_mode == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    if not spec.slash_commands:
        cmd.append("--disable-slash-commands")
    if spec.output_schema is not None:
        cmd += ["--json-schema", json.dumps(spec.output_schema)]
    if spec.resume:
        cmd.append(f"--conversation={spec.resume}")
    if not job:
        cmd.append(f"--prompt={spec.prompt}")
    return cmd


def trim_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """What's saved of an event: the answer's word-by-word chunks are dropped (the result event
    carries the whole answer); everything else is kept."""
    step = event.get("step_update")
    if (isinstance(step, dict) and step.get("step_type") == "agent_response"
            and step.get("state") == "ACTIVE" and "text_delta" in step):
        return None
    return event


def _denied(run: "Run", tool: str, call_id: str | None) -> None:
    """One PermissionDenied per kind of action per run (run_command and Bash are both execute)."""
    kind = tool_kind(tool)
    key = tool if kind == "other" else kind
    if key not in run.denied_actions:
        run.denied_actions.add(key)
        run.emit(PermissionDenied(tool, call_id))


def _tool_name(step: dict[str, Any]) -> str:
    tool_name = str(step.get("tool_name") or "?")
    if tool_name == "call_mcp_tool":
        info = step.get("tool_info")
        params = info.get("parameters") if isinstance(info, dict) else None
        mcp_tool = params.get("ToolName") if isinstance(params, dict) else None
        if mcp_tool:
            tool_name = str(mcp_tool)
    return tool_name


def _step_error(step: dict[str, Any]) -> dict[str, Any] | None:
    info = step.get("tool_info")
    error = info.get("error") if isinstance(info, dict) else None
    return error if isinstance(error, dict) else None


def _tool_step(run: "Run", step: dict[str, Any]) -> None:
    state = step.get("state")
    if state not in ("DONE", "ERROR"):
        return
    tool_name = _tool_name(step)
    index = step.get("step_index")
    call_id = None if index is None else str(index)
    error = _step_error(step)
    if state == "ERROR" and error and DENIAL_MARK in str(error.get("message")):
        _denied(run, tool_name, call_id)
        return
    failed = state == "ERROR" or step.get("error")
    status = "failed" if failed else "completed"
    run.emit(ToolCall(call_id, tool_name, tool_kind(tool_name), status))


def _denied_name(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("display_name") or item.get("action") or "?")
    return str(item)


def handle_event(run: "Run", event: dict[str, Any]) -> None:
    if isinstance(event.get("conversation_id"), str):
        run.session_id = event["conversation_id"]
    step = event.get("step_update")
    if isinstance(step, dict) and step.get("step_type") == "tool":
        _tool_step(run, step)
    if event.get("event") == "result" and isinstance(event.get("result"), dict):
        r = event["result"]
        run.session_id = r.get("conversation_id") or run.session_id
        denied = r.get("denied_actions")
        for item in denied if isinstance(denied, list) else []:
            _denied(run, _denied_name(item), None)
        response = str(r.get("response") or "").strip()
        timed_out = r.get("finished_reason") == "print_timeout"
        if timed_out:
            run.stop("timed_out")
        run.record_result({
            "response": response,
            "ok": r.get("status") == "SUCCESS" and not timed_out and (not denied or bool(response)),
            "error": r.get("error"),
            "usage": r.get("usage"),
            "duration_seconds": r.get("duration_seconds"),
            "denied": denied,
            "turns": r.get("num_turns"),
            "session_id": r.get("conversation_id"),
            "cost_usd": None,
            "structured_output": r.get("structured_output"),
        })
