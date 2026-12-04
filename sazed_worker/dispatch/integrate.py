"""The integrator: seed interfaces, land done tasks in dependency order, export one draft PR."""

import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sazed_worker.dispatch import pr_export
from sazed_worker.dispatch.board import RED, Board
from sazed_worker.dispatch.halt import Halt
from sazed_worker.dispatch.plan import Check, Plan, Task, checks_for, resolve
from sazed_worker.dispatch.rules import glob_match
from sazed_worker.dispatch.run_agent import refusal, run_task, unready_deps
from sazed_worker.dispatch.workspace import Workspace, edited_line

NO_TESTS_RAN = 5


class IntegrateError(RuntimeError):
    pass


def order(plan: Plan) -> list[Task]:
    tasks = {t.id: t for t in plan.tasks}
    done: list[str] = []

    def visit(tid: str) -> None:
        if tid in done:
            return
        for dep in tasks[tid].depends_on:
            visit(dep)
        done.append(tid)

    for t in plan.tasks:
        visit(t.id)
    return [tasks[t] for t in done]


def _checks(plan: Plan, task: Task | None, config: dict[str, Any]) -> list[Check]:
    found = checks_for(plan, task, config)
    if not found:
        raise IntegrateError("no check to land against")
    return found


def init(
    plan: Plan, ws: Workspace, board: Board, base: str, config: dict[str, Any] | None = None
) -> str:
    """Open integ/<plan> and commit the shared interface files once the check passes on them."""
    config = config or {}
    if board.mirror:
        board.mirror.plan(plan, config, ws.repo, base)
    fresh = not ws.integ_exists()
    ws.open(base)
    if plan.interface_files:
        # Each check sees only the base and the interface files, never an earlier check's
        # output, and the commit holds the files as written, whatever a check did to them.
        for name, command in _checks(plan, None, config):
            ws.clear_integ()
            _write_interfaces(plan, ws)
            code, out = ws.run_code(command, ws.integ_dir)
            if code not in (0, NO_TESTS_RAN):
                if fresh:
                    ws.discard([])
                raise IntegrateError(f"the {name} fails on the interface files: {out[-300:]}")
            edited = [p for p in ws.tracked_changes() if p not in plan.interface_files]
            if edited:
                if fresh:
                    ws.discard([])
                else:
                    ws._reset(ws.tip())
                raise IntegrateError(edited_line(name, edited))
        ws.clear_integ()
        _write_interfaces(plan, ws)
        ws.commit_all(f"Interfaces for {plan.id}", list(plan.interface_files))
    return ws.tip()


def _write_interfaces(plan: Plan, ws: Workspace) -> None:
    for rel, content in plan.interface_files.items():
        path = ws.integ_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def land(
    plan: Plan,
    ws: Workspace,
    board: Board,
    config: dict[str, Any] | None = None,
    halt: Halt | None = None,
) -> list[dict[str, Any]]:
    """Land every done code task whose dependencies landed, in order; stop at the first red."""
    config = config or {}
    rows = []
    for task in order(plan):
        if halt and halt.reason:
            break
        cfg = resolve(task, config)
        if cfg["read_only"] or board.state(task.id) != "done":
            continue
        if unready_deps(plan, task, board, config):
            continue
        strays = [
            p for p in ws.changed_paths(task.id) if not any(glob_match(p, g) for g in task.owns)
        ]
        if strays:
            line = f"left its owns: {', '.join(strays)}"
            rows.append(board.write(task.id, "failed", line, reason="left_owns"))
            break
        landing = ws.land(task.id, _checks(plan, task, config), plan.regen, int(cfg["timeout_s"]))
        killable = landing.reason in ("check_failed", "regen_failed")
        stopped = halt.row() if halt and killable else None
        if stopped:
            # A check the stop killed says nothing about the work, so it is not check_failed.
            state, reason, line = stopped
            rows.append(board.write(task.id, state, line, reason=reason))
            break
        rows.append(
            board.write(
                task.id, landing.state, landing.line, ref=landing.ref, reason=landing.reason
            )
        )
        if landing.state != "landed":
            break
    return rows


def go(
    plan: Plan,
    ws: Workspace,
    board: Board,
    base: str,
    config: dict[str, Any] | None = None,
    parallel: int = 3,
    halt: Halt | None = None,
) -> dict[str, str]:
    """Run every ready task, land what finished, repeat until nothing moves or a stop."""
    config = config or {}

    def halted() -> bool:
        return bool(halt and halt.reason)

    def start(task: Task) -> None:
        if not halted():
            run_task(plan, task, ws, board, config, halt)

    init(plan, ws, board, base, config)
    while True:
        states = {t.id: board.state(t.id) for t in plan.tasks}
        ready = [
            t
            for t in plan.tasks
            if states[t.id] in (None, "blocked") and not refusal(plan, t, board, config)
        ]
        if ready:
            with ThreadPoolExecutor(max_workers=parallel) as pool:
                list(pool.map(start, ready))
        landed = land(plan, ws, board, config, halt)
        moved = bool(ready) or any(r["state"] == "landed" for r in landed)
        red = any(r["state"] in RED for r in landed)
        if red or not moved or halted():
            return {t.id: board.state(t.id) or "not started" for t in plan.tasks}


def export(
    plan: Plan,
    ws: Workspace,
    board: Board,
    base: str,
    title: str,
    body: str | None,
    config: dict[str, Any] | None = None,
    open_pr: bool = True,
    plan_hash: str | None = None,
    job_id: str | None = None,
) -> str:
    """Open one draft PR of integ/<plan> into base; never merges, never targets main. By hand
    it pushes and runs gh; unattended it sends the changed files to Sazed and pushes nothing."""
    config = config or {}
    unattended = bool(config.get("unattended"))
    if unattended:
        pr_export.check_plan_id(plan.id)
        if not open_pr:
            raise pr_export.ExportRefused(
                "refused", "--no-pr only pushes, and an unattended export never pushes"
            )
    code = [t for t in plan.tasks if not resolve(t, config)["read_only"]]
    unlanded = [t.id for t in code if board.state(t.id) != "landed"]
    if unlanded:
        sentence = f"not every code task landed: {', '.join(unlanded)}"
        if unattended:
            raise pr_export.ExportRefused("refused", sentence)
        raise IntegrateError(sentence)
    if unattended:
        start = pr_export.base_sha(ws, base)
        body = body or pr_export.body(plan, ws, board, start)
        payload = pr_export.request(ws, base, start, title, body)
        if plan_hash:
            payload["plan_hash"] = plan_hash
        return pr_export.send(plan.id, payload, job_id)
    if open_pr and not body:
        body = pr_export.hand_body(plan, ws, board, base)
    branch = ws.export()
    if not open_pr:
        return branch
    gh = shlex.split(os.environ.get("DISPATCH_GH", "gh"))
    proc = subprocess.run(
        [
            *gh,
            "pr",
            "create",
            "--draft",
            "--base",
            base,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
        ],
        cwd=ws.integ_dir,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise IntegrateError(f"gh pr create failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def clean(plan: Plan, ws: Workspace, board: Board) -> None:
    running = [t.id for t in plan.tasks if board.state(t.id) == "running"]
    if running:
        raise IntegrateError(f"still running: {', '.join(running)}")
    ws.discard([t.id for t in plan.tasks])
    for t in plan.tasks:
        board.write(t.id, "cleaned", "worktree and branch removed")
