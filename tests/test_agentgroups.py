from pathlib import Path
import os
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

import agentgroups as ag
import sysmon

ROOT = Path(__file__).resolve().parents[1]


def agent(wid, pid, status="idle"):
    return {"workspace_id": wid, "pane_id": pid, "agent_status": status, "tokens": {}}


class FakeHerdr:
    def __init__(self):
        self.workspaces = [{"workspace_id": "w1", "label": "asr-inference"},
                           {"workspace_id": "w2", "label": "api"}]
        self.agents = [agent("w1", "w1:p1"), agent("w2", "w2:p1"),
                       agent("w1", "w1:p2", "working"), agent("w1", "w1:p3", "working")]
        self.calls = []
        self.failed = set()

    def __call__(self, path, method, params=None):
        self.calls.append((method, params))
        if method == "agent.list":
            return {"agents": self.agents}
        if method == "workspace.list":
            return {"workspaces": self.workspaces}
        if method == "pane.report_metadata":
            pid = params["pane_id"]
            if pid in self.failed:
                raise sysmon.RpcError("pane_not_found")
            for a in self.agents:
                if a["pane_id"] == pid:
                    for key, value in params["tokens"].items():
                        if value is None:
                            a["tokens"].pop(key, None)
                        else:
                            a["tokens"][key] = value
            return {}
        raise AssertionError(method)

    def reports(self):
        return [p for method, p in self.calls if method == "pane.report_metadata"]


