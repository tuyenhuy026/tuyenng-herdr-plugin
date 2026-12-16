"""Workspace headings and aligned agent rows in Herdr's grouped order."""
from collections import Counter
import contextlib
import threading
import time

SOURCE = "plugin:herdr-system-monitor"
HEADER = "sys_agent_group"
INDENT = "sys_agent_indent"
GAP = "sys_agent_gap"
KEYS = (HEADER, INDENT, GAP)
CLEAR = dict.fromkeys(KEYS)
# The TUI drops unresolved rows and trims ordinary whitespace in metadata.
# A zero-width space is retained as a token and occupies no visible columns.
BLANK = "\u200b"
INTERVAL = 3
REFRESH = 15
TTL_MS = 45000


def group_tokens(workspaces, agents):
    """agent.list follows the same tab and pane order as the native grouped view."""
    labels = {w["workspace_id"]: w.get("label") or w["workspace_id"] for w in workspaces}
    label_counts = Counter(labels.values())
    members = {}
    for agent in agents:
        members.setdefault(agent["workspace_id"], []).append(agent["pane_id"])
    result = {}
    for index, (wid, pane_ids) in enumerate(members.items()):
        # A workspace may open between the two list requests.
        name = labels.get(wid, wid)
        if label_counts[name] > 1:
            name = f"{wid} {name}"
        name = "".join(ch for ch in name if ch.isprintable()).strip() or wid
        heading = f"[{len(pane_ids)}] {name}"[:80].rstrip()
        for offset, pane_id in enumerate(pane_ids):
            # A heading or blank first row makes every agent's identity row
            # use the same native hanging indent. With row_gap=0, later
            # agents' blank first rows also supply the inter-agent gap.
            result[pane_id] = {
                HEADER: heading if offset == 0 else None,
                INDENT: BLANK if offset else None,
                GAP: BLANK if offset == len(pane_ids) - 1 and index < len(members) - 1 else None,
            }
    return result


class AgentGroups:
    """Publish presentation tokens. Herdr owns sorting, visibility and navigation."""

    def __init__(self, socket_path, rpc, diagnostic):
        self.socket = socket_path
        self.rpc = rpc
        self.diagnostic = diagnostic
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name="herdr-agent-groups", daemon=True)
        self.refresh_at = {}

    def start(self):
        self.thread.start()

    def report(self, pane_id, tokens):
        params = {"source": SOURCE, "pane_id": pane_id, "tokens": tokens}
        if tokens != CLEAR:
            params["ttl_ms"] = TTL_MS
        self.rpc(self.socket, "pane.report_metadata", params)

    def cycle(self):
        agents = self.rpc(self.socket, "agent.list").get("agents")
        if not isinstance(agents, list):
            raise ValueError("Invalid agent list")
        if self.stop_event.is_set():
            return
        workspaces = self.rpc(self.socket, "workspace.list").get("workspaces") if agents else []
        if not isinstance(workspaces, list):
            raise ValueError("Invalid workspace list")
        desired = group_tokens(workspaces, agents)
        now = time.monotonic()
        live = set()
        error = None
        for agent in agents:
            if self.stop_event.is_set():
                return
            pane_id = agent["pane_id"]
            live.add(pane_id)
            current = agent.get("tokens") or {}
            tokens = desired[pane_id]
            try:
                if (any(current.get(key) != tokens[key] for key in KEYS)
                        or now >= self.refresh_at.get(pane_id, 0)):
                    self.report(pane_id, tokens)
                    self.refresh_at[pane_id] = now + REFRESH
            except Exception as exc:
                # A pane can close during a scan. Continue with other groups.
                error = error or str(exc)
        for pane_id in self.refresh_at.keys() - live:
            if self.stop_event.is_set():
                return
            # A shell may outlive its agent. A closed pane needs no cleanup.
            with contextlib.suppress(Exception):
                self.report(pane_id, CLEAR)
            self.refresh_at.pop(pane_id)
        self.diagnostic(error)

    def run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    self.cycle()
                except Exception as exc:
                    self.diagnostic(str(exc))
                self.stop_event.wait(INTERVAL)
        finally:
            for pane_id in self.refresh_at:
                with contextlib.suppress(Exception):
                    self.report(pane_id, CLEAR)

    def close(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)  # TTL covers any remaining headings.
