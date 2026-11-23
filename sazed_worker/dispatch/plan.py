"""A dispatch plan: its shape, each task's resolved profile, and the checks that refuse it."""

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from sazed_worker.dispatch.profiles import cache_note, current
from sazed_worker.dispatch.rules import glob_match

DEFAULT_PROFILE = "implement"
DEFAULTS: dict[str, Any] = {"read_only": False, "evidence_required": False}
RESOURCES = ("model", "effort", "budget_usd", "timeout_s")
REQUIRED = ("model", "timeout_s")
_WILD = set("*?[")


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Task:
    id: str
    goal: str
    done: str
    owns: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    check: str | None = None
    profile: str = DEFAULT_PROFILE
    overrides: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    id: str
    tasks: list[Task]
    check: str | None = None
    interfaces: list[str] = field(default_factory=list)
    regen: str | None = None
    regen_outputs: list[str] = field(default_factory=list)
    interface_files: dict[str, str] = field(default_factory=dict)
    project: str | None = None
    board_plan: str | None = None


class Check(NamedTuple):
    name: str
    command: str


TASK_CHECK = "task check"
WORKSTREAM_CHECK = "workstream check"


def checks_for(plan: Plan, task: Task | None, config: dict[str, Any]) -> list[Check]:
    """What a task lands against, in run order: its own check, then the workstream's. A task's
    check adds to the workstream's and never replaces it, so a task check that skips the
    formatter can't land unformatted code."""
    own = task.check if task else None
    workstream = plan.check or config.get("check")
    found = [Check(TASK_CHECK, own)] if own and own != workstream else []
    if workstream:
        found.append(Check(WORKSTREAM_CHECK, workstream))
    return found


_TASK_KEYS = {"id", "goal", "done", "owns", "depends_on", "check", "profile"}


def load(path: Path) -> Plan:
    return parse(json.loads(path.read_text()))


def parse(data: dict[str, Any]) -> Plan:
    tasks = []
    for raw in data.get("tasks", []):
        known = {k: raw[k] for k in _TASK_KEYS if k in raw}
        if "id" not in known or "goal" not in known:
            raise PlanError(f"every task needs an id and a goal: {raw}")
        known.setdefault("done", "")
        overrides = {k: v for k, v in raw.items() if k not in _TASK_KEYS}
        tasks.append(Task(**known, overrides=overrides))
    files = data.get("interface_files", {})
    return Plan(
        id=data["id"],
        tasks=tasks,
        check=data.get("check"),
        interfaces=list(dict.fromkeys([*data.get("interfaces", []), *files])),
        regen=data.get("regen"),
        regen_outputs=list(data.get("regen_outputs", [])),
        interface_files=files,
        project=data.get("project"),
        board_plan=data.get("board_plan"),
    )


def load_config(path: Path | None) -> dict[str, Any]:
    return tomllib.loads(path.read_text()) if path and path.exists() else {}


def resolve(task: Task, config: dict[str, Any]) -> dict[str, Any]:
    """The task's run settings: defaults, then its profile, then the config's, then its own."""
    registry, source = current()
    profiles = registry | config.get("profiles", {})
    if task.profile not in profiles:
        raise PlanError(f"task {task.id}: unknown profile {task.profile!r}{cache_note(source)}")
    local = config.get("profiles", {}).get(task.profile, {})
    if any("capability" in layer for layer in (config.get("defaults", {}), local, task.overrides)):
        raise PlanError(
            f"task {task.id}: capability comes only from the registry; "
            "use read_only in a workstream profile"
        )
    row = registry.get(task.profile)
    base = registry.get(DEFAULT_PROFILE, {}) if row is None else {}
    merged = DEFAULTS | {k: base[k] for k in RESOURCES if base.get(k) is not None}
    merged |= config.get("defaults", {})
    merged |= {k: v for k, v in (row or {}).items() if v is not None}
    merged |= local | task.overrides
    missing = [k for k in REQUIRED if merged.get(k) in (None, "")]
    if missing:
        raise PlanError(f"task {task.id}: no {', '.join(missing)}")
    cap = merged.get("max_tool_calls")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
        raise PlanError(
            f"task {task.id}: max_tool_calls must be a whole number of 1 or more, or none, "
            f"not {cap!r}"
        )
    return merged | {"profile": task.profile, "profile_source": source}


