"""What is wrong with this machine before a hand run: Sazed, this checkout, the check's tools."""

import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from sazed_worker.dispatch.plan import Plan, PlanError, checks_for, resolve

CHECKOUT = Path(__file__).resolve().parents[2]
WEB_CAPABILITIES = ("research", "browse")
FETCH_TIMEOUT_S = 20
BATCH_SSH = "ssh -o BatchMode=yes"
WINDOWS_MOUNT = "/mnt/"
SEPARATORS = set("&|;()")
REDIRECTS = set("<>")
WRAPPERS = {"env", "timeout", "nice", "nohup", "time", "exec", "command"}
WRAPPER_OPTION_ARGS = {"-u", "-C", "-S", "-s", "-k", "-n"}
WRAPPER_ARG = re.compile(r"^(-.*|\w+=.*|\d+(\.\d+)?[smhd]?)$")
BUILTINS = set(
    ". : [ [[ alias break case cd continue do done echo elif else esac eval exit export false fi "
    "for function if local printf pushd popd read return set shift source test then trap true "
    "type ulimit umask unset until wait while { }".split()
)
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
    parts = urllib.parse.urlsplit(url)
    if not url:
        if not offline:
            refusals.append(NO_URL)
    elif parts.scheme not in ("http", "https") or not parts.netloc:
        refusals.append(
            f"DISPATCH_SAZED_URL is {url!r}, not an http(s) URL, so no row would reach the board "
            "(dispatch manual, Board upkeep). Fix it in ~/.config/ai-context/agent.env, or pass "
            "--offline for a run meant to stay off the board (sync posts its rows later)."
        )
    elif profile_source != "sazed":
        # A warning, not a refusal: rows that fail to post stay in the local board for sync, and
        # a blip in Sazed should not stop a run that would otherwise land.
        warnings.append(
            f"Sazed at {url} did not answer the profiles request, so profiles came from the "
            "cache; rows stay in the local board for sync if posting them fails"
        )
    warnings += behind(CHECKOUT)
    warnings += check_tools(checks(plan, config), under_wsl())
    warnings += no_web(plan, config)
    return refusals, warnings


def no_web(plan: Plan, config: dict[str, Any]) -> list[str]:
    """A warning per Claude task whose capability expects the web: read-only launches get Read,
    Grep and Glob only, and a bare WebFetch approval would fetch any URL unwatched."""
    out = []
    for task in plan.tasks:
        try:
            cfg = resolve(task, config)
        except PlanError:
            continue
        capability = cfg.get("capability")
        claude = cfg.get("engine", "claude") == "claude"
        if claude and capability in WEB_CAPABILITIES and not cfg.get("mcp"):
            out.append(
                f"task {task.id} has capability {capability} on claude, which gets no web tools: "
                "grant an MCP search or browser tool, or run it on agy"
            )
    return out


def _git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=checkout, capture_output=True, text=True)


def _fetch(checkout: Path) -> str:
    """Why one bounded, promptless fetch failed; empty when it worked."""
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
    user_ssh = "GIT_SSH_COMMAND" in env or "GIT_SSH" in env
    if not user_ssh and not _git(checkout, "config", "core.sshCommand").stdout.strip():
        env["GIT_SSH_COMMAND"] = BATCH_SSH
    # Its own session, so the timeout kills the ssh child too and nothing can open the terminal.
    proc = subprocess.Popen(
        ["git", "fetch", "-q"],
        cwd=checkout,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _, err = proc.communicate(timeout=FETCH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return f"no answer in {FETCH_TIMEOUT_S} s"
    if proc.returncode == 0:
        return ""
    return (err.strip() or "no reason given").splitlines()[0][:200]


def behind(checkout: Path) -> list[str]:
    """How far this checkout trails its upstream, after one bounded fetch."""
    try:
        upstream = _git(checkout, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    except OSError:
        return []
    if upstream.returncode != 0:
        return []
    name = upstream.stdout.strip()
    out = []
    failure = _fetch(checkout)
    if failure:
        out.append(
            f"could not fetch {name} ({failure}), so the commit count is from the last fetch"
        )
    count = _git(checkout, "rev-list", "--count", "HEAD..@{u}").stdout.strip()
    if count not in ("", "0"):
        out.append(
            f"the sazed-worker checkout at {checkout} is {count} commits behind {name}: pull it "
            "before the run, since tasks on old dispatch code can be reaped"
        )
    return out


def under_wsl() -> bool:
    return "microsoft" in platform.uname().release.lower()


def checks(plan: Plan, config: dict[str, Any]) -> list[str]:
    found = [c.command for c in checks_for(plan, None, config)]
    found += [c.command for t in plan.tasks for c in checks_for(plan, t, config)]
    return list(dict.fromkeys(found))


def _line_tools(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    names, start, wrapped, skip = [], True, False, False
    for token in tokens:
        if skip:
            skip = False
        elif set(token) <= SEPARATORS:
            start, wrapped = True, False
        elif set(token) <= REDIRECTS:
            skip = True
        elif start and token == "!":
            continue
        elif wrapped and token in WRAPPER_OPTION_ARGS:
            skip = True
        elif wrapped and WRAPPER_ARG.match(token):
            continue
        elif start and (wrapped or "=" not in token):
            start = wrapped = token in WRAPPERS
            if not start and ("/" not in token or token.startswith("/")):
                names.append(token)
    return names


def tools(command: str) -> list[str]:
    """The program each simple command in a check starts, read without running it; the words
    inside a bash -c string are not read."""
    joined = command.replace("\\\n", " ")
    return [name for line in joined.splitlines() for name in _line_tools(line)]


def check_tools(commands: list[str], wsl: bool) -> list[str]:
    """Each tool a check calls that is not on PATH, or under WSL resolves to a Windows binary."""
    out = []
    names = dict.fromkeys(name for c in commands for name in tools(c))
    for name in names:
        if name in BUILTINS:
            continue
        path = shutil.which(name)
        if path is None:
            out.append(f"the check calls {name}, which is not on PATH here")
        elif wsl and path.startswith(WINDOWS_MOUNT):
            out.append(
                f"the check calls {name}, which resolves to {path}, a Windows binary under WSL: "
                f"install a Linux {name} or put one first on PATH"
            )
    return out
