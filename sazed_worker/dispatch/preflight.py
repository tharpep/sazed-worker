"""What is wrong with this machine before a hand run: Sazed, this checkout, the check's tools."""

import os
import platform
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from sazed_worker.dispatch.plan import Plan

CHECKOUT = Path(__file__).resolve().parents[2]
FETCH_TIMEOUT_S = 20
WINDOWS_MOUNT = "/mnt/"
SEPARATORS = set("&|;()")
REDIRECTS = set("<>")
NO_URL = (
    "DISPATCH_SAZED_URL is not set, so no row would reach the board (dispatch manual, Board "
    "upkeep). It lives in ~/.config/ai-context/agent.env, which ~/.bashrc sources and a login "
    "shell may skip: source that file, or pass --offline for a run meant to stay off the board "
    "(sync posts its rows later)."
)


def check(
    plan: Plan, config: dict[str, Any], offline: bool, profile_source: str
) -> tuple[list[str], list[str]]:
    """(refusals, warnings): every problem found, and a refusal stops the run."""
    refusals, warnings = [], []
    url = os.environ.get("DISPATCH_SAZED_URL", "")
    if not url:
        if not offline:
            refusals.append(NO_URL)
    elif profile_source != "sazed":
        # A warning, not a refusal: rows that fail to post stay in the local board for sync, and
        # a blip in Sazed should not stop a run that would otherwise land.
        warnings.append(
            f"Sazed at {url} did not answer, so profiles came from the cache and rows will not "
            "reach the board until sync"
        )
    warnings += behind(CHECKOUT)
    if under_wsl():
        warnings += windows_tools(checks(plan, config))
    return refusals, warnings


def _git(checkout: Path, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", *args], cwd=checkout, capture_output=True, text=True, timeout=timeout, env=env
    )


def behind(checkout: Path) -> list[str]:
    """How far this checkout trails its upstream, after one bounded fetch."""
    try:
        upstream = _git(checkout, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    except OSError:
        return []
    if upstream.returncode != 0:
        return []
    out = []
    try:
        fetched = _git(checkout, "fetch", "-q", timeout=FETCH_TIMEOUT_S)
        failure = (fetched.stderr.strip() or "no reason given") if fetched.returncode else ""
    except subprocess.TimeoutExpired:
        failure = f"no answer in {FETCH_TIMEOUT_S} s"
    if failure:
        out.append(
            f"could not fetch {upstream.stdout.strip()} ({failure.splitlines()[0][:200]}), "
            "so the commit count is from the last fetch"
        )
    count = _git(checkout, "rev-list", "--count", "HEAD..@{u}").stdout.strip()
    if count not in ("", "0"):
        out.append(
            f"the sazed-worker checkout at {checkout} is {count} commits behind "
            f"{upstream.stdout.strip()}: pull it before the run, since tasks on old dispatch "
            "code can be reaped"
        )
    return out


def under_wsl() -> bool:
    return "microsoft" in platform.uname().release.lower()


def checks(plan: Plan, config: dict[str, Any]) -> list[str]:
    found = [plan.check, config.get("check"), *(t.check for t in plan.tasks)]
    return list(dict.fromkeys(c for c in found if c))


def tools(command: str) -> list[str]:
    """The program each simple command in a shell line starts, read without running it."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    names, start, skip = [], True, False
    for token in tokens:
        if skip:
            skip = False
        elif set(token) <= SEPARATORS:
            start = True
        elif set(token) <= REDIRECTS:
            skip = True
        elif start and "=" not in token:
            if "/" not in token:
                names.append(token)
            start = False
    return names


def windows_tools(commands: list[str]) -> list[str]:
    """Each tool a check calls that resolves to a Windows binary under WSL."""
    out = []
    names = dict.fromkeys(name for c in commands for name in tools(c))
    for name in names:
        path = shutil.which(name)
        if path and path.startswith(WINDOWS_MOUNT):
            out.append(
                f"the check calls {name}, which resolves to {path}, a Windows binary under WSL: "
                f"install a Linux {name} or put one first on PATH"
            )
    return out
