"""Dispatch's command line, driven from a Claude Code session (plans/17)."""

import argparse
import json
import os
import sys
from pathlib import Path

from sazed_worker.dispatch import integrate, mcp, pr_export, preflight, profiles, unattended
from sazed_worker.dispatch import plan as plans
from sazed_worker.dispatch.board import Board
from sazed_worker.dispatch.mirror import Mirror
from sazed_worker.dispatch.run_agent import run_task
from sazed_worker.dispatch.workspace import GitError, Workspace, default_home


def _profiles(args: argparse.Namespace) -> int:
    try:
        table, source = profiles.load()
    except profiles.ProfilesError as e:
        print(f"refused: {e}")
        return 1
    servers, mcp_source = mcp.load()
    out = {
        "source": source,
        "profiles": table,
        "mcp_source": mcp_source,
        "mcp_servers": sorted(servers),
    }
    print(json.dumps(out, indent=2))
    return 0


NO_PROFILES = ("board", "clean")
LAUNCHES = ("init", "run", "land", "go")
SHARED_UMASK = 0o022


def _load(args: argparse.Namespace, resolves: bool = True) -> tuple[plans.Plan, dict]:
    if resolves:
        profiles.load(args.unattended, getattr(args, "offline", False))
        mcp.load(args.unattended)
    loaded = plans.load(Path(args.plan))
    config = plans.load_config(Path(args.config) if args.config else None)
    config["unattended"] = args.unattended
    return loaded, config


def _preflight(args: argparse.Namespace, loaded: plans.Plan, config: dict) -> list[str]:
    """Print the preflight's warnings and return its refusals; an unattended run has its own."""
    if config["unattended"]:
        return []
    refusals, warnings = preflight.check(loaded, config, args.offline, profiles.current()[1])
    for warning in warnings:
        print(f"dispatch: {warning}", file=sys.stderr)
    return refusals


def _validate(args: argparse.Namespace) -> int:
    try:
        loaded, config = _load(args)
    except profiles.ProfilesError as e:
        print(f"refused: {e}")
        return 1
    except (OSError, ValueError, KeyError) as e:
        print(f"can't read the plan: {e}")
        return 2
    problems = [*_preflight(args, loaded, config), *plans.validate(loaded, config)]
    if problems:
        print("\n".join(f"- {p}" for p in problems))
        return 1
    resolved = {t.id: plans.resolve(t, config) for t in loaded.tasks}
    print(
        json.dumps(
            {"plan": loaded.id, "ok": True, "profiles": profiles.current()[1], "tasks": resolved},
            indent=2,
        )
    )
    return 0


def _context(args: argparse.Namespace):
    resolves = args.command not in NO_PROFILES
    loaded, config = _load(args, resolves)
    problems = plans.validate(loaded, config) if resolves else []
    if problems:
        raise plans.PlanError("the plan doesn't validate:\n" + "\n".join(problems))
    home = default_home(loaded.id)
    repo = Path(args.repo).resolve()
    if not config["unattended"]:
        ws = Workspace(repo, loaded.id, home)
        return loaded, config, ws, Board(home, Mirror.from_env(loaded.id))
    ws = unattended.UnattendedWorkspace(repo, loaded.id, home, loaded.regen_outputs)
    if args.command not in LAUNCHES:
        return loaded, config, ws, Board(home, Mirror.from_env(loaded.id))
    unattended.preflight(loaded, config, ws)
    os.umask(SHARED_UMASK)
    os.environ.update(unattended.ROOT_GIT_ENV)
    board = Board(home, Mirror.from_env(loaded.id))
    ws.seal()
    return loaded, config, ws, board


def _print_board(plan: plans.Plan, board: Board) -> None:
    latest = board.latest()
    for t in plan.tasks:
        row = latest.get(t.id)
        if row:
            cost = f" ${row['cost_usd']:.4f}" if isinstance(row.get("cost_usd"), float) else ""
            print(f"{t.id:16} {row['state']:9} {row['line'][:90]}{cost}")
        else:
            print(f"{t.id:16} {'—':9} not started")