def could_overlap(a: str, b: str) -> bool:
    """Whether some path could match both globs; errs toward yes."""
    sa, sb = a.strip("/").split("/"), b.strip("/").split("/")
    while sa and sb:
        x, y = sa.pop(0), sb.pop(0)
        if x == "**" or y == "**":
            return True
        wild_x, wild_y = bool(_WILD & set(x)), bool(_WILD & set(y))
        if wild_x and wild_y:
            continue
        if wild_x and not glob_match(y, x) or wild_y and not glob_match(x, y):
            return False
        if not wild_x and not wild_y and x != y:
            return False
    return not sa and not sb or (sa or sb) == ["**"]


def _ancestors(tasks: dict[str, Task]) -> dict[str, set[str]]:
    seen: dict[str, set[str]] = {}

    def walk(tid: str, path: tuple[str, ...]) -> set[str]:
        if tid in path:
            raise PlanError(f"dependency cycle: {' -> '.join((*path, tid))}")
        if tid not in seen:
            found: set[str] = set()
            for dep in tasks[tid].depends_on:
                found |= {dep} | walk(dep, (*path, tid))
            seen[tid] = found
        return seen[tid]

    for tid in tasks:
        walk(tid, ())
    return seen


def validate(plan: Plan, config: dict[str, Any] | None = None) -> list[str]:
    """Every reason this plan can't run; empty when it can."""
    config = config or {}
    problems: list[str] = []
    ids = [t.id for t in plan.tasks]
    if not plan.tasks:
        return ["the plan has no tasks"]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        return [f"duplicate task ids: {', '.join(dupes)}"]
    tasks = {t.id: t for t in plan.tasks}
    for t in plan.tasks:
        unknown = [d for d in t.depends_on if d not in tasks]
        if unknown:
            problems.append(f"task {t.id} depends on unknown tasks: {', '.join(unknown)}")
    if problems:
        return problems
    try:
        ancestors = _ancestors(tasks)
    except PlanError as e:
        return [str(e)]

    settings: dict[str, dict[str, Any]] = {}
    for t in plan.tasks:
        try:
            settings[t.id] = resolve(t, config)
        except PlanError as e:
            problems.append(str(e))
            continue
        if not t.done.strip():
            problems.append(f"task {t.id} has no done: say what finished looks like")
        if settings[t.id]["read_only"]:
            if t.owns:
                problems.append(f"task {t.id} is read-only ({t.profile}) but owns files")
            continue
        if not t.owns:
            problems.append(f"task {t.id} changes code but owns nothing")
        if not checks_for(plan, t, config):
            problems.append(f"task {t.id} has no check of its own or the plan's")
        for glob in t.owns:
            shared = [i for i in plan.interfaces if could_overlap(glob, i)]
            if shared:
                problems.append(
                    f"task {t.id} owns shared interface files {', '.join(shared)}; "
                    "interfaces are committed at init, never owned"
                )

    writers = [t for t in plan.tasks if t.id in settings and not settings[t.id]["read_only"]]
    for i, a in enumerate(writers):
        for b in writers[i + 1 :]:
            if a.id in ancestors[b.id] or b.id in ancestors[a.id]:
                continue
            clash = [f"{x} / {y}" for x in a.owns for y in b.owns if could_overlap(x, y)]
            if clash:
                problems.append(
                    f"tasks {a.id} and {b.id} can run together but both own {'; '.join(clash)}"
                )
    return problems
