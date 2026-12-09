import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import devtools as d


def pane(pid, tab, workspace="w1", label="agent", terminal=None, **extra):
    return dict(pane_id=pid, terminal_id=terminal or "term-" + pid,
                tab_id=tab, workspace_id=workspace, label=label, **extra)


class FakeHerdr:
    def __init__(self):
        self.panes = [pane("a", "t1"), pane("b", "t2"), pane("c", "t3", "w2")]
        self.calls = []
        self.count = 0

    def __call__(self, socket_path, method, params=None):
        params = params or {}
        self.calls.append((method, params))
        if method == "pane.list":
            return {"panes": list(self.panes)}
        if method == "plugin.pane.open":
            # Match Herdr's actual plugin.pane.open validation instead of
            # accepting invalid combinations of workspace and pane targets.
            if params["placement"] == "split":
                if "workspace_id" in params:
                    raise d.RpcError("plugin.pane.open: invalid_params")
                target = next((p for p in self.panes if p["pane_id"] == params.get("target_pane_id")), None)
                if target is None:
                    raise d.RpcError("plugin.pane.open: pane_not_found")
                workspace, tab = target["workspace_id"], target["tab_id"]
            elif params["placement"] == "tab":
                if "target_pane_id" in params or "direction" in params:
                    raise d.RpcError("plugin.pane.open: invalid_params")
                workspace = params["workspace_id"]
                tab = f"dedicated-{self.count + 1}"
            else:
                raise AssertionError("Unexpected placement")
            self.count += 1
            p = pane(f"tool-{self.count}", tab, workspace,
                     d.TOOLS[params["entrypoint"]][1], cwd=params["cwd"])
            self.panes.append(p)
            return {"plugin_pane": {"plugin_id": d.PLUGIN, "entrypoint": params["entrypoint"], "pane": p}}
        if method == "plugin.pane.close":
            self.panes = [p for p in self.panes if p["pane_id"] != params["pane_id"]]
            return {}
        if method == "plugin.pane.focus":
            return {}
        raise AssertionError(method)


class DevtoolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = d.Store(self.tmp.name, "/tmp/test.sock")
        self.herdr = FakeHerdr()
        self.patches = [patch.object(d, "rpc", self.herdr),
                        patch.object(d, "target_root", return_value="/project"),
                        patch.object(d.shutil, "which", return_value="/usr/bin/tool")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def toggle(self, tool="lazygit", placement="split", active="a"):
        return d.toggle("/tmp/test.sock", self.store, tool, placement, {"focused_pane_id": active})

    def test_split_opens_right_in_invoking_tab_and_closes(self):
        self.toggle()
        method, args = self.herdr.calls[-1]
        self.assertEqual(method, "plugin.pane.open")
        self.assertEqual((args["target_pane_id"], args["direction"], args["cwd"]), ("a", "right", "/project"))
        self.assertNotIn("workspace_id", args)
        self.toggle()
        self.assertEqual(self.herdr.calls[-1], ("plugin.pane.close", {"pane_id": "tool-1"}))
        self.assertEqual(self.store.load(), [])
        self.toggle()
        self.assertEqual(self.herdr.count, 2)

    def test_manual_same_label_never_closed(self):
        self.herdr.panes.append(pane("manual", "t1", label="LazyGit"))
        self.toggle()
        self.toggle()
        self.assertTrue(any(p["pane_id"] == "manual" for p in self.herdr.panes))

    def test_split_is_per_tab(self):
        self.toggle(active="a")
        self.toggle(active="b")
        self.assertEqual(self.herdr.count, 2)
        self.toggle(active="a")
        self.assertTrue(any(p["pane_id"] == "tool-2" for p in self.herdr.panes))

    def test_dedicated_reuses_same_workspace_and_root(self):
        self.toggle(placement="tab")
        method, args = self.herdr.calls[-1]
        self.assertEqual(method, "plugin.pane.open")
        self.assertEqual(args["workspace_id"], "w1")
        self.assertNotIn("target_pane_id", args)
        self.assertNotIn("direction", args)
        self.toggle(placement="tab", active="b")
        self.assertEqual(self.herdr.count, 1)
        self.assertEqual(self.herdr.calls[-1], ("plugin.pane.focus", {"pane_id": "tool-1"}))
        self.toggle(placement="tab", active="c")
        self.assertEqual(self.herdr.count, 2)
        self.toggle(placement="tab", active="tool-1")
        self.assertEqual(self.herdr.calls[-1], ("plugin.pane.close", {"pane_id": "tool-1"}))

    def test_distinct_worktrees_in_same_workspace(self):
        self.toggle(placement="tab")
        with patch.object(d, "target_root", return_value="/other-worktree"):
            self.toggle(placement="tab", active="b")
        self.assertEqual(self.herdr.count, 2)

    def test_split_and_tab_are_independent(self):
        self.toggle()
        self.toggle(placement="tab")
        self.assertEqual(self.herdr.count, 2)
        self.toggle()
        self.assertTrue(any(p["pane_id"] == "tool-2" for p in self.herdr.panes))

    def test_stale_record_not_used_for_recycled_pane_id(self):
        self.toggle()
        self.herdr.panes[-1]["terminal_id"] = "different"
        self.toggle()
        self.assertEqual(self.herdr.count, 2)
        self.assertEqual(self.herdr.calls[-1][0], "plugin.pane.open")

    def test_lazyvim_split_targets_only_invoking_pane(self):
        self.toggle(tool="lazyvim", active="c")
        record = self.store.load()[0]
        self.addCleanup(d.clean_socket, record["socket"])
        method, args = self.herdr.calls[-1]
        self.assertEqual(method, "plugin.pane.open")
        self.assertEqual(args["target_pane_id"], "c")
        self.assertEqual(args["direction"], "right")
        self.assertNotIn("workspace_id", args)
        self.assertEqual(record["workspace_id"], "w2")

    def test_vim_close_uses_normal_qa_not_pane_kill(self):
        self.toggle(tool="lazyvim")
        record = self.store.load()[0]
        self.addCleanup(d.clean_socket, record["socket"])
        self.assertEqual(self.herdr.calls[-1][1]["env"]["HERDR_DEVTOOLS_NVIM_SOCKET"], record["socket"])
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(record["socket"])
            with patch.object(d.subprocess, "run") as run:
                self.toggle(tool="lazyvim")
                args = run.call_args.args[0]
                self.assertEqual(args[:4], ["nvim", "--server", record["socket"], "--remote-expr"])
                self.assertIn("vim.bo[b].modified", args[4])
                self.assertIn('vim.cmd, "qa"', args[4])
                self.assertNotIn("qa!", args[4])
            self.assertEqual(self.herdr.calls[-1][0], "plugin.pane.focus")
            self.assertEqual(len(self.store.load()), 1)
        self.herdr.panes.pop()
        self.toggle(tool="lazygit")
        self.assertFalse(Path(record["socket"]).parent.exists())

    def test_vim_missing_socket_leaves_editor_open(self):
        self.toggle(tool="lazyvim")
        self.addCleanup(d.clean_socket, self.store.load()[0]["socket"])
        with self.assertRaisesRegex(ValueError, "left open"):
            self.toggle(tool="lazyvim")
        self.assertEqual(self.herdr.count, 1)
        self.assertFalse(any(m == "plugin.pane.close" for m, _ in self.herdr.calls))

    def test_live_mismatched_label_does_not_unlink_socket(self):
        self.toggle(tool="lazyvim")
        record = self.store.load()[0]
        self.addCleanup(d.clean_socket, record["socket"])
        self.herdr.panes[-1]["label"] = "renamed"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(record["socket"])
            self.toggle(tool="lazygit")
            self.assertTrue(Path(record["socket"]).is_socket())

    def test_stale_context_no_open(self):
        with self.assertRaisesRegex(ValueError, "No invoking pane"):
            self.toggle(active="absent")
        self.assertEqual(self.herdr.count, 0)

    def test_corrupt_state_fail_closed(self):
        self.store.path.write_text("not json")
        with self.assertRaises(ValueError):
            self.toggle()
        self.assertEqual(self.herdr.count, 0)


class CwdTests(unittest.TestCase):
    def test_actual_git_root_and_foreground_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project with spaces"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            child = root / "src"
            child.mkdir()
            self.assertEqual(d.target_root("lazygit", {"foreground_cwd": str(child), "cwd": tmp}, {}), str(root))
            self.assertEqual(d.target_root("lazyvim", {"cwd": tmp}, {}), tmp)
            with self.assertRaisesRegex(ValueError, "No Git repository"):
                d.target_root("lazygit", {"cwd": tmp}, {})

    def test_worktree_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "repo"
            wt = Path(tmp) / "worktree"
            subprocess.run(["git", "init", "-q", str(main)], check=True)
            subprocess.run(["git", "-C", str(main), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", str(main), "worktree", "add", "-qb", "test-worktree", str(wt)], check=True)
            self.assertEqual(d.target_root("lazygit", {"foreground_cwd": str(wt), "cwd": str(main)}, {}), str(wt))


if __name__ == "__main__":
    unittest.main()