def _act(args: argparse.Namespace) -> int:
    try:
        plan, config, ws, board = _context(args)
        if args.command == "init":
            print(integrate.init(plan, ws, board, args.base, config))
        elif args.command == "run":
            chosen = [t for t in plan.tasks if not args.task or t.id in args.task]
            for task in chosen:
                print(json.dumps(run_task(plan, task, ws, board, config)))
        elif args.command == "land":
            for row in integrate.land(plan, ws, board, config):
                print(json.dumps(row))
        elif args.command == "go":
            refusals = _preflight(args, plan, config)
            if refusals:
                print("\n".join(f"refused: {r}" for r in refusals))
                return 1
            print(
                json.dumps(
                    integrate.go(plan, ws, board, args.base, config, args.parallel), indent=2
                )
            )
        elif args.command == "board":
            _print_board(plan, board)
        elif args.command == "export":
            print(
                integrate.export(
                    plan,
                    ws,
                    board,
                    args.base,
                    args.title or plan.id,
                    args.body,
                    config,
                    open_pr=not args.no_pr,
                )
            )
        elif args.command == "sync":
            if not board.mirror:
                print("refused: DISPATCH_SAZED_URL is not set")
                return 1
            board.mirror.plan(plan, config, ws.repo, args.base)
            for path in sorted(board.dir.glob("*.jsonl")):
                for row in board.rows(path.stem):
                    board.mirror.row(row)
        elif args.command == "clean":
            integrate.clean(plan, ws, board)
    except (pr_export.ExportRefused, unattended.Refused) as e:
        print(f"refused: {e} (reason: {e.reason})")
        return 1
    except pr_export.ExportUnclear as e:
        print(e)
        return 1
    except (
        plans.PlanError,
        profiles.ProfilesError,
        integrate.IntegrateError,
        GitError,
        OSError,
    ) as e:
        print(f"refused: {e}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sazed_worker.dispatch")
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str, func=_act) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("plan")
        p.add_argument("--config", help="a workstream TOML with defaults, profiles and check")
        p.add_argument(
            "--unattended",
            action="store_true",
            help="run as the worker does: agents have no shell and run as the agent user, "
            "checks run in the jail, and export sends the PR to Sazed and never pushes",
        )
        p.set_defaults(func=func)
        if func is _act:
            p.add_argument("--repo", default=".", help="the target repo (default: here)")
            p.add_argument("--base", default="main", help="the branch integ/<plan> starts from")
        return p

    sub.add_parser("profiles", help="list the resolved agent profiles").set_defaults(func=_profiles)
    offline = {
        "action": "store_true",
        "help": "ignore DISPATCH_SAZED_URL: profiles come from the cache and rows stay in the "
        "local board until sync",
    }
    command("validate", "check a plan before anything runs", _validate).add_argument(
        "--offline", **offline
    )
    command("init", "open integ/<plan> and commit the interface files")
    command("run", "run tasks whose dependencies landed").add_argument("--task", nargs="*")
    command("land", "land done tasks in dependency order")
    go = command("go", "run, land and repeat until nothing moves")
    go.add_argument("--parallel", type=int, default=3)
    go.add_argument("--offline", **offline)
    command("board", "show each task's latest row")
    exp = command("export", "open one draft PR of integ/<plan>")
    exp.add_argument("--title")
    exp.add_argument("--body")
    exp.add_argument("--no-pr", action="store_true", help="push only")
    command("sync", "post the plan and every board row to Sazed")
    command("clean", "remove the plan's worktrees and task branches")
    args = parser.parse_args(argv)
    if "DISPATCH_SAZED_URL" in os.environ:
        # Stripped once here, so the preflight, profiles, MCP and the mirror read the same value.
        os.environ["DISPATCH_SAZED_URL"] = os.environ["DISPATCH_SAZED_URL"].strip()
    if getattr(args, "offline", False):
        # Profiles, the MCP registry and the mirror all read this variable: without it they use
        # their caches and the local board, so nothing reaches Sazed until sync.
        os.environ.pop("DISPATCH_SAZED_URL", None)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
