import unittest
from pathlib import Path

from sazed_worker.dispatch.mcp import Grant
from sazed_worker.dispatch.run_agent import task_spec, unattended_spec
from sazed_worker.run import launch_args

CFG = {"model": "haiku", "effort": "max", "budget_usd": 0.5, "timeout_s": 600}


def command(cfg: dict, read_only: bool, grant=None) -> list[str]:
    spec = task_spec(cfg, Path("/tmp/wt"), "p", Path("/tmp/s.json"), read_only, grant)
    return launch_args(spec)[0]


class AgentCommand(unittest.TestCase):
    def test_agents_get_no_mcp_servers_of_their_own(self):
        """A dispatch agent never inherits the operator account's MCP connectors."""
        cmd = command(CFG, read_only=False)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("--mcp-config", cmd)

    def test_profile_model_and_effort_reach_the_command(self):
        cmd = command(CFG, read_only=True)
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")

    def test_a_read_only_launch_offers_only_the_read_tools_on_any_run(self):
        """A read-only task gets an allow-list, so no write, shell, Agent or WebFetch tool."""
        hand = command(CFG, read_only=True)
        unattended = launch_args(
            unattended_spec(CFG, Path("/tmp/wt"), "p", Path("/tmp/s.json"),
                            Path("/tmp/mcp.json"), True, {})  # fmt: skip
        )[0]
        for cmd in (hand, unattended):
            offered = cmd[cmd.index("--tools") + 1].split(",")
            self.assertEqual(offered, ["Read", "Grep", "Glob"])
            for tool in ("Edit", "Write", "Bash", "Agent", "WebFetch"):
                self.assertNotIn(tool, offered)
        self.assertNotIn("--disallowedTools", hand)

    def test_a_granted_mcp_tool_stays_reachable_on_a_read_only_launch(self):
        grant = Grant(Path("/tmp/mcp.json"), ["mcp__context7__query-docs"])
        cmd = command(CFG, read_only=True, grant=grant)
        self.assertEqual(cmd[cmd.index("--mcp-config") + 1], "/tmp/mcp.json")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "mcp__context7__query-docs")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Grep,Glob")

    def test_every_read_only_capability_gets_the_three_read_tools_and_no_web(self):
        """research, review and browse alike: a bare WebFetch would fetch any URL unwatched."""
        for capability in ("research", "review", "browse"):
            with self.subTest(capability=capability):
                cmd = command(CFG | {"capability": capability}, read_only=True)
                offered = cmd[cmd.index("--tools") + 1].split(",")
                self.assertEqual(offered, ["Read", "Grep", "Glob"])
                for tool in ("WebSearch", "WebFetch", "Edit", "Write", "Bash", "Agent"):
                    self.assertNotIn(tool, offered)
                self.assertNotIn("--allowedTools", cmd)

    def test_a_research_profile_keeps_its_mcp_grant(self):
        grant = Grant(Path("/tmp/mcp.json"), ["mcp__context7__query-docs"])
        cmd = command(CFG | {"capability": "research"}, read_only=True, grant=grant)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "mcp__context7__query-docs")
        self.assertEqual(cmd[cmd.index("--mcp-config") + 1], "/tmp/mcp.json")

    def test_a_writable_hand_launch_keeps_the_default_tools(self):
        cmd = command(CFG, read_only=False)
        self.assertNotIn("--tools", cmd)
        self.assertNotIn("--disallowedTools", cmd)


if __name__ == "__main__":
    unittest.main()
