"""The preflight: what validate and go say about this machine before a hand run starts."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from sazed_worker.dispatch import mcp, preflight, profiles
from sazed_worker.dispatch.__main__ import main
from sazed_worker.dispatch.mirror import Mirror
from sazed_worker.dispatch.plan import Plan, Task
from sazed_worker.dispatch.workspace import LAST_LINE_MAX, git, run_code
from tests import registry

FAKE = Path(__file__).resolve().parents[1] / "sazed_worker" / "dispatch" / "fake_agent.py"
PLAN = {
    "id": "p1",
    "check": "cd web && pnpm install && CI=1 pnpm test > out.txt; ./scripts/lint.sh | tee log",
    "tasks": [{"id": "api", "goal": "g", "done": "d", "owns": ["src/api/**"]}],
}


def _tmp(case: unittest.TestCase, prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    case.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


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


class Listener(BaseHTTPRequestHandler):
    seen: list[str] = []

    def _answer(self) -> None:
        Listener.seen.append(f"{self.command} {self.path}")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"[]")

    do_GET = do_POST = _answer

    def log_message(self, *args) -> None:
        pass


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp(self, "dispatch-preflight-")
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

    def test_a_blank_or_malformed_url_refuses_too(self):
        for url in ("   ", "\t"):
            with self.subTest(url=url):
                os.environ["DISPATCH_SAZED_URL"] = url
                self.assertEqual(self.cli("validate")[:2], (1, f"- {preflight.NO_URL}\n"))
        for url in ("not a url", "ftp://sazed", "http://"):
            with self.subTest(url=url):
                os.environ["DISPATCH_SAZED_URL"] = url
                code, out, _ = self.cli("validate")
                self.assertEqual(code, 1)
                self.assertIn(f"DISPATCH_SAZED_URL is {url!r}, not an http(s) URL", out)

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

    def test_go_offline_sends_nothing_to_sazed_even_with_the_url_set(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Listener.seen = []
        os.environ.update(
            {
                "DISPATCH_SAZED_URL": f"http://127.0.0.1:{server.server_port}",
                "DISPATCH_CLAUDE": f"{sys.executable} {FAKE}",
                "DISPATCH_FAKE_MODES": "{}",
            }
        )
        (self.tmp / "plan.json").write_text(json.dumps({**PLAN, "check": "true"}))
        code, out, _ = self.cli("go", "--repo", str(self.repo), "--offline")
        self.assertEqual(code, 0)
        self.assertIn('"api": "landed"', out)
        self.assertEqual(Listener.seen, [])
        rows = (self.tmp / "home" / "p1" / "board" / "api.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[-1])["state"], "landed")

    def test_go_offline_with_no_cache_says_it_is_offline(self):
        (self.tmp / "home" / "profiles.json").unlink()
        os.environ["DISPATCH_SAZED_URL"] = "http://127.0.0.1:1"
        code, out, _ = self.cli("go", "--repo", str(self.repo), "--offline")
        self.assertEqual(code, 1)
        self.assertIn("no agent profiles: this run is --offline and there is no cache at", out)
        self.assertIn("Run validate once without --offline", out)
        self.assertNotIn("is not set", out)

    def test_a_padded_url_is_stripped_once_for_every_reader(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Listener.seen = []
        url = f"http://127.0.0.1:{server.server_port}"
        os.environ["DISPATCH_SAZED_URL"] = f"  {url} \n"
        code, _, _ = self.cli("validate")
        self.assertEqual(code, 0)
        self.assertIn("GET /agents/profiles", Listener.seen)
        self.assertEqual(Mirror.from_env("p1").base, url)

    def test_an_unreachable_sazed_warns_and_does_not_refuse(self):
        os.environ["DISPATCH_SAZED_URL"] = "http://127.0.0.1:1"
        code, _, err = self.cli("validate")
        self.assertEqual(code, 0)
        self.assertIn(
            "dispatch: Sazed at http://127.0.0.1:1 did not answer the profiles request, so "
            "profiles came from the cache; rows stay in the local board for sync",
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
        self.tmp = _tmp(self, "dispatch-behind-")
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
        self.assertRegex(fetch, r"^could not fetch origin/main \([^\n]+\), so the commit count")
        self.assertIn("2 commits behind origin/main", count)

    def test_an_up_to_date_checkout_or_none_at_all_says_nothing(self):
        git("pull", "-q", cwd=self.here)
        self.assertEqual(preflight.behind(self.here), [])
        self.assertEqual(preflight.behind(self.tmp), [])

    def test_the_fetch_never_prompts_and_runs_ssh_in_batch_mode(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        record = self.tmp / "ssh-args"
        ssh = bin_dir / "ssh"
        ssh.write_text(f'#!/bin/sh\necho "$GIT_TERMINAL_PROMPT $*" > "{record}"\nexit 1\n')
        ssh.chmod(0o755)
        git("remote", "set-url", "origin", "ssh://git@example.invalid/x.git", cwd=self.here)
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_SSH_COMMAND", "GIT_SSH")}
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertIn("could not fetch origin/main", preflight.behind(self.here)[0])
        self.assertTrue(record.read_text().startswith("0 -o BatchMode=yes "))

    def test_a_hung_transport_is_killed_with_its_session_at_the_cap(self):
        sleep = "sleep 41.7"
        git("remote", "set-url", "origin", "ssh://git@example.invalid/x.git", cwd=self.here)
        started = time.monotonic()
        with (
            mock.patch.object(preflight, "FETCH_TIMEOUT_S", 1),
            mock.patch.dict("os.environ", {"GIT_SSH_COMMAND": f"{sleep} #"}),
        ):
            warnings = preflight.behind(self.here)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("could not fetch origin/main (no answer in 1 s)", warnings[0])
        left = subprocess.run(["pgrep", "-f", sleep], capture_output=True, text=True)
        self.assertEqual(left.stdout, "")


class CheckTools(unittest.TestCase):
    def test_tools_are_read_from_each_simple_command(self):
        cases = {
            PLAN["check"]: ["cd", "pnpm", "pnpm", "tee"],
            "env FOO=1 pnpm i": ["pnpm"],
            "timeout 60 pnpm test": ["pnpm"],
            "timeout -s KILL 60 pnpm test": ["pnpm"],
            "env -u X pnpm test": ["pnpm"],
            "nice -n 10 pnpm test": ["pnpm"],
            "! pnpm test": ["pnpm"],
            "[ ! -f x ] || make": ["[", "make"],
            "pnpm i\npytest -q": ["pnpm", "pytest"],
            "pnpm i \\\n  --frozen; make": ["pnpm", "make"],
            "/mnt/c/npm/pnpm i": ["/mnt/c/npm/pnpm"],
            "bash -c 'pnpm i'": ["bash"],
            "echo 'unclosed": [],
        }
        for command, names in cases.items():
            with self.subTest(command=command):
                self.assertEqual(preflight.tools(command), names)

    def test_a_missing_tool_or_a_windows_one_under_wsl_is_named(self):
        plan = Plan(
            id="p",
            tasks=[Task(id="a", goal="g", done="d", check="cd x && poetry run pytest")],
            check="pnpm test && pytest",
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
                "Windows binary under WSL: install a Linux pnpm or put one first on PATH",
                "the check calls pytest, which is not on PATH here",
            ],
        )

    def test_under_wsl_reads_the_kernel_release(self):
        for release, wsl in (("5.15.153.1-microsoft-standard-WSL2", True), ("6.8.0-45", False)):
            with (
                self.subTest(release=release),
                mock.patch.object(
                    preflight.platform, "uname", return_value=mock.Mock(release=release)
                ),
            ):
                self.assertEqual(preflight.under_wsl(), wsl)


class NoWeb(unittest.TestCase):
    """A Claude task whose capability expects the web is warned about, never refused."""

    def setUp(self):
        rows = [
            *registry.ROWS,
            registry._row("dig", "research", "haiku", "high", 0.5, 600),
            registry._row("look", "browse", "haiku", "high", 0.5, 600),
            registry._row("dig_agy", "research", "gemini", "high", 0.5, 600, engine="agy"),
            registry._row("dig_mcp", "research", "haiku", "high", 0.5, 600)
            | {"mcp": {"context7": ["query-docs"]}},
        ]
        patcher = mock.patch.object(profiles, "_active", (profiles._table(rows), "sazed"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_research_and_browse_on_claude_warn_and_nothing_else_does(self):
        tasks = [
            Task(id=name, goal="g", done="d", profile=name)
            for name in ("dig", "look", "dig_agy", "dig_mcp", "sweep")
        ]
        plan = Plan(id="p", tasks=tasks, check="true")
        self.assertEqual(
            preflight.no_web(plan, {}),
            [
                "task dig has capability research on claude, which gets no web tools: grant an "
                "MCP search or browser tool, or run it on agy",
                "task look has capability browse on claude, which gets no web tools: grant an "
                "MCP search or browser tool, or run it on agy",
            ],
        )
        with (
            mock.patch.object(preflight, "behind", return_value=[]),
            mock.patch.dict("os.environ", {"DISPATCH_SAZED_URL": "http://s"}),
        ):
            refusals, warnings = preflight.check(plan, {}, False, "sazed")
        self.assertEqual(refusals, [])
        self.assertEqual(len([w for w in warnings if "gets no web tools" in w]), 2)


class CheckTimeout(unittest.TestCase):
    def timed_out(self, script: str) -> str:
        code, out = run_code(
            f'{sys.executable} -c "{script}; import time; time.sleep(10)"', Path.cwd(), 1
        )
        self.assertEqual(code, -1)
        return out

    def test_a_timed_out_check_reports_the_last_line_it_printed(self):
        out = self.timed_out("print('install', flush=True); print('build', flush=True)")
        self.assertEqual(out, "timed out after 1 s; its last line: build")

    def test_the_last_line_can_come_from_stderr(self):
        out = self.timed_out("import sys; sys.stderr.write('tests\\n'); sys.stderr.flush()")
        self.assertEqual(out, "timed out after 1 s; its last line: tests")

    def test_the_last_line_is_capped_and_loses_its_terminal_escapes(self):
        long = self.timed_out("print('x' * 300, flush=True)")
        self.assertEqual(long, f"timed out after 1 s; its last line: {'x' * LAST_LINE_MAX}")
        title = self.timed_out(r"print('\x1b]0;evil\x07ok \x1b[31mred\x1b[0m', flush=True)")
        self.assertEqual(title, "timed out after 1 s; its last line: ok red")

    def test_a_silent_timed_out_check_says_so(self):
        self.assertEqual(self.timed_out("pass"), "timed out after 1 s; it printed nothing")


if __name__ == "__main__":
    unittest.main()
