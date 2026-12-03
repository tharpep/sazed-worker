"""Dispatch plans (plans/17 D2): validate refuses each bad shape in code, before any agent runs."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from sazed_worker.dispatch import plan as plans
from sazed_worker.dispatch import preflight
from sazed_worker.dispatch.__main__ import main
from sazed_worker.dispatch.plan import Plan, Task, could_overlap, resolve, validate
from tests import registry


def setUpModule():
    registry.install()


def _task(tid, owns=("src/x/**",), deps=(), **kw):
    base = {"goal": f"do {tid}", "done": "tests pass", "check": "make check"}
    return Task(id=tid, owns=list(owns), depends_on=list(deps), **(base | kw))


def _plan(*tasks, **kw):
    return Plan(id="p1", tasks=list(tasks), **kw)


THREE = _plan(
    _task("api", owns=["src/api/**"]),
    _task("ui", owns=["src/ui/**"], deps=["api"]),
    _task("docs", owns=["docs/**"]),
    interfaces=["src/shared/types.py"],
)


class Validate(unittest.TestCase):
    def test_the_acceptance_shape_is_valid(self):
        self.assertEqual(validate(THREE), [])

    def assert_refused(self, plan, fragment, config=None):
        problems = validate(plan, config)
        self.assertTrue(any(fragment in p for p in problems), problems)

    def test_parallel_tasks_cannot_share_files(self):
        self.assert_refused(
            _plan(_task("a", owns=["src/**"]), _task("b", owns=["src/app.py"])),
            "can run together but both own",
        )

    def test_ordered_tasks_may_share_files(self):
        plan = _plan(_task("a", owns=["src/app.py"]), _task("b", owns=["src/app.py"], deps=["a"]))
        self.assertEqual(validate(plan), [])

    def test_ordering_is_transitive(self):
        plan = _plan(
            _task("a", owns=["x.py"]),
            _task("b", owns=["y.py"], deps=["a"]),
            _task("c", owns=["x.py"], deps=["b"]),
        )
        self.assertEqual(validate(plan), [])

    def test_cycles_are_refused(self):
        self.assert_refused(
            _plan(_task("a", deps=["b"]), _task("b", owns=["y/**"], deps=["a"])), "dependency cycle"
        )

    def test_unknown_dependencies_are_refused(self):
        self.assert_refused(_plan(_task("a", deps=["ghost"])), "unknown tasks: ghost")

    def test_duplicate_ids_are_refused(self):
        self.assert_refused(_plan(_task("a"), _task("a", owns=["y/**"])), "duplicate task ids")

    def test_a_code_task_needs_a_check(self):
        self.assert_refused(_plan(_task("a", check=None)), "no check")
        self.assertEqual(validate(_plan(_task("a", check=None), check="make check")), [])

    def test_a_task_needs_done(self):
        self.assert_refused(_plan(_task("a", done="  ")), "no done")

    def test_a_code_task_must_own_something(self):
        self.assert_refused(_plan(_task("a", owns=[])), "owns nothing")

    def test_read_only_tasks_own_nothing_and_need_no_check(self):
        self.assertEqual(validate(_plan(_task("v", owns=[], check=None, profile="verify"))), [])
        self.assert_refused(_plan(_task("v", profile="verify")), "read-only")

    def test_interfaces_are_never_owned(self):
        plan = _plan(_task("a", owns=["src/shared/**"]), interfaces=["src/shared/types.py"])
        self.assert_refused(plan, "shared interface files")

    def test_unknown_profiles_are_refused(self):
        self.assert_refused(_plan(_task("a", profile="wizard")), "unknown profile")

    def test_an_empty_plan_is_refused(self):
        self.assert_refused(_plan(), "no tasks")


class Overlap(unittest.TestCase):
    def test_globs_that_share_paths(self):
        for a, b in [
            ("src/**", "src/app.py"),
            ("src/*.py", "src/app.py"),
            ("a/b.py", "a/b.py"),
            ("src/**/test_*.py", "src/x/test_a.py"),
            ("src/*", "src/*.py"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertTrue(could_overlap(a, b))

    def test_globs_that_cannot(self):
        for a, b in [
            ("src/**", "tests/**"),
            ("src/*.py", "src/sub/a.py"),
            ("a.py", "b.py"),
            ("src/api/**", "src/ui/**"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertFalse(could_overlap(a, b))


class Resolve(unittest.TestCase):
    def test_order_is_defaults_profile_config_task(self):
        config = {"defaults": {"budget_usd": 1.0}, "profiles": {"verify": {"timeout_s": 60}}}
        task = _task("v", profile="verify", owns=[], overrides={"effort": "max"})
        got = resolve(task, config)
        self.assertEqual(
            (got["model"], got["budget_usd"], got["timeout_s"], got["effort"]),
            ("haiku", 0.5, 60, "max"),
        )

    def test_a_config_profile_can_be_new(self):
        got = resolve(_task("a", profile="cheap"), {"profiles": {"cheap": {"model": "haiku"}}})
        self.assertEqual(got["model"], "haiku")

    def test_a_missing_resource_is_refused(self):
        with self.assertRaises(plans.PlanError):
            resolve(_task("a"), {"profiles": {"implement": {"model": ""}}})

    def test_no_effort_or_budget_is_allowed(self):
        config = {"profiles": {"implement": {"effort": None, "budget_usd": None}}}
        got = resolve(_task("a"), config)
        self.assertEqual((got["effort"], got["budget_usd"], got["timeout_s"]), (None, None, 1200))


class Cli(unittest.TestCase):
    def _run(self, data, config=None):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "plan.json").write_text(json.dumps(data))
        argv = ["validate", str(tmp / "plan.json"), "--offline"]
        if config:
            (tmp / "ws.toml").write_text(config)
            argv += ["--config", str(tmp / "ws.toml")]
        registry.write_cache(tmp / "home")
        out = io.StringIO()
        env = {"DISPATCH_HOME": str(tmp / "home"), "DISPATCH_SAZED_URL": ""}
        with (
            redirect_stdout(out),
            mock.patch.dict("os.environ", env),
            mock.patch.object(preflight, "CHECKOUT", tmp),
        ):
            code = main(argv)
        return code, out.getvalue()

    def test_a_good_plan_prints_each_tasks_settings(self):
        code, out = self._run(
            {
                "id": "p",
                "check": "make check",
                "tasks": [
                    {"id": "a", "goal": "g", "done": "d", "owns": ["src/**"], "effort": "high"}
                ],
            }
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["tasks"]["a"]["effort"], "high")

    def test_a_bad_plan_lists_its_problems(self):
        code, out = self._run({"id": "p", "tasks": [{"id": "a", "goal": "g", "owns": ["x"]}]})
        self.assertEqual(code, 1)
        self.assertIn("no done", out)
        self.assertIn("no check", out)

    def test_board_runs_with_neither_sazed_nor_a_cache(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "plan.json").write_text(json.dumps({"id": "p", "tasks": [{"id": "a", "goal": "g"}]}))
        out = io.StringIO()
        env = {"DISPATCH_HOME": str(tmp / "home"), "DISPATCH_SAZED_URL": ""}
        with redirect_stdout(out), mock.patch.dict("os.environ", env):
            code = main(["board", str(tmp / "plan.json"), "--repo", str(tmp)])
        self.assertEqual(code, 0)
        self.assertIn("not started", out.getvalue())

    def test_a_workstream_config_supplies_the_check(self):
        code, _ = self._run(
            {"id": "p", "tasks": [{"id": "a", "goal": "g", "done": "d", "owns": ["x"]}]},
            'check = "make check"\n',
        )
        self.assertEqual(code, 0)


class ChecksFor(unittest.TestCase):
    """The plan's and the task's checks add to the configured check and never replace it."""

    def test_a_task_check_runs_first_and_the_workstream_check_still_runs(self):
        plan = _plan(_task("a", check="ruff check ."), check="sh check.sh")
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {}),
            [("task check", "ruff check ."), ("workstream check", "sh check.sh")],
        )

    def test_the_config_check_runs_after_the_plan_check(self):
        plan = _plan(_task("a", check="ruff check ."), check="sh check.sh")
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {"check": "make all"}),
            [
                ("task check", "ruff check ."),
                ("workstream check", "sh check.sh"),
                ("config check", "make all"),
            ],
        )

    def test_the_config_check_runs_as_the_config_check_when_the_plan_has_none(self):
        plan = _plan(_task("a", check="ruff check ."))
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {"check": "make all"}),
            [("task check", "ruff check ."), ("config check", "make all")],
        )

    def test_a_plan_check_equal_to_the_config_check_runs_once_as_the_config_check(self):
        plan = _plan(_task("a", check="ruff check ."), check="make all")
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {"check": "make all"}),
            [("task check", "ruff check ."), ("config check", "make all")],
        )

    def test_a_task_check_equal_to_the_config_check_runs_once_as_the_config_check(self):
        plan = _plan(_task("a", check="make all"), check="sh check.sh")
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {"check": "make all"}),
            [("workstream check", "sh check.sh"), ("config check", "make all")],
        )

    def test_no_config_check_leaves_the_plan_check_alone(self):
        plan = _plan(_task("a", check=None), check="sh check.sh")
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {}), [("workstream check", "sh check.sh")]
        )
        self.assertEqual(
            plans.checks_for(plan, plan.tasks[0], {"check": ""}),
            [("workstream check", "sh check.sh")],
        )

    def test_a_task_check_with_no_workstream_check_runs_alone(self):
        plan = _plan(_task("a", check="ruff check ."))
        found = plans.checks_for(plan, plan.tasks[0], {})
        self.assertEqual(found, [("task check", "ruff check .")])
        self.assertEqual(validate(plan), [])

    def test_a_task_check_equal_to_the_workstream_check_runs_once_as_the_workstream_check(self):
        plan = _plan(_task("a", check="sh check.sh"), check="sh check.sh")
        found = plans.checks_for(plan, plan.tasks[0], {})
        self.assertEqual(found, [("workstream check", "sh check.sh")])

    def test_no_task_means_the_workstream_check_alone(self):
        plan = _plan(_task("a", check="ruff check ."), check="sh check.sh")
        self.assertEqual(plans.checks_for(plan, None, {}), [("workstream check", "sh check.sh")])

    def test_no_task_means_the_plan_check_then_the_config_check(self):
        plan = _plan(_task("a", check="ruff check ."), check="sh check.sh")
        self.assertEqual(
            plans.checks_for(plan, None, {"check": "make all"}),
            [("workstream check", "sh check.sh"), ("config check", "make all")],
        )

    def test_preflight_reads_the_tools_of_every_check_that_runs_and_no_other(self):
        plan = _plan(_task("a", check="ruff check ."), _task("b", check=None), check="sh check.sh")
        self.assertEqual(
            preflight.checks(plan, {"check": "make all"}),
            ["sh check.sh", "make all", "ruff check ."],
        )


if __name__ == "__main__":
    unittest.main()
