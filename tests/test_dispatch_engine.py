"""Dispatch's engine end to end with the fake agent (plans/17 D3): lands clean, stops on red."""

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from sazed_worker.dispatch import integrate, preflight
from sazed_worker.dispatch.__main__ import main
from sazed_worker.dispatch.board import Board
from sazed_worker.dispatch.plan import Plan, Task
from sazed_worker.dispatch.run_agent import run_task
from sazed_worker.dispatch.workspace import Workspace, git
from tests import registry

FAKE = Path(__file__).resolve().parents[1] / "sazed_worker" / "dispatch" / "fake_agent.py"
CHECK = "sh check.sh"
RED_TEST = (
    "import unittest\n\n\nclass Red(unittest.TestCase):\n"
    "    def test_red(self):\n        self.fail()\n"
)
PASS_ALL = "import sys\\nsys.exit(0)\\n"


def _plan(**overrides) -> Plan:
    tasks = [
        Task(id="api", goal="build the api", done="api file", owns=["src/api/**"]),
        Task(id="ui", goal="build the ui", done="ui file", owns=["src/ui/**"], depends_on=["api"]),
        Task(id="docs", goal="write docs", done="docs file", owns=["docs/**"]),
    ]
    for t in tasks:
        if t.id in overrides:
            object.__setattr__(t, "overrides", overrides[t.id])
    return Plan(
        id="p1",
        tasks=tasks,
        check=CHECK,
        interfaces=["src/shared/types.txt"],
        interface_files={"src/shared/types.txt": "shared\n"},
    )


