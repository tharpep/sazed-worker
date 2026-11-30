"""The preflight: what validate and go say about this machine before a hand run starts."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sazed_worker.dispatch import mcp, preflight, profiles
from sazed_worker.dispatch.__main__ import main
from sazed_worker.dispatch.plan import Plan, Task
from sazed_worker.dispatch.workspace import git, run_code
from tests import registry

PLAN = {
    "id": "p1",
    "check": "cd web && pnpm install && CI=1 pnpm test > out.txt; ./scripts/lint.sh | tee log",
    "tasks": [{"id": "api", "goal": "g", "done": "d", "owns": ["src/api/**"]}],
}


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["config", "commit.gpgsign", "false"],
    ):
        git(*args, cwd=path)
    return path


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name)
    git("add", name, cwd=repo)
    git("commit", "-q", "-m", name, cwd=repo)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dispatch-preflight-"))
        self.repo = _repo(self.tmp / "repo")
        _commit(self.repo, "README.md")
        (self.tmp / "plan.json").write_text(json.dumps(PLAN))
        registry.write_cache(self.tmp / "home")
        env = {"DISPATCH_HOME": str(self.tmp / "home"), "DISPATCH_SAZED_URL": ""}
        for patch in (
            mock.patch.dict("os.environ", env),
            mock.patch.object(preflight, "CHECKOUT", self.tmp),
            mock.patch.object(preflight, "under_wsl", return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([args[0], str(self.tmp / "plan.json"), *args[1:]])
        return code, out.getvalue(), err.getvalue()

    def test_validate_refuses_without_the_sazed_url_and_names_where_it_lives(self):
        code, out, _ = self.cli("validate")
        self.assertEqual(code, 1)
        self.assertEqual(out, f"- {preflight.NO_URL}\n")
        self.assertIn("DISPATCH_SAZED_URL", out)
        self.assertIn("~/.config/ai-context/agent.env", out)

    def test_validate_lists_the_refusal_with_the_plans_own_problems(self):
        bad = {**PLAN, "tasks": [{"id": "api", "goal": "g", "owns": ["x"]}]}
        (self.tmp / "plan.json").write_text(json.dumps(bad))
        code, out, _ = self.cli("validate")
        self.assertEqual(code, 1)
        self.assertIn("DISPATCH_SAZED_URL is not set", out)
        self.assertIn("no done", out)

    def test_offline_lifts_the_refusal(self):
        code, out, _ = self.cli("validate", "--offline")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_go_refuses_without_the_sazed_url_and_starts_nothing(self):
        code, out, _ = self.cli("go", "--repo", str(self.repo))
        self.assertEqual((code, out), (1, f"refused: {preflight.NO_URL}\n"))
        self.assertFalse(git("branch", "--list", "integ/*", cwd=self.repo))
        self.assertFalse((self.tmp / "home" / "p1" / "integ").exists())

    def test_an_unreachable_sazed_warns_and_does_not_refuse(self):
        os.environ["DISPATCH_SAZED_URL"] = "http://127.0.0.1:1"
        code, _, err = self.cli("validate")
        self.assertEqual(code, 0)
        self.assertIn(
            "dispatch: Sazed at http://127.0.0.1:1 did not answer, so profiles came from the cache",
            err,
        )

    def test_an_unattended_validate_skips_the_hand_preflight(self):
        with (
            mock.patch.object(preflight, "check") as check,
            mock.patch.object(profiles, "load"),
            mock.patch.object(mcp, "load"),
        ):
            self.cli("validate", "--unattended")
        check.assert_not_called()


class Behind(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dispatch-behind-"))
        seed = _repo(self.tmp / "seed")
        _commit(seed, "a")
        self.remote = self.tmp / "remote.git"
        git("clone", "-q", "--bare", str(seed), str(self.remote), cwd=self.tmp)
        git("clone", "-q", str(self.remote), str(self.tmp / "here"), cwd=self.tmp)
        self.here = self.tmp / "here"
        other = self.tmp / "other"
        git("clone", "-q", str(self.remote), str(other), cwd=self.tmp)
        for args in (["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            git(*args, cwd=other)
        _commit(other, "b")
        _commit(other, "c")
        git("push", "-q", "origin", "main", cwd=other)

    def test_one_fetch_finds_how_far_behind_the_checkout_is(self):
        (warning,) = preflight.behind(self.here)
        self.assertIn(f"{self.here} is 2 commits behind origin/main", warning)

    def test_a_failed_fetch_warns_and_counts_from_what_git_knew(self):
        git("fetch", "-q", cwd=self.here)
        git("remote", "set-url", "origin", str(self.tmp / "gone.git"), cwd=self.here)
        fetch, count = preflight.behind(self.here)
        self.assertRegex(fetch, r"^could not fetch origin/main \(.+\), so the commit count is from")
        self.assertIn("2 commits behind origin/main", count)

    def test_an_up_to_date_checkout_or_none_at_all_says_nothing(self):
        git("pull", "-q", cwd=self.here)
        self.assertEqual(preflight.behind(self.here), [])
        self.assertEqual(preflight.behind(self.tmp), [])


class WindowsTools(unittest.TestCase):
    def test_tools_are_read_from_each_simple_command(self):
        self.assertEqual(preflight.tools(PLAN["check"]), ["cd", "pnpm", "pnpm", "tee"])
        self.assertEqual(preflight.tools("echo 'unclosed"), [])

    def test_a_windows_binary_under_wsl_is_named_with_its_path(self):
        plan = Plan(
            id="p",
            tasks=[Task(id="a", goal="g", done="d", check="poetry run pytest")],
            check=PLAN["check"],
        )
        paths = {"pnpm": "/mnt/c/Program Files/nodejs/pnpm", "poetry": "/usr/bin/poetry"}
        with (
            mock.patch.object(preflight.shutil, "which", side_effect=paths.get),
            mock.patch.object(preflight, "under_wsl", return_value=True),
            mock.patch.object(preflight, "behind", return_value=[]),
            mock.patch.dict("os.environ", {"DISPATCH_SAZED_URL": "http://s"}),
        ):
            refusals, warnings = preflight.check(plan, {}, False, "sazed")
        self.assertEqual(refusals, [])
        self.assertEqual(
            warnings,
            [
                "the check calls pnpm, which resolves to /mnt/c/Program Files/nodejs/pnpm, a "
                "Windows binary under WSL: install a Linux pnpm or put one first on PATH"
            ],
        )


class CheckTimeout(unittest.TestCase):
    def test_a_timed_out_check_reports_the_last_line_it_printed(self):
        line = f"{sys.executable} -c \"import time; print('install', flush=True); "
        code, out = run_code(line + "print('build', flush=True); time.sleep(10)\"", Path.cwd(), 1)
        self.assertEqual((code, out), (-1, "timed out after 1 s; its last line: build"))

    def test_a_silent_timed_out_check_says_so(self):
        code, out = run_code(f'{sys.executable} -c "import time; time.sleep(10)"', Path.cwd(), 1)
        self.assertEqual((code, out), (-1, "timed out after 1 s; it printed nothing"))


if __name__ == "__main__":
    unittest.main()