class AgentGroupsTests(unittest.TestCase):
    def setUp(self):
        self.herdr = FakeHerdr()
        self.errors = []
        self.monitor = ag.AgentGroups("sock", self.herdr, self.errors.append)

    def test_config_defaults(self):
        self.assertEqual(sysmon.Config.load(ROOT / "config.example.toml"), sysmon.Config())
        self.assertEqual(sysmon.Config().agent_groups, "off")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            for mode in ("off", "grouped"):
                path.write_text(f'agent_groups = "{mode}"\ngit_status_enabled = false')
                self.assertEqual(sysmon.Config.load(path).agent_groups, mode)
            for invalid in ("true", '"priority"', '"focus"', "0"):
                path.write_text(f"agent_groups = {invalid}")
                with self.assertRaisesRegex(ValueError, "agent_groups"):
                    sysmon.Config.load(path)

    def test_header_preserves_three_agent_rows_and_spacing(self):
        config = tomllib.loads((ROOT / "sidebar.example.toml").read_text() +
                               "\n" + (ROOT / "agents.example.toml").read_text())
        layout = config["ui"]["sidebar"]["agents"]
        self.assertEqual(layout["row_gap"], 0)
        header, identity, title, location, gap = layout["rows"]
        self.assertEqual(header, [{"token": "$" + ag.HEADER, "bold": True}, "$" + ag.INDENT])
        self.assertEqual(gap, ["$" + ag.GAP])
        icon, logo, name, state = identity
        self.assertEqual(icon, "state_icon")
        self.assertEqual(logo, {"token": "$harness_logo", "bold": True})
        self.assertEqual(name["token"], "agent")
        self.assertTrue(name["bold"] and all(r["ignore_case"] for r in name["rules"]))
        self.assertEqual(state["token"], "state_text")
        self.assertTrue(state["bold"])
        self.assertEqual([r["equals"] for r in state["rules"]], ["working", "blocked", "done", "idle"])
        self.assertEqual(title, [{"token": "terminal_title_stripped", "fg": "#CDD6F4"}])
        self.assertEqual(location, [{"token": "workspace", "dim": True}, {"token": "tab", "dim": True}])

    def test_grouped_one_header_per_workspace_and_no_agent_filter(self):
        self.herdr.agents[0]["tokens"]["harness_logo"] = "C"
        self.monitor.cycle()
        self.assertEqual([method for method, _ in self.herdr.calls], [
            "agent.list", "workspace.list", *["pane.report_metadata"] * 4])
        for report in self.herdr.reports():
            self.assertEqual(set(report), {"source", "pane_id", "tokens", "ttl_ms"})
            self.assertEqual(set(report["tokens"]), set(ag.KEYS))
        self.assertEqual([r["pane_id"] for r in self.herdr.reports()], ["w1:p1", "w2:p1", "w1:p2", "w1:p3"])
        self.assertEqual(self.herdr.agents[0]["tokens"],
                         {"harness_logo": "C", ag.HEADER: "[3] asr-inference"})
        self.assertEqual(self.herdr.agents[1]["tokens"], {ag.HEADER: "[1] api"})
        self.assertEqual(self.herdr.agents[2]["tokens"], {ag.INDENT: ag.BLANK})
        self.assertEqual(self.herdr.agents[3]["tokens"], {ag.INDENT: ag.BLANK, ag.GAP: ag.BLANK})
        self.assertTrue(all(r["ttl_ms"] == ag.TTL_MS for r in self.herdr.reports()))

    def test_distinct_ids_even_with_duplicate_labels_and_missing_workspace(self):
        self.herdr.workspaces[1]["label"] = "asr-inference"
        self.herdr.agents.append(agent("w3", "w3:p1"))
        self.monitor.cycle()
        names = [r["tokens"][ag.HEADER] for r in self.herdr.reports() if r["tokens"][ag.HEADER]]
        self.assertEqual(names, ["[3] w1 asr-inference", "[1] w2 asr-inference", "[1] w3"])

    def test_rename_status_change_and_header_transfer(self):
        self.monitor.cycle()
        self.herdr.workspaces[0]["label"] = "Dự án"
        old = self.herdr.agents.pop(0)
        self.herdr.agents[1]["agent_status"] = "blocked"
        self.monitor.cycle()
        self.assertEqual(self.herdr.agents[1]["tokens"],
                         {ag.HEADER: "[2] Dự án"})
        clear = self.herdr.reports()[-1]
        self.assertEqual((clear["pane_id"], clear["tokens"]), (old["pane_id"], ag.CLEAR))
        self.assertNotIn("ttl_ms", clear)
        self.herdr.agents.clear()
        self.monitor.cycle()
        self.assertFalse(self.monitor.refresh_at)

    def test_limit_and_refresh_only_on_change_or_before_expiry(self):
        self.herdr.workspaces[1]["label"] = "x\n" * 120
        with patch.object(ag.time, "monotonic", side_effect=[0, 1, 2, ag.REFRESH]):
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()[1]["tokens"][ag.HEADER]), 80)
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()), 4)
            self.herdr.agents[0]["tokens"].clear()
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()), 5)
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()), 8)
            self.assertEqual([r["pane_id"] for r in self.herdr.reports()[-3:]], ["w2:p1", "w1:p2", "w1:p3"])
        self.assertLess(ag.REFRESH * 1000, ag.TTL_MS)

    def test_agent_status_cannot_hide_or_reorder_rows(self):
        self.monitor.cycle()
        original = [a["pane_id"] for a in self.herdr.agents]
        self.herdr.calls.clear()
        for a, status in zip(self.herdr.agents, ("blocked", "done", "idle", "working")):
            a["agent_status"] = status
        self.monitor.cycle()
        self.assertEqual([a["pane_id"] for a in self.herdr.agents], original)
        self.assertEqual([method for method, _ in self.herdr.calls], ["agent.list", "workspace.list"])

    def test_reordering_moves_header_and_preserves_other_metadata(self):
        self.monitor.cycle()
        old = self.herdr.agents.pop(0)
        old["tokens"]["harness_logo"] = "C"
        self.herdr.agents.append(old)
        self.monitor.cycle()
        self.assertEqual(old["tokens"], {"harness_logo": "C", ag.INDENT: ag.BLANK})
        self.assertEqual(self.herdr.agents[1]["tokens"], {ag.HEADER: "[3] asr-inference"})
        self.assertEqual(sum(ag.HEADER in a["tokens"] for a in self.herdr.agents), 2)

    def test_failed_leader_does_not_block_other_workspaces(self):
        self.herdr.failed.add("w1:p1")
        self.monitor.cycle()
        self.assertEqual(self.errors[-1], "pane_not_found")
        self.assertEqual(self.herdr.agents[1]["tokens"], {ag.HEADER: "[1] api"})
        self.herdr.failed.clear()
        self.monitor.cycle()
        self.assertIsNone(self.errors[-1])
        self.assertIn(ag.HEADER, self.herdr.agents[0]["tokens"])

    def test_daemon_opt_in_independent_of_git_and_clean_stop(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
            "HERDR_SOCKET_PATH": "sock", "HERDR_PLUGIN_CONFIG_DIR": d, "HERDR_PLUGIN_STATE_DIR": d,
        }):
            state = sysmon.State()
            for mode in ("off", "grouped"):
                self.herdr.calls.clear()
                state.config_path.write_text(f'git_status_enabled = false\nagent_groups = "{mode}"')
                state.paused.unlink(missing_ok=True)
                ready = threading.Event()

                def finished_cycle(message, path):
                    if path == state.agent_error and message is None:
                        ready.set()

                def stop_after_seed(_):
                    if mode == "grouped":
                        self.assertTrue(ready.wait(2))
                        self.assertIn(ag.HEADER, self.herdr.agents[0]["tokens"])
                    state.paused.touch()

                with (patch.object(sysmon, "Sampler"), patch.object(sysmon, "rpc", self.herdr),
                      patch.object(sysmon.os, "nice"), patch.object(sysmon.signal, "signal"),
                      patch.object(state, "diagnostic", side_effect=finished_cycle),
                      patch.object(sysmon.time, "sleep", side_effect=stop_after_seed)):
                    self.assertEqual(sysmon.run(state, sysmon.lock_fd(state.lock)), 0)
                self.assertEqual(bool(self.herdr.calls), mode == "grouped")
                self.assertTrue(all(not a["tokens"] for a in self.herdr.agents))

    def test_large_workspace_list_keeps_all_agents_and_one_header_per_group(self):
        self.herdr.workspaces = [{"workspace_id": f"w{i}", "label": f"app-{i}"} for i in range(20)]
        self.herdr.agents = [agent(f"w{i}", f"w{i}:p{j}") for i in range(20) for j in range(5)]
        self.monitor.cycle()
        self.assertEqual(len(self.herdr.reports()), 100)
        self.assertEqual(len(self.herdr.agents), 100)
        for i, a in enumerate(self.herdr.agents):
            expected = {ag.HEADER: f"[5] app-{i // 5}"} if i % 5 == 0 else {ag.INDENT: ag.BLANK}
            if i % 5 == 4 and i < 99:
                expected[ag.GAP] = ag.BLANK
            self.assertEqual(a["tokens"], expected)
        self.assertEqual({method for method, _ in self.herdr.calls},
                         {"workspace.list", "agent.list", "pane.report_metadata"})

    def test_native_row_alignment_and_spacing(self):
        # Model the TUI contract: unresolved rows disappear, every first
        # resolved row starts at column 1 and subsequent rows at column 3.
        # Use a 2+2 workspace example, including the user's original layout.
        layout = tomllib.loads((ROOT / "agents.example.toml").read_text())["ui"]["sidebar"]["agents"]
        self.herdr.agents = [agent("w1", "w1:p1"), agent("w1", "w1:p2"),
                             agent("w2", "w2:p1"), agent("w2", "w2:p2")]
        self.monitor.cycle()
        lines = []
        for a in self.herdr.agents:
            # Native built-ins are represented by their token name here so
            # the assertions concern row existence, order and indentation.
            tokens = dict(a["tokens"], harness_logo="logo")
            resolved = []
            for row in layout["rows"]:
                values = []
                for entry in row:
                    name = entry["token"] if isinstance(entry, dict) else entry
                    value = tokens.get(name[1:]) if name.startswith("$") else name
                    if value is not None:
                        values.append(value)
                if values:
                    resolved.append(" · ".join(values))
            for index, value in enumerate(resolved):
                lines.append((" " * (1 if index == 0 else 3) + value.replace(ag.BLANK, "")).rstrip())
        self.assertEqual([line for line in lines if "state_icon" in line],
                         ["   state_icon · logo · agent · state_text"] * 4)
        self.assertEqual([i for i, line in enumerate(lines) if not line], [4, 8, 13])
        self.assertEqual(lines[0], " [2] asr-inference")
        self.assertEqual(lines[9], " [2] api")
        self.assertEqual(len(lines), 17)  # 12 content rows, 2 headings, 3 gaps

    def test_group_boundary_changes_clear_old_gap(self):
        self.herdr.agents = [agent("w1", "w1:p1"), agent("w2", "w2:p1")]
        self.monitor.cycle()
        self.assertIn(ag.GAP, self.herdr.agents[0]["tokens"])
        self.assertNotIn(ag.GAP, self.herdr.agents[1]["tokens"])
        self.herdr.agents.reverse()
        self.monitor.cycle()
        self.assertIn(ag.GAP, self.herdr.agents[0]["tokens"])
        self.assertNotIn(ag.GAP, self.herdr.agents[1]["tokens"])
