"""Every git call dispatch makes: a worktree per task, the plan's integ branch, landing, export."""

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

LAST_LINE_MAX = 200
LEAVE_TREE = "a check must leave the tree as it found it"


def edited_line(name: str, edited: list[str]) -> str:
    return f"{name} changed tracked files: {', '.join(edited[:10])}; {LEAVE_TREE}"


def _unlock(func: Callable[[str], object], path: str, _exc: BaseException | None) -> None:
    """Retry a removal that failed on permissions after making its parent and itself
    writable: run_check deletes as the agent, and a check may leave read-only folders."""
    if not os.path.lexists(path):
        return
    parent = os.path.dirname(path)
    os.chmod(parent, os.stat(parent).st_mode | stat.S_IRWXU)
    if os.path.isdir(path) and not os.path.islink(path):
        os.chmod(path, os.stat(path).st_mode | stat.S_IRWXU)
        shutil.rmtree(path, onexc=_unlock)
    else:
        func(path)


def remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onexc=_unlock)
        return
    try:
        path.unlink(missing_ok=True)
    except PermissionError as e:
        _unlock(os.unlink, str(path), e)


def fresh_scratch(path: Path) -> Path:
    """Empty path but for a HOME whose git trusts the root-owned repository."""
    path.mkdir(parents=True, exist_ok=True)
    for child in path.iterdir():
        remove_path(child)
    (path / "home").mkdir()
    (path / "home" / ".gitconfig").write_text("[safe]\n\tdirectory = *\n")
    return path


TERMINAL_ESCAPES = re.compile(
    r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\x5c)?|.)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)


class GitError(RuntimeError):
    pass


