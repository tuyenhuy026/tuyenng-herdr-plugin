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
        self.view = None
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
        if method == "agent.view.clear":
            if self.view and self.view["source"] == params["source"]:
                self.view = None
            return {"active": self.view is not None, **(self.view or {})}
        if method == "agent.view.set":
            self.view = params
            return {"active": True, "source": params["source"]}
        raise AssertionError(method)

    def reports(self):
        return [p for method, p in self.calls if method == "pane.report_metadata"]


class AgentGroupsTests(unittest.TestCase):
    def setUp(self):
        self.herdr = FakeHerdr()
        self.errors = []
        self.monitor = ag.AgentGroups("sock", self.herdr, "grouped", self.errors.append)

    def test_config_defaults_and_layout(self):
        self.assertEqual(sysmon.Config.load(ROOT / "config.example.toml"), sysmon.Config())
        self.assertEqual(sysmon.Config().agent_groups, "off")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            for mode in ("grouped", "focus"):
                path.write_text(f'agent_groups = "{mode}"\ngit_status_enabled = false')
                self.assertEqual(sysmon.Config.load(path).agent_groups, mode)
            for invalid in ("true", '"priority"', "0"):
                path.write_text(f"agent_groups = {invalid}")
                with self.assertRaisesRegex(ValueError, "agent_groups"):
                    sysmon.Config.load(path)
        config = tomllib.loads((ROOT / "sidebar.example.toml").read_text() +
                               "\n" + (ROOT / "agents.example.toml").read_text())
        layout = config["ui"]["sidebar"]["agents"]
        self.assertEqual(layout["row_gap"], 0)
        rows = layout["rows"]
        self.assertEqual(rows[0][0]["token"], "$" + ag.HEADER)
        self.assertNotIn("workspace", str(rows))
        self.assertLessEqual(len(rows), 16)
        self.assertTrue(all(0 < len(row) <= 16 for row in rows))

    def test_grouped_one_header_per_workspace_and_no_agent_filter(self):
        self.herdr.agents[0]["tokens"]["harness_logo"] = "C"
        self.monitor.cycle()
        self.assertNotIn("filter", ag.agent_view("grouped"))
        self.assertEqual(ag.agent_view("grouped")["sort"][0]["field"], "workspace_order")
        self.assertEqual([r["pane_id"] for r in self.herdr.reports()], ["w1:p1", "w2:p1"])
        self.assertEqual(self.herdr.agents[0]["tokens"],
                         {"harness_logo": "C", ag.HEADER: "[3] asr-inference · 2 working"})
        self.assertEqual(self.herdr.agents[1]["tokens"], {ag.HEADER: "[1] api"})
        self.assertFalse(self.herdr.agents[2]["tokens"])
        self.assertTrue(all(r["ttl_ms"] == ag.TTL_MS for r in self.herdr.reports()))

    def test_distinct_ids_even_with_duplicate_labels_and_missing_workspace(self):
        self.herdr.workspaces[1]["label"] = "asr-inference"
        self.herdr.agents.append(agent("w3", "w3:p1"))
        self.monitor.cycle()
        names = [r["tokens"][ag.HEADER] for r in self.herdr.reports()]
        self.assertEqual(names, ["[3] w1 asr-inference · 2 working", "[1] w2 asr-inference", "[1] w3"])

    def test_rename_status_change_and_header_transfer(self):
        self.monitor.mode = "focus"
        self.monitor.cycle()
        self.herdr.workspaces[0]["label"] = "Dự án"
        old = self.herdr.agents.pop(0)
        self.herdr.agents[1]["agent_status"] = "blocked"
        self.monitor.cycle()
        self.assertEqual(self.herdr.agents[1]["tokens"],
                         {ag.HEADER: "[2] Dự án · 1 blocked · 1 working"})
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
            self.assertEqual(len(self.herdr.reports()), 2)
            self.herdr.agents[0]["tokens"].clear()
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()), 3)
            self.monitor.cycle()
            self.assertEqual(len(self.herdr.reports()), 4)
            self.assertEqual(self.herdr.reports()[-1]["pane_id"], "w2:p1")
        self.assertLess(ag.REFRESH * 1000, ag.TTL_MS)

    def test_focus_keeps_current_workspace_leads_and_attention_visible(self):
        self.monitor.mode = "focus"
        self.monitor.cycle()
        self.assertEqual([a["pane_id"] for a in self.herdr.agents if ag.CHILD in a["tokens"]],
                         ["w1:p2", "w1:p3"])
        self.assertEqual(ag.agent_view("focus")["filter"], {"op": "any", "filters": [
            {"op": "eq", "field": "workspace_id", "value": {"context": "current_workspace_id"}},
            {"op": "in", "field": "status", "values": ["blocked", "done"]},
            {"op": "not", "filter": {"op": "exists", "field": {"token": ag.CHILD}}},
        ]})

    def test_failed_leader_does_not_hide_siblings_or_block_other_workspaces(self):
        self.monitor.mode = "focus"
        self.monitor.cycle()
        self.herdr.failed.add("w1:p1")
        self.herdr.workspaces[0]["label"] = "other"
        self.herdr.workspaces[1]["label"] = "updated"
        self.monitor.cycle()
        self.assertEqual(self.errors[-1], "pane_not_found")
        self.assertNotIn(ag.CHILD, self.herdr.agents[2]["tokens"])
        self.assertEqual(self.herdr.agents[1]["tokens"][ag.HEADER], "[1] updated")
        self.herdr.failed.clear()
        self.monitor.cycle()
        self.assertIsNone(self.errors[-1])
        self.assertIn(ag.CHILD, self.herdr.agents[2]["tokens"])

    def test_never_replace_foreign_view(self):
        self.herdr.view = {"source": "plugin:radar"}
        self.monitor.run()
        self.assertIn("plugin:radar", self.errors[-1])
        self.assertEqual(self.herdr.view, {"source": "plugin:radar"})
        self.assertNotIn("agent.view.set", [method for method, _ in self.herdr.calls])
        self.assertFalse(self.herdr.reports())

    def test_daemon_opt_in_independent_of_git_and_clean_stop(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
            "HERDR_SOCKET_PATH": "sock", "HERDR_PLUGIN_CONFIG_DIR": d, "HERDR_PLUGIN_STATE_DIR": d,
        }):
            state = sysmon.State()
            for mode in ("off", "focus"):
                self.herdr.calls.clear()
                state.config_path.write_text(f'git_status_enabled = false\nagent_groups = "{mode}"')
                state.paused.unlink(missing_ok=True)
                ready = threading.Event()

                def finished_cycle(message, path):
                    if path == state.agent_error and message is None:
                        ready.set()

                def stop_after_seed(_):
                    if mode == "focus":
                        self.assertTrue(ready.wait(2))
                        self.assertEqual(self.herdr.view, ag.agent_view("focus"))
                    state.paused.touch()

                with (patch.object(sysmon, "Sampler"), patch.object(sysmon, "rpc", self.herdr),
                      patch.object(sysmon.os, "nice"), patch.object(sysmon.signal, "signal"),
                      patch.object(state, "diagnostic", side_effect=finished_cycle),
                      patch.object(sysmon.time, "sleep", side_effect=stop_after_seed)):
                    self.assertEqual(sysmon.run(state, sysmon.lock_fd(state.lock)), 0)
                self.assertEqual(bool(self.herdr.calls), mode == "focus")
                self.assertIsNone(self.herdr.view)
                self.assertTrue(all(not a["tokens"] for a in self.herdr.agents))

    def test_worker_cleanup_and_source_scoped_release(self):
        ready = threading.Event()
        self.monitor.diagnostic = lambda _: ready.set()
        self.monitor.start()
        try:
            self.assertTrue(ready.wait(2))
            self.assertEqual(self.herdr.view, ag.agent_view("grouped"))
            self.assertTrue(self.herdr.reports())
            self.herdr.view = {"source": "plugin:another"}
        finally:
            self.monitor.close()
        self.assertFalse(self.monitor.thread.is_alive())
        self.assertEqual(self.herdr.view, {"source": "plugin:another"})
        self.assertTrue(all(not a["tokens"] for a in self.herdr.agents))
