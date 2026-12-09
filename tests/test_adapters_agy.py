import getpass
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("SAZED_AGENT_USER", getpass.getuser())

from sazed_worker.adapters import agy
from sazed_worker.adapters.contract import PermissionDenied, ToolCall
from sazed_worker.run import JobEvents, Run

ROOT = Path(__file__).resolve().parents[1]
STREAMS = Path(__file__).parent / "fixtures" / "agy"
FAKE_AGENT = ROOT / "sazed_worker" / "dispatch" / "fake_agent.py"


def stream(name: str) -> list[dict]:
    """A captured agy 1.5.27 stream-json run, one event per line."""
    lines = (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def replay(events: list[dict]) -> tuple[Run, list]:
    """The run and the normalized events the adapter emitted while reading these events."""
    run = Run(JobEvents("j1"))
    emitted: list = []
    with mock.patch.object(run, "emit", side_effect=emitted.append):
        for event in events:
            agy.handle_event(run, event)
    return run, emitted


def tool_of(event: ToolCall | PermissionDenied) -> str:
    return event.name if isinstance(event, ToolCall) else event.tool


class AgyAdapter(unittest.TestCase):
    def test_handle_event_counts_regular_tool(self):
        run = Run(JobEvents("j1"))
        event = {
            "step_update": {
                "step_type": "tool",
                "state": "DONE",
                "tool_name": "read_file",
            }
        }
        agy.handle_event(run, event)
        self.assertEqual(run.tool_calls, 1)
        self.assertEqual(run.tools_used, ["read_file"])

    def test_handle_event_extracts_inner_mcp_tool_name(self):
        run = Run(JobEvents("j1"))
        event = {
            "step_update": {
                "step_type": "tool",
                "state": "DONE",
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "name": "call_mcp_tool",
                    "parameters": {
                        "Arguments": {},
                        "ServerName": "api-gateway",
                        "ToolName": "homelab_overview",
                    },
                },
            }
        }
        agy.handle_event(run, event)
        self.assertEqual(run.tool_calls, 1)
        self.assertEqual(run.tools_used, ["homelab_overview"])

    def test_handle_event_records_result_and_session(self):
        run = Run(JobEvents("j1"))
        event = {
            "event": "result",
            "result": {
                "conversation_id": "sess-123",
                "status": "SUCCESS",
                "response": "Done.",
                "duration_seconds": 1.2,
            },
        }
        agy.handle_event(run, event)
        self.assertEqual(run.session_id, "sess-123")
        self.assertIsNotNone(run.result)
        self.assertTrue(run.result["ok"])
        self.assertEqual(run.result["response"], "Done.")


class AgyDeniedRun(unittest.TestCase):
    """Card aec35f3e, points 1 to 3, read from a run agy 1.5.27 ended on a refused command."""

    def test_a_denied_tool_step_is_emitted_as_a_failure_or_denial(self):
        steps = [e for e in stream("denied") if e["event"] != "result"]
        _, emitted = replay(steps)
        about_it = [e for e in emitted if tool_of(e) == "run_command"]
        self.assertTrue(about_it, "the ERROR step for run_command emitted nothing")
        for event in about_it:
            self.assertEqual(event.id, "2")
            if isinstance(event, ToolCall):
                self.assertEqual(event.status, "failed")

    def test_denied_actions_are_emitted_by_name_not_as_a_dict_repr(self):
        result = [e for e in stream("denied") if e["event"] == "result"]
        _, emitted = replay(result)
        self.assertEqual(len(emitted), 1)
        self.assertIsInstance(emitted[0], PermissionDenied)
        self.assertIn(emitted[0].tool, ("Bash", "command"))

    def test_a_denied_run_is_not_ok_though_agy_calls_it_success(self):
        result = [e for e in stream("denied") if e["event"] == "result"]
        self.assertEqual(result[0]["result"]["status"], "SUCCESS")
        run, _ = replay(result)
        self.assertFalse(run.result["ok"])

    def test_a_run_with_no_denied_actions_is_still_ok(self):
        run, _ = replay(stream("ok"))
        self.assertTrue(run.result["ok"])
        event = {"event": "result", "result": {**stream("ok")[-1]["result"], "denied_actions": []}}
        run, _ = replay([event])
        self.assertTrue(run.result["ok"])


class AgyPrintTimeout(unittest.TestCase):
    """Card aec35f3e, point 4: finished_reason print_timeout reads as the run's timed_out stop."""

    def test_a_print_timeout_stops_the_run_as_timed_out(self):
        run, _ = replay(stream("timeout"))
        self.assertEqual(run.stop_reason, "timed_out")
        self.assertFalse(run.result["ok"])

    def test_a_finished_or_denied_run_is_not_a_timeout(self):
        for name in ("ok", "denied"):
            with self.subTest(name):
                run, _ = replay(stream(name))
                self.assertIsNone(run.stop_reason)


class FakeAgentInit(unittest.TestCase):
    """Card aec35f3e, point 5: the stand-in agy sends only what the real init event carries."""

    def test_the_fake_agy_init_event_has_no_model(self):
        real = stream("ok")[0]
        self.assertNotIn("model", real["init"])
        env = os.environ | {
            "DISPATCH_ENGINE": "agy",
            "DISPATCH_TASK": "t1",
            "DISPATCH_FAKE_MODES": json.dumps({"t1": "nocommit"}),
        }
        out = subprocess.run([sys.executable, str(FAKE_AGENT)], env=env, capture_output=True,
                             text=True, check=True, stdin=subprocess.DEVNULL)  # fmt: skip
        first = json.loads(out.stdout.splitlines()[0])
        self.assertEqual(first["event"], "init")
        self.assertNotIn("model", first.get("init", {}))


if __name__ == "__main__":
    unittest.main()
