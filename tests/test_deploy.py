"""deploy.sh ships the whole package, refuses without SAZED_URL and undoes a deploy that fails.

ssh, pct, systemctl and sleep are stand-ins; the remote script runs for real on temporary paths.
"""

import fcntl
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_TOOLS = {"sazed_worker/dispatch/fake_agent.py", "sazed_worker/dispatch/probe.py"}
SSH = """#!/bin/sh
echo "$*" >> "$FAKE/calls"
case "$*" in
  *SAZED_URL*) exit "$SAZED_URL_STATUS";;
  *) cat > "$FAKE/sent.tar"
     for remote; do :; done
     sh -c "$remote" < "$FAKE/sent.tar";;
esac
"""
PCT = """#!/bin/sh
shift 3
exec "$@"
"""
SLEEP = """#!/bin/sh
echo "sleep $1" >> "$FAKE/systemctl"
"""
# A worker or unit that says BROKEN never stays up; `fail_after` lets it answer that often first.
SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$FAKE/systemctl"
broken() { grep -qs "$1" "$FAKE/opt/sazed-worker/worker.py" "$FAKE/units/sazed-worker.service"; }
case "$1" in
  restart) if broken BAD_UNIT; then exit 1; fi;;
  is-active)
    if broken BROKEN; then
      left=$(cat "$FAKE/fail_after" 2>/dev/null || echo 0)
      [ "$left" -gt 0 ] || exit 3
      echo $((left - 1)) > "$FAKE/fail_after"
    fi;;
