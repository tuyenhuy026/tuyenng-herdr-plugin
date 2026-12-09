"""On-demand LazyGit/Neovim panes. No daemon, polling or jq."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from sysmon import rpc, RpcError, TransportError, lock_fd

PLUGIN = "herdr-system-monitor"  # keep the installed ID/config stable
TOOLS = {"lazygit": ("lazygit", "LazyGit"), "lazyvim": ("nvim", "LazyVim")}
# Run the normal Neovim quit command inside its own session. Refuse any
# modified buffer (even with autowriteall enabled); never force a quit.
QUIT_EXPR = ('luaeval(\'vim.schedule(function() '
             'for _, b in ipairs(vim.api.nvim_list_bufs()) do '
             'if vim.bo[b].modified then '
             'vim.notify("Unsaved buffers: save or quit manually", vim.log.levels.WARN); return end end '
             'local ok, err = pcall(vim.cmd, "qa"); '
             'if not ok then vim.notify(tostring(err), vim.log.levels.WARN) end '
             'end) or 1\')')


def directory(value):
    if not isinstance(value, str) or not os.path.isabs(value):
        return None
    try:
        path = Path(value).resolve()
        return str(path) if path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def git_root(path):
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=2, check=True)
        return directory(p.stdout.rstrip("\n"))
    except (OSError, subprocess.SubprocessError):
        return None


def target_root(tool, pane, context):
    # Never silently use the plugin installation directory or $HOME. Check
    # the live foreground CWD before the pane's initial CWD; prefer Git root.
    worktree = context.get("worktree") or {}
    candidates = (pane.get("foreground_cwd"), pane.get("cwd"),
                  context.get("focused_pane_cwd"), worktree.get("checkout_path"),
                  context.get("workspace_cwd"))
    dirs = list(dict.fromkeys(d for value in candidates if (d := directory(value))))
    for path in dirs:
        root = git_root(path)
        if root:
            return root
    if tool == "lazyvim" and dirs:
        return dirs[0]
    raise ValueError("No Git repository in the current pane/worktree" if tool == "lazygit"
                     else "Cannot resolve the current pane's directory")


def clean_socket(address):
    # Only clean private socket directories created by this plugin. Never
    # recursively delete a path obtained from the state file.
    if not isinstance(address, str):
        return
    path = Path(address)
    parent = path.parent
    if path.name != "nvim.sock" or parent.parent != Path("/tmp") or not parent.name.startswith("herdr-nvim-"):
        return
    try:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return
        if stat.S_ISSOCK(path.lstat().st_mode):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return
    with contextlib.suppress(OSError):
        parent.rmdir()


class Store:
    def __init__(self, root, socket):
        key = hashlib.sha256(os.fsencode(socket)).hexdigest()[:20]
        self.directory = Path(root) / "devtools" / key
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "panes.json"
        self.lock = self.directory / "panes.lock"

    def load(self):
        if not self.path.exists():
            return []
        records = json.loads(self.path.read_text())
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise ValueError("Invalid devtools state; refusing to open or close a pane")
        return records

    def save(self, records):
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(records, ensure_ascii=False) + "\n", encoding="utf-8")
        temp.replace(self.path)


def live_records(records, panes):
    by_terminal = {p.get("terminal_id"): p for p in panes if p.get("terminal_id")}
    live = []
    for record in records:
        pane = by_terminal.get(record.get("terminal_id"))
        tool = record.get("tool")
        if (pane and tool in TOOLS and pane.get("label") == TOOLS[tool][1]
                and pane.get("workspace_id") == record.get("workspace_id")
                and not pane.get("restore_error")):
            live.append((record, pane))
        elif pane is None:
            clean_socket(record.get("socket"))
        else:
            # A renamed, moved, or restored pane may still be alive. Keep it
            # out of the toggle set and never unlink its live editor socket.
            continue
    return live


def close_tool(socket, tool, record, pane):
    if tool == "lazygit":
        # Herdr also checks that this is a registered plugin pane.
        rpc(socket, "plugin.pane.close", {"pane_id": pane["pane_id"]})
        return True
    # Focus the actual editor so unsaved-buffer warnings are visible. Never
    # kill a Neovim pane or send keystrokes into an arbitrary terminal.
    rpc(socket, "plugin.pane.focus", {"pane_id": pane["pane_id"]})
    address = record.get("socket")
    if not address or not Path(address).is_socket():
        raise ValueError("Neovim server unavailable; editor left open. Use :qa to quit safely.")
    try:
        subprocess.run(["nvim", "--server", address, "--remote-expr", QUIT_EXPR],
                       capture_output=True, text=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Neovim did not confirm the quit request; editor left untouched. Use :qa.") from exc
    # The request is asynchronous. Keep the ownership record until pane.list
    # confirms that the editor has actually exited.
    return False


def toggle(socket, store, tool, placement, context):
    panes = rpc(socket, "pane.list").get("panes")
    if not isinstance(panes, list) or any(not isinstance(p, dict) for p in panes):
        raise ValueError("Invalid pane list")
    active = next((p for p in panes if p.get("pane_id") == context.get("focused_pane_id")), None)
    if active is None:
        raise ValueError("No invoking pane; run the action from a project tab")
    workspace, tab = active["workspace_id"], active["tab_id"]
    live = live_records(store.load(), panes)
    records = [r for r, _ in live]
    store.save(records)
    candidates = [(r, p) for r, p in live if r.get("tool") == tool
                  and r.get("placement") == placement and p["workspace_id"] == workspace]
    here = next(((r, p) for r, p in candidates if p["tab_id"] == tab), None)
    if here:
        record, pane = here
        if close_tool(socket, tool, record, pane):
            store.save([r for r in records if r is not record])
        return "toggle close requested"
    root = target_root(tool, active, context)
    if placement == "tab":
        existing = next(((r, p) for r, p in candidates if r.get("root") == root), None)
        if existing:
            rpc(socket, "plugin.pane.focus", {"pane_id": existing[1]["pane_id"]})
            return "focused existing tool tab"
    if not shutil.which(TOOLS[tool][0]):
        raise ValueError(f"{TOOLS[tool][0]} not found in Herdr server PATH")
    address = None
    env = {}
    if tool == "lazyvim":
        address = str(Path(tempfile.mkdtemp(prefix="herdr-nvim-", dir="/tmp")) / "nvim.sock")
        env["HERDR_DEVTOOLS_NVIM_SOCKET"] = address
    # Herdr rejects workspace_id for split/zoomed panes and rejects
    # target_pane_id/direction for tab panes. Use mutually exclusive targets.
    params = {"plugin_id": PLUGIN, "entrypoint": tool, "placement": placement,
              "cwd": root, "focus": True, "env": env}
    if placement == "split":
        params.update(target_pane_id=active["pane_id"], direction="right")
    else:
        params["workspace_id"] = workspace
    try:
        opened = rpc(socket, "plugin.pane.open", params)["plugin_pane"]
        pane = opened["pane"]
        if opened.get("plugin_id") != PLUGIN or opened.get("entrypoint") != tool:
            raise ValueError("Unexpected plugin pane response")
        records.append({"tool": tool, "placement": placement, "root": root,
                        "workspace_id": pane["workspace_id"], "terminal_id": pane["terminal_id"],
                        "socket": address})
        store.save(records)
    except (RpcError, KeyError):
        clean_socket(address)
        raise
    # On a transport timeout the server may have opened the pane; do not
    # remove its socket directory while the outcome is uncertain.
    return "opened " + TOOLS[tool][1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=TOOLS)
    parser.add_argument("placement", choices=("split", "tab"))
    args = parser.parse_args()
    try:
        socket = os.environ["HERDR_SOCKET_PATH"]
        context = json.loads(os.environ["HERDR_PLUGIN_CONTEXT_JSON"])
        store = Store(os.environ["HERDR_PLUGIN_STATE_DIR"], socket)
        fd = lock_fd(store.lock)
        if fd is None:
            raise ValueError("Another devtools action is running; try again")
        try:
            print(toggle(socket, store, args.tool, args.placement, context))
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, TypeError, TransportError, RpcError) as exc:
        print(f"Devtools: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