class Engine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dispatch-test-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.email", "t@t"],
            ["config", "user.name", "t"],
            ["config", "commit.gpgsign", "false"],
        ):
            git(*args, cwd=self.repo)
        (self.repo / "check.sh").write_text("! grep -rqs --include=*.txt FAIL .\n")
        (self.repo / "README.md").write_text("# repo\n")
        git("add", "check.sh", "README.md", cwd=self.repo)
        git("commit", "-q", "-m", "seed", cwd=self.repo)
        self.main_sha = git("rev-parse", "main", cwd=self.repo)
        self.env = {
            "DISPATCH_HOME": str(self.tmp / "home"),
            "DISPATCH_CLAUDE": f"{sys.executable} {FAKE}",
            "DISPATCH_AGY": f"{sys.executable} {FAKE}",
            "DISPATCH_FAKE_MODES": "{}",
        }
        self._old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        registry.install()
        registry.write_cache(self.tmp / "home")
        self.home = self.tmp / "home" / "p1"
        self.ws = Workspace(self.repo, "p1", self.home)
        self.board = Board(self.home)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def modes(self, **modes):
        os.environ["DISPATCH_FAKE_MODES"] = json.dumps(modes)

    def reason(self, task: str) -> str | None:
        return self.board.rows(task)[-1]["meta"].get("reason")

    def integ_files(self) -> set[str]:
        out = git("ls-tree", "-r", "--name-only", "integ/p1", cwd=self.repo)
        return set(out.splitlines())

    def test_three_tasks_with_a_dependency_land_clean_and_main_is_untouched(self):
        states = integrate.go(_plan(), self.ws, self.board, "main")
        self.assertEqual(states, {"api": "landed", "ui": "landed", "docs": "landed"})
        self.assertTrue(
            {"src/api/api.txt", "src/ui/ui.txt", "docs/docs.txt", "src/shared/types.txt"}
            <= self.integ_files()
        )
        self.assertEqual(git("rev-parse", "main", cwd=self.repo), self.main_sha)
        ui_base = git("log", "--format=%s", "integ/p1", cwd=self.repo).splitlines()
        self.assertLess(ui_base.index("ui: work"), ui_base.index("api: work"))

    def test_a_task_that_leaves_its_owns_fails_at_land_and_its_dependents_never_start(self):
        self.modes(api="outside")
        states = integrate.go(_plan(), self.ws, self.board, "main")
        self.assertEqual(states["api"], "failed")
        self.assertIn("left its owns: README.md", self.board.rows("api")[-1]["line"])
        self.assertEqual(self.reason("api"), "left_owns")
        self.assertEqual(states["ui"], "not started")
        self.assertNotIn("README.md strayed", (self.ws.integ_dir / "README.md").read_text())

    def test_a_failing_check_stops_landing_and_rolls_integ_back(self):
        self.modes(docs="failcheck")
        integrate.go(_plan(), self.ws, self.board, "main")
        self.assertEqual(self.board.state("docs"), "failed")
        self.assertIn("check failed", self.board.rows("docs")[-1]["line"])
        self.assertEqual(self.reason("docs"), "check_failed")
        self.assertNotIn("docs/docs.txt", self.integ_files())
        self.assertEqual(self.board.state("api"), "landed")

    def test_done_with_no_commits_is_a_failure(self):
        self.modes(docs="nocommit")
        integrate.go(_plan(), self.ws, self.board, "main")
        self.assertIn("made no commits", self.board.rows("docs")[-1]["line"])
        self.assertEqual(self.reason("docs"), "no_change")

    def test_a_failing_regen_is_its_own_reason(self):
        plan = _plan()
        object.__setattr__(plan, "regen", "false")
        integrate.go(plan, self.ws, self.board, "main")
        self.assertEqual(self.board.rows("api")[-1]["line"], "regen failed: ")
        self.assertEqual(self.reason("api"), "regen_failed")

    def test_a_rebase_conflict_is_a_conflict_row_with_its_reason(self):
        plan = _plan()
        integrate.init(plan, self.ws, self.board, "main")
        run_task(plan, plan.tasks[0], self.ws, self.board)
        (self.ws.integ_dir / "src" / "api").mkdir(parents=True)
        (self.ws.integ_dir / "src" / "api" / "api.txt").write_text("someone else\n")
        self.ws.commit_all("collide", ["src/api/api.txt"])
        row = integrate.land(plan, self.ws, self.board)[0]
        self.assertEqual(
            (row["state"], row["line"], row["meta"]["reason"]),
            ("conflict", "rebase onto integ/p1 conflicted", "conflict"),
        )

    def test_overlapping_paths_block_with_their_reason(self):
        wide = Task(id="wide", goal="g", done="d", owns=["src/**"])
        narrow = Task(id="narrow", goal="g", done="d", owns=["src/api/**"])
        plan = Plan(id="p1", tasks=[wide, narrow], check=CHECK)
        integrate.init(plan, self.ws, self.board, "main")
        self.board.write("wide", "running", "pretend")
        row = run_task(plan, narrow, self.ws, self.board)
        self.assertEqual(
            (row["state"], row["line"], row["meta"]["reason"]),
            ("blocked", "its paths overlap wide, which is running", "overlap"),
        )

    def test_flash_task_runs_with_agy_and_lands_clean(self):
        """Proves a task with the flash profile runs under agy, commits, and lands."""
        task = Task(
            id="api",
            goal="build api",
            done="api file",
            owns=["src/api/**"],
            profile="flash",
        )
        plan = Plan(id="p1", tasks=[task], check=CHECK)
        states = integrate.go(plan, self.ws, self.board, "main")
        self.assertEqual(states, {"api": "landed"})
        self.assertIn("src/api/api.txt", self.integ_files())
        wt_hooks = self.ws.task_dir("api") / ".agents" / "hooks.json"
        self.assertFalse(wt_hooks.exists())

    def test_a_waiting_task_carries_its_question_and_does_not_land(self):
        self.modes(docs="waiting")
        states = integrate.go(_plan(), self.ws, self.board, "main")
        self.assertEqual(states["docs"], "waiting")
        self.assertIn("shared type", self.board.rows("docs")[-1]["line"])

    def test_a_hung_agent_is_killed_at_its_timeout(self):
        self.modes(docs="hang")
        plan = _plan(docs={"timeout_s": 2})
        integrate.init(plan, self.ws, self.board, "main")
        row = run_task(plan, plan.tasks[2], self.ws, self.board)
        self.assertEqual(
            (row["state"], row["line"], row["meta"]["reason"]),
            ("timed_out", "timed out after 2 s", "timeout"),
        )

    def test_a_timed_out_task_is_treated_as_a_failed_one(self):
        """S3-3: its dependant is blocked as on a failed dependency, landing and go leave it,
        export refuses the plan, clean removes it, and the board prints it."""
        self.modes(api="hang")
        plan = _plan(api={"timeout_s": 2})
        states = integrate.go(plan, self.ws, self.board, "main")
        self.assertEqual(states, {"api": "timed_out", "ui": "not started", "docs": "landed"})
        row = run_task(plan, plan.tasks[1], self.ws, self.board)
        self.assertEqual(
            (row["state"], row["line"], row["meta"]["reason"]),
            ("blocked", "waiting on api to land", "dependency_failed"),
        )
        self.assertEqual(integrate.land(plan, self.ws, self.board), [])
        rows = len(self.board.rows("api"))
        again = integrate.go(plan, self.ws, self.board, "main")
        self.assertEqual((again["api"], len(self.board.rows("api"))), ("timed_out", rows))
        with self.assertRaisesRegex(integrate.IntegrateError, "api, ui"):
            integrate.export(plan, self.ws, self.board, "main", "t", "b")
        out = io.StringIO()
        plan_file = self.tmp / "plan.json"
        plan_file.write_text(json.dumps({"id": "p1", "check": CHECK, "tasks": [
            {"id": "api", "goal": "g", "done": "d", "owns": ["src/api/**"]}]}))
        with redirect_stdout(out):
            self.assertEqual(main(["board", str(plan_file), "--repo", str(self.repo)]), 0)
        self.assertRegex(out.getvalue(), r"api\s+timed_out timed out after 2 s")
        integrate.clean(plan, self.ws, self.board)
        self.assertEqual(self.board.rows("api")[-1]["state"], "cleaned")
        self.assertFalse(self.ws.task_dir("api").exists())

    def test_a_task_waits_for_its_dependency_to_land(self):
        plan = _plan()
        integrate.init(plan, self.ws, self.board, "main")
        row = run_task(plan, plan.tasks[1], self.ws, self.board)
        self.assertEqual((row["state"], row["line"]), ("blocked", "waiting on api to land"))
        self.assertEqual(row["meta"]["reason"], "dependency_pending")

    def test_export_pushes_integ_and_opens_one_draft_pr(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        git("remote", "add", "origin", str(remote), cwd=self.repo)
        plan = _plan()
        with self.assertRaises(integrate.IntegrateError):
            integrate.init(plan, self.ws, self.board, "main")
            integrate.export(plan, self.ws, self.board, "main", "t", "b")
        integrate.go(plan, self.ws, self.board, "main")
        os.environ["DISPATCH_GH"] = f"{sys.executable} -c \"print('https://pr/1')\""
        try:
            url = integrate.export(plan, self.ws, self.board, "main", "Plan p1", "body")
        finally:
            os.environ.pop("DISPATCH_GH")
        self.assertEqual(url, "https://pr/1")
        self.assertTrue(git("rev-parse", "--verify", "-q", "refs/heads/integ/p1", cwd=remote))
        self.assertFalse(
            git("rev-parse", "--verify", "-q", "refs/heads/main", cwd=remote, check=False)
        )

    def test_clean_removes_worktrees_and_refuses_while_running(self):
        plan = _plan()
        integrate.go(plan, self.ws, self.board, "main")
        self.board.write("docs", "running", "pretend")
        with self.assertRaises(integrate.IntegrateError):
            integrate.clean(plan, self.ws, self.board)
        self.board.write("docs", "done", "ok")
        integrate.clean(plan, self.ws, self.board)
        self.assertFalse(self.ws.task_dir("api").exists())
        self.assertEqual(self.board.rows("api")[-1]["state"], "cleaned")

    def _plan_with_check(self, check: str) -> Plan:
        plan = _plan()
        object.__setattr__(plan, "check", check)
        return plan

    def test_init_accepts_a_check_that_finds_no_tests(self):
        integrate.init(self._plan_with_check("exit 5"), self.ws, self.board, "main")
        self.assertIn("src/shared/types.txt", self.integ_files())

    def test_a_refused_init_leaves_no_integ_branch_or_worktree_and_can_retry(self):
        with self.assertRaises(integrate.IntegrateError):
            integrate.init(self._plan_with_check("exit 1"), self.ws, self.board, "main")
        self.assertFalse(self.ws.integ_exists())
        self.assertFalse(self.ws.integ_dir.exists())
        self.assertNotIn("integ", git("worktree", "list", cwd=self.repo))
        integrate.init(_plan(), self.ws, self.board, "main")
        self.assertIn("src/shared/types.txt", self.integ_files())

    def _land_api(self, task_check: str, workstream_check: str) -> tuple[dict, list[str]]:
        """Land api with its own check and a workstream check, both logging their run."""
        log = self.tmp / "checks.log"
        plan = _plan()
        object.__setattr__(plan, "check", f"echo workstream >> {log} && {workstream_check}")
        object.__setattr__(plan.tasks[0], "check", f"echo task >> {log} && {task_check}")
        integrate.init(plan, self.ws, self.board, "main")
        log.write_text("")
        run_task(plan, plan.tasks[0], self.ws, self.board)
        row = integrate.land(plan, self.ws, self.board)[0]
        return row, log.read_text().split()

    def test_a_task_check_runs_before_the_workstream_check_and_both_must_pass(self):
        row, ran = self._land_api("true", CHECK)
        self.assertEqual(ran, ["task", "workstream"])
        self.assertEqual(row["state"], "landed")

    def test_a_failing_task_check_fails_the_land_and_names_itself(self):
        row, ran = self._land_api("false", CHECK)
        self.assertEqual(ran, ["task"])
        self.assertEqual((row["state"], row["meta"]["reason"]), ("failed", "check_failed"))
        self.assertTrue(row["line"].startswith("task check failed after landing"), row["line"])
        self.assertNotIn("src/api/api.txt", self.integ_files())

    def test_a_failing_workstream_check_fails_the_land_though_the_task_check_passed(self):
        row, ran = self._land_api("true", "test ! -e src/api/api.txt")
        self.assertEqual(ran, ["task", "workstream"])
        self.assertEqual((row["state"], row["meta"]["reason"]), ("failed", "check_failed"))
        self.assertTrue(row["line"].startswith("workstream check failed after landing"))
        self.assertNotIn("src/api/api.txt", self.integ_files())

    def test_a_task_check_that_edits_a_tracked_file_fails_the_land_and_names_itself(self):
        row, ran = self._land_api("echo reformatted >> README.md", CHECK)
        self.assertEqual(ran, ["task"])
        self.assertEqual((row["state"], row["meta"]["reason"]), ("failed", "check_failed"))
        self.assertEqual(
            row["line"],
            "task check changed tracked files: README.md; "
            "a check must leave the tree as it found it",
        )
        self.assertNotIn("src/api/api.txt", self.integ_files())
        self.assertEqual((self.ws.integ_dir / "README.md").read_text(), "# repo\n")

    def test_a_changed_non_ascii_path_is_named_as_it_is(self):
        rel = "dir with space/ünï.txt"
        (self.repo / "dir with space").mkdir()
        (self.repo / rel).write_text("before\n")
        git("add", "--", rel, cwd=self.repo)
        git("commit", "-q", "-m", "non-ascii", cwd=self.repo)
        row, _ = self._land_api(f"echo after >> '{rel}'", CHECK)
        self.assertEqual(
            row["line"],
            f"task check changed tracked files: {rel}; a check must leave the tree as it found it",
        )

    def test_a_workstream_check_that_edits_a_tracked_file_at_init_is_refused_and_named(self):
        with self.assertRaises(integrate.IntegrateError) as caught:
            integrate.init(
                self._plan_with_check("echo x >> README.md"), self.ws, self.board, "main"
            )
        self.assertEqual(
            str(caught.exception),
            "workstream check changed tracked files: README.md; "
            "a check must leave the tree as it found it",
        )
        self.assertFalse(self.ws.integ_exists())

    def test_a_check_that_writes_only_untracked_files_lands(self):
        writes = "mkdir -p .cache && echo x > .cache/y && echo x > build.log"
        row, ran = self._land_api(writes, CHECK)
        self.assertEqual(ran, ["task", "workstream"])
        self.assertEqual(row["state"], "landed", row["line"])

    def _failing_config(self) -> dict:
        """Commit one failing test; return a config whose check runs it, exit 1."""
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / "tests" / "test_red.py").write_text(RED_TEST)
        git("add", "tests", cwd=self.repo)
        git("commit", "-q", "-m", "red test", cwd=self.repo)
        return {"check": f"{shlex.quote(sys.executable)} -m unittest discover -s tests -t ."}

    def test_a_plan_check_cannot_leave_an_untracked_file_that_passes_the_config_check(self):
        """The review's demo: a plan check writes an untracked unittest.py that shadows the
        stdlib and turns the config check's exit 1 into exit 0."""
        config = self._failing_config()
        plan = self._plan_with_check(f"printf '{PASS_ALL}' > unittest.py")
        integrate.init(plan, self.ws, self.board, "main")
        run_task(plan, plan.tasks[0], self.ws, self.board)
        row = integrate.land(plan, self.ws, self.board, config)[0]
        self.assertEqual((row["state"], row["meta"].get("reason")), ("failed", "check_failed"))
        self.assertTrue(row["line"].startswith("config check failed after landing"), row["line"])
        self.assertFalse((self.ws.integ_dir / "unittest.py").exists())

    def test_an_untracked_file_the_agent_left_cannot_pass_the_config_check(self):
        """The agent leaves unittest.py uncommitted in its worktree and in the integ worktree;
        the config check, the only check, still sees only the landed commit."""
        config = self._failing_config()
        plan = _plan()
        object.__setattr__(plan, "check", None)
        object.__setattr__(plan, "interface_files", {})
        integrate.init(plan, self.ws, self.board, "main")
        run_task(plan, plan.tasks[0], self.ws, self.board)
        for d in (self.ws.task_dir("api"), self.ws.integ_dir):
            (d / "unittest.py").write_text(PASS_ALL.replace("\\n", "\n"))
        row = integrate.land(plan, self.ws, self.board, config)[0]
        self.assertEqual((row["state"], row["meta"].get("reason")), ("failed", "check_failed"))
        self.assertTrue(row["line"].startswith("config check failed after landing"), row["line"])

    def test_an_earlier_check_at_init_cannot_pass_the_config_check(self):
        """At init, the plan check's untracked unittest.py is cleared before the config
        check runs on the interface files."""
        config = self._failing_config()
        plan = self._plan_with_check(f"printf '{PASS_ALL}' > unittest.py")
        with self.assertRaises(integrate.IntegrateError) as caught:
            integrate.init(plan, self.ws, self.board, "main", config)
        self.assertTrue(str(caught.exception).startswith("the config check fails"))

    def test_init_commits_the_interface_files_as_planned_whatever_a_check_wrote(self):
        """A check that overwrites an interface file never changes what init commits."""
        plan = self._plan_with_check("echo tampered > src/shared/types.txt")
        integrate.init(plan, self.ws, self.board, "main")
        self.assertEqual(
            git("show", "integ/p1:src/shared/types.txt", cwd=self.repo), "shared"
        )

    def test_a_task_check_with_no_workstream_check_still_lands(self):
        plan = _plan()
        object.__setattr__(plan, "check", None)
        object.__setattr__(plan, "interface_files", {})
        object.__setattr__(plan.tasks[0], "check", CHECK)
        integrate.init(plan, self.ws, self.board, "main")
        run_task(plan, plan.tasks[0], self.ws, self.board)
        self.assertEqual(integrate.land(plan, self.ws, self.board)[0]["state"], "landed")

    def test_clean_removes_the_integ_worktree_and_branch(self):
        plan = _plan()
        integrate.go(plan, self.ws, self.board, "main")
        integrate.clean(plan, self.ws, self.board)
        self.assertFalse(self.ws.integ_exists())
        self.assertFalse(self.ws.integ_dir.exists())
        self.assertNotIn("integ", git("worktree", "list", cwd=self.repo))

    def test_a_cleaned_plan_runs_again_from_scratch(self):
        plan = _plan()
        integrate.go(plan, self.ws, self.board, "main")
        integrate.clean(plan, self.ws, self.board)
        states = integrate.go(plan, self.ws, self.board, "main")
        self.assertEqual(states, {"api": "landed", "ui": "landed", "docs": "landed"})

    def test_the_cli_runs_a_plan_and_shows_the_board(self):
        plan_file = self.tmp / "plan.json"
        plan_file.write_text(
            json.dumps(
                {
                    "id": "p1",
                    "check": CHECK,
                    "tasks": [{"id": "api", "goal": "g", "done": "d", "owns": ["src/api/**"]}],
                }
            )
        )
        out = io.StringIO()
        go = ["go", str(plan_file), "--repo", str(self.repo), "--offline"]
        with redirect_stdout(out), mock.patch.object(preflight, "CHECKOUT", self.tmp):
            self.assertEqual(main(go), 0)
            self.assertEqual(main(["board", str(plan_file), "--repo", str(self.repo)]), 0)
        self.assertIn('"api": "landed"', out.getvalue())
        self.assertRegex(out.getvalue(), r"api\s+landed")


if __name__ == "__main__":
    unittest.main()