esac
"""


class Deploy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deploy-"))
        self.tree = self.tmp / "tree"
        shutil.copytree(
            ROOT, self.tree,
            ignore=shutil.ignore_patterns(".git", ".deploy.env", "__pycache__", "node_modules"),
        )  # fmt: skip
        script = self.tree / "deploy.sh"
        self.app = self.tmp / "opt" / "sazed-worker"
        self.unit = self.tmp / "units" / "sazed-worker.service"
        self.previous = self.app.with_name("sazed-worker.previous")
        self.app.parent.mkdir()
        self.unit.parent.mkdir()
        text = script.read_text()
        paths = {"/opt/sazed-worker": self.app, "/etc/systemd/system": self.unit.parent}
        for real, ours in paths.items():
            self.assertIn(real, text)
            text = text.replace(real, str(ours))
        script.write_text(text)
        cache = self.tree / "sazed_worker" / "dispatch" / "__pycache__"
        cache.mkdir()
        (cache / "stale.py").write_text("")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        nothing = "#!/bin/sh\nexit 0\n"
        for name, text in (
            ("ssh", SSH), ("pct", PCT), ("systemctl", SYSTEMCTL),
            ("python", nothing), ("sleep", SLEEP), ("journalctl", "#!/bin/sh\necho the log\n"),
        ):  # fmt: skip
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)

    def deploy(self, sazed_url_status: int) -> subprocess.CompletedProcess:
        env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE": str(self.tmp),
            "SAZED_URL_STATUS": str(sazed_url_status),
            "PROXMOX_SSH": "root@proxmox.test",
            "HOME": str(self.tmp),
        }
        return subprocess.run(["bash", str(self.tree / "deploy.sh")], env=env,
                              capture_output=True, text=True)  # fmt: skip

    def test_it_ships_every_module_the_entry_point_and_the_unit_and_nothing_else(self):
        out = self.deploy(0)
        self.assertEqual(out.returncode, 0, out.stderr)
        with tarfile.open(self.tmp / "sent.tar") as tar:
            sent = sorted(tar.getnames())
        package = {p.relative_to(ROOT).as_posix() for p in (ROOT / "sazed_worker").rglob("*.py")}
        self.assertIn("sazed_worker/dispatch/job.py", package)
        shipped = package - DEV_TOOLS | {"worker.py", "sazed-worker.service"}
        self.assertEqual(sent, sorted(shipped))

    def test_the_fake_agent_and_the_probe_stay_behind(self):
        self.deploy(0)
        with tarfile.open(self.tmp / "sent.tar") as tar:
            sent = set(tar.getnames())
        self.assertTrue(all((ROOT / p).is_file() for p in DEV_TOOLS))
        self.assertFalse(DEV_TOOLS & sent)

    def test_it_refuses_without_sazed_url_before_it_copies_anything(self):
        out = self.deploy(1)
        self.assertEqual(out.returncode, 1)
        self.assertIn("refused: SAZED_URL is not set", out.stderr)
        self.assertFalse((self.tmp / "sent.tar").exists())

    def test_the_remote_makes_the_package_readable_by_the_agent(self):
        self.deploy(0)
        remote = (self.tmp / "calls").read_text()
        for line in ("-type d -exec chmod 755 {} +", "-type f -exec chmod 644 {} +"):
            self.assertIn(line, remote)

    def install(self, version: str) -> None:
        """What an earlier deploy left on the box."""
        (self.app / "sazed_worker").mkdir(parents=True)
        (self.app / "worker.py").write_text(f"# {version}\n")
        (self.app / "sazed_worker" / "gone.py").write_text(f"# {version}\n")
        self.unit.write_text(f"# {version}\n")

    def assert_old_version_runs(self, out: subprocess.CompletedProcess) -> None:
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("previous version is back and running", out.stderr)
        self.assertEqual((self.app / "worker.py").read_text(), "# old\n")
        self.assertEqual(self.unit.read_text(), "# old\n")
        self.assertEqual([p.name for p in (self.app / "sazed_worker").iterdir()], ["gone.py"])
        calls = (self.tmp / "systemctl").read_text().splitlines()
        last_restart = len(calls) - 1 - calls[::-1].index("restart sazed-worker")
        self.assertEqual(calls[last_restart - 1], "daemon-reload")
        self.assertIn("is-active --quiet sazed-worker", calls[last_restart:])

    def test_a_good_deploy_replaces_the_old_version(self):
        self.install("old")
        (self.app / "kept.txt").write_text("not ours")
        out = self.deploy(0)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.app / "worker.py").read_text(), (ROOT / "worker.py").read_text())
        self.assertFalse((self.app / "sazed_worker" / "gone.py").exists())
        self.assertTrue((self.app / "sazed_worker" / "main.py").is_file())
        self.assertIn("ExecStart=", self.unit.read_text())
        self.assertTrue((self.app / "kept.txt").exists())
        calls = (self.tmp / "systemctl").read_text().splitlines()
        self.assertEqual(calls.count("restart sazed-worker"), 1)
        checks = calls[calls.index("restart sazed-worker") + 1 :]
        self.assertEqual(checks, ["sleep 3", "is-active --quiet sazed-worker"] * 5)
        self.assertEqual((self.previous / "worker.py").read_text(), "# old\n")
        self.assertEqual((self.previous / "sazed-worker.service").read_text(), "# old\n")
        self.assertTrue((self.previous / "sazed_worker" / "gone.py").is_file())

    def test_a_log_that_cannot_be_read_does_not_undo_a_good_deploy(self):
        self.install("old")
        (self.bin / "journalctl").write_text("#!/bin/sh\nexit 1\n")
        out = self.deploy(0)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.app / "worker.py").read_text(), (ROOT / "worker.py").read_text())

    def test_a_worker_that_does_not_start_puts_the_old_version_back(self):
        self.install("old")
        (self.tree / "worker.py").write_text("# BROKEN\n")
        self.assert_old_version_runs(self.deploy(0))

    def test_a_worker_that_dies_a_few_seconds_in_puts_the_old_version_back(self):
        self.install("old")
        (self.tree / "worker.py").write_text("# BROKEN\n")
        (self.tmp / "fail_after").write_text("2")
        self.assert_old_version_runs(self.deploy(0))

    def test_a_dropped_connection_still_puts_the_old_version_back(self):
        self.install("old")
        (self.tree / "worker.py").write_text("# BROKEN\n")
        ssh = self.bin / "ssh"
        run = 'sh -c "$remote" < "$FAKE/sent.tar"'
        ssh.write_text(ssh.read_text().replace(run, run + " 2>&1 | :"))
        self.deploy(0)
        self.assertEqual((self.app / "worker.py").read_text(), "# old\n")
        self.assertEqual(self.unit.read_text(), "# old\n")
        calls = (self.tmp / "systemctl").read_text().splitlines()
        self.assertEqual(calls.count("restart sazed-worker"), 2)

    def test_a_broken_version_never_replaces_the_last_one_that_ran(self):
        self.install("good")
        self.app.rename(self.previous)
        self.unit.rename(self.previous / self.unit.name)
        self.install("BROKEN")
        (self.tree / "worker.py").write_text("# BROKEN\n")
        out = self.deploy(0)
        self.assertIn("previous version is back and running", out.stderr)
        self.assertEqual((self.app / "worker.py").read_text(), "# good\n")

    def test_only_root_can_open_the_lock(self):
        self.deploy(0)
        mode = self.app.with_name("sazed-worker.lock").stat().st_mode
        self.assertEqual(mode & 0o777, 0o600)

    def test_a_second_deploy_at_the_same_time_is_refused(self):
        self.install("old")
        with open(self.app.with_name("sazed-worker.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = self.deploy(0)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("another deploy is running", out.stderr)
        self.assertEqual((self.app / "worker.py").read_text(), "# old\n")

    def test_a_unit_systemd_refuses_puts_the_old_version_back(self):
        self.install("old")
        (self.tree / "sazed-worker.service").write_text("# BAD_UNIT\n")
        self.assert_old_version_runs(self.deploy(0))

    def test_a_failed_first_deploy_says_there_is_nothing_to_put_back(self):
        (self.tree / "worker.py").write_text("# BROKEN\n")
        out = self.deploy(0)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no previous version to put back", out.stderr)

    def test_an_old_version_that_no_longer_starts_is_reported(self):
        self.install("BROKEN")
        (self.tree / "worker.py").write_text("# BROKEN\n")
        out = self.deploy(0)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("previous version is back but does not stay up", out.stderr)

    def test_a_copy_that_breaks_off_leaves_the_running_version_alone(self):
        self.install("old")
        ssh = self.bin / "ssh"
        part = 'head -c 20000 > "$FAKE/sent.tar"; cat > /dev/null'
        ssh.write_text(ssh.read_text().replace('cat > "$FAKE/sent.tar"', part))
        out = self.deploy(0)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual((self.app / "worker.py").read_text(), "# old\n")
        self.assertTrue((self.app / "sazed_worker" / "gone.py").exists())
        self.assertFalse((self.tmp / "systemctl").exists())


if __name__ == "__main__":
    unittest.main()