def git(
    *args: str,
    cwd: Path,
    check: bool = True,
    guard: tuple[str, ...] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    proc = subprocess.run(["git", *guard, *args], cwd=cwd, capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc.stdout.strip()


def run_code(command: str, cwd: Path, timeout_s: int = 1200) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout_s
        )
    except subprocess.TimeoutExpired as e:
        return -1, f"timed out after {timeout_s} s; {_last_line(e.stdout, e.stderr)}"
    return proc.returncode, (proc.stdout + proc.stderr)[-1500:]


def _last_line(*streams: bytes | str | None) -> str:
    # On POSIX a timed-out run leaves its partial output as bytes, even with text=True.
    text = "".join(s.decode(errors="replace") if isinstance(s, bytes) else s or "" for s in streams)
    text = TERMINAL_ESCAPES.sub("", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return f"its last line: {lines[-1][-LAST_LINE_MAX:]}" if lines else "it printed nothing"


@dataclass(frozen=True)
class Landing:
    state: str
    line: str
    ref: str | None = None
    reason: str | None = None


class Workspace:
    def __init__(self, repo: Path, plan_id: str, home: Path):
        self.repo = repo
        self.plan_id = plan_id
        self.home = home
        self.integ_branch = f"integ/{plan_id}"
        self.integ_dir = home / "integ"

    def guard(self, d: Path) -> tuple[str, ...]:
        """Options before every git call made in the worktree d."""
        return ()

    def git_env(self) -> Mapping[str, str] | None:
        """The environment of every git call made in a worktree; None inherits dispatch's."""
        return None

    def run_code(self, command: str, cwd: Path, timeout_s: int = 1200) -> tuple[int, str]:
        return run_code(command, cwd, timeout_s)

    def task_branch(self, task_id: str) -> str:
        return f"dispatch/{self.plan_id}/{task_id}"

    def task_dir(self, task_id: str) -> Path:
        return self.home / "wt" / task_id

    def integ_exists(self) -> bool:
        ref = f"refs/heads/{self.integ_branch}"
        return bool(git("rev-parse", "--verify", "-q", ref, cwd=self.repo, check=False))

    def open(self, base: str) -> str:
        if not self.integ_exists():
            git("branch", self.integ_branch, base, cwd=self.repo)
        if not self.integ_dir.exists():
            self.home.mkdir(parents=True, exist_ok=True)
            git("worktree", "add", "-q", str(self.integ_dir), self.integ_branch, cwd=self.repo)
        return self.tip()

    def tip(self) -> str:
        return git("rev-parse", self.integ_branch, cwd=self.repo)

    def commit_all(self, message: str, paths: list[str]) -> bool:
        guard, env = self.guard(self.integ_dir), self.git_env()
        git("add", "--", *paths, cwd=self.integ_dir, guard=guard, env=env)
        if not git("diff", "--cached", "--name-only", cwd=self.integ_dir, guard=guard, env=env):
            return False
        git("commit", "-q", "-m", message, cwd=self.integ_dir, guard=guard, env=env)
        return True

    def create(self, task_id: str) -> Path:
        path = self.task_dir(task_id)
        if path.exists():
            self.remove(task_id)
        git(
            "worktree",
            "add",
            "-q",
            "-B",
            self.task_branch(task_id),
            str(path),
            self.tip(),
            cwd=self.repo,
        )
        self._exclude_agents()
        return path

    def _exclude_agents(self) -> None:
        rel_exclude = git("rev-parse", "--git-path", "info/exclude", cwd=self.repo)
        exclude = (self.repo / rel_exclude).resolve()
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text() if exclude.exists() else ""
        if ".agents" not in text:
            exclude.write_text(text.rstrip() + ("\n.agents\n" if text else ".agents\n"))

    def commits(self, task_id: str) -> int:
        span = f"{self.integ_branch}..{self.task_branch(task_id)}"
        return int(git("rev-list", "--count", span, cwd=self.repo) or 0)

    def changed_paths(self, task_id: str) -> list[str]:
        base = git("merge-base", self.integ_branch, self.task_branch(task_id), cwd=self.repo)
        out = git("diff", "--name-only", base, self.task_branch(task_id), cwd=self.repo)
        return [p for p in out.splitlines() if p]

    def land(
        self, task_id: str, checks: Sequence[tuple[str, str]], regen: str | None, timeout_s: int
    ) -> Landing:
        before = self.tip()
        self.clear_integ()
        task_dir = self.task_dir(task_id)
        self._cleanup_hooks(task_dir)
        task_guard, integ, env = self.guard(task_dir), self.guard(self.integ_dir), self.git_env()
        rebase = subprocess.run(
            ["git", *task_guard, "rebase", "-q", self.integ_branch],
            cwd=task_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if rebase.returncode != 0:
            git("rebase", "--abort", cwd=task_dir, check=False, guard=task_guard, env=env)
            line = f"rebase onto {self.integ_branch} conflicted"
            return Landing("conflict", line, reason="conflict")
        branch = self.task_branch(task_id)
        git("merge", "-q", "--ff-only", branch, cwd=self.integ_dir, guard=integ, env=env)
        if regen:
            code, out = self.run_code(regen, self.integ_dir, timeout_s)
            if code != 0:
                self._reset(before)
                return Landing("failed", f"regen failed: {out[-300:]}", reason="regen_failed")
            refused = self._commit_regen(task_id, before)
            if refused:
                return refused
        for name, command in checks:
            code, out = self.run_code(command, self.integ_dir, timeout_s)
            if code != 0:
                self._reset(before)
                line = f"{name} failed after landing: {out[-300:]}"
                return Landing("failed", line, reason="check_failed")
            # A check that rewrites files (ruff --fix, a formatter) would let the next check pass
            # on a tree that is not the commit that lands. Its untracked output could do the
            # same (an untracked unittest.py shadows the stdlib), so it is cleared before the
            # next check runs.
            edited = self.tracked_changes()
            if edited:
                self._reset(before)
                return Landing("failed", edited_line(name, edited), reason="check_failed")
            try:
                self.clear_integ()
            except GitError:
                self._reset(before)
                line = f"{name} left files dispatch could not remove; {LEAVE_TREE}"
                return Landing("failed", line, reason="check_failed")
        return Landing("landed", f"landed on {self.integ_branch}", self.tip())

    def clear_integ(self) -> None:
        """Remove untracked files from the integ worktree, keeping ignored ones (a venv,
        node_modules, tool caches) that a check run in the developer's own environment needs."""
        guard, env = self.guard(self.integ_dir), self.git_env()
        git("clean", "-ffdq", cwd=self.integ_dir, guard=guard, env=env)

    def tracked_changes(self) -> list[str]:
        """Tracked paths in the integ worktree whose content differs from HEAD, unquoted."""
        guard, env = self.guard(self.integ_dir), self.git_env()
        out = git(
            "-c", "core.quotePath=false", "diff", "--name-only", "HEAD", "--",
            cwd=self.integ_dir, guard=guard, env=env,
        )  # fmt: skip
        return out.splitlines()

    def _commit_regen(self, task_id: str, before: str) -> Landing | None:
        """Commit what regen changed; a Landing only when the regen output is refused."""
        git("add", "-A", cwd=self.integ_dir)
        if git("diff", "--cached", "--name-only", cwd=self.integ_dir):
            git("commit", "-q", "-m", f"regen after {task_id}", cwd=self.integ_dir)
        return None

    def _cleanup_hooks(self, task_dir: Path) -> None:
        hook_file = task_dir / ".agents" / "hooks.json"
        if hook_file.exists():
            hook_file.unlink()
            git("checkout", "-q", "--", ".agents/hooks.json", cwd=task_dir, check=False)
            try:
                (task_dir / ".agents").rmdir()
            except OSError:
                pass

    def _reset(self, sha: str) -> None:
        guard = self.guard(self.integ_dir)
        git("reset", "-q", "--hard", sha, cwd=self.integ_dir, guard=guard, env=self.git_env())

    def export(self, remote: str = "origin") -> str:
        git("push", "-q", "-u", remote, self.integ_branch, cwd=self.integ_dir)
        return self.integ_branch

    def remove(self, task_id: str) -> None:
        path = self.task_dir(task_id)
        git("worktree", "remove", "--force", str(path), cwd=self.repo, check=False)
        shutil.rmtree(path, ignore_errors=True)
        git("worktree", "prune", cwd=self.repo, check=False)

    def discard(self, task_ids: list[str]) -> None:
        for task_id in task_ids:
            self.remove(task_id)
            git("branch", "-q", "-D", self.task_branch(task_id), cwd=self.repo, check=False)
        git("worktree", "remove", "--force", str(self.integ_dir), cwd=self.repo, check=False)
        shutil.rmtree(self.integ_dir, ignore_errors=True)
        git("worktree", "prune", cwd=self.repo, check=False)
        git("branch", "-q", "-D", self.integ_branch, cwd=self.repo, check=False)


def default_home(plan_id: str) -> Path:
    root = Path(os.environ.get("DISPATCH_HOME", Path.home() / ".dispatch"))
    return root / plan_id
