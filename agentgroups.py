"""Workspace headings and optional automatic folding in Herdr's Agents panel."""
from collections import Counter
import contextlib
import threading
import time

SOURCE = "plugin:herdr-system-monitor"
HEADER = "sys_agent_group"
CHILD = "sys_agent_child"
CLEAR = {HEADER: None, CHILD: None}
INTERVAL = 3
REFRESH = 15
TTL_MS = 45000


def agent_view(mode):
    # The stable sort keeps agent.list's tab/pane order. Sorting again by a
    # pane token would interleave workspaces at the same index on two machines.
    view = {"source": SOURCE, "label": "groups" if mode == "grouped" else mode,
            "sort": [{"field": "workspace_order", "order": "asc"}]}
    if mode == "focus":
        # Only explicitly marked children can be folded. New agents and
        # expired metadata stay visible, even if the monitor disappears.
        view["filter"] = {"op": "any", "filters": [
            {"op": "eq", "field": "workspace_id", "value": {"context": "current_workspace_id"}},
            {"op": "in", "field": "status", "values": ["blocked", "done"]},
            {"op": "not", "filter": {"op": "exists", "field": {"token": CHILD}}},
        ]}
    return view


def groups(workspaces, agents):
    """Keep agent.list order. Different checkouts can share a label or path."""
    labels = {w["workspace_id"]: w.get("label") or w["workspace_id"] for w in workspaces}
    label_counts = Counter(labels.values())
    by_workspace = {}
    for agent in agents:
        by_workspace.setdefault(agent["workspace_id"], []).append(agent)
    for wid, members in by_workspace.items():
        # A workspace can open between the two list requests.
        name = labels.get(wid, wid)
        if label_counts[name] > 1:
            name = f"{wid} {name}"
        name = "".join(ch for ch in name if ch.isprintable()).strip() or wid
        states = Counter(a.get("agent_status") for a in members)
        summary = f"[{len(members)}] {name}"
        for status in ("blocked", "working"):
            if states[status]:
                summary += f" · {states[status]} {status}"
        yield summary[:80].rstrip(), members


class AgentGroups:
    """One optional worker, independent of Git scanning and system sampling."""

    def __init__(self, socket_path, rpc, mode, diagnostic):
        self.socket = socket_path
        self.rpc = rpc
        self.mode = mode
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

    def update(self, agent, tokens, now):
        pane_id = agent["pane_id"]
        current = agent.get("tokens") or {}
        changed = any(current.get(k) != v for k, v in tokens.items())
        if tokens == CLEAR:
            if changed:
                self.report(pane_id, CLEAR)
            self.refresh_at.pop(pane_id, None)
        elif changed or now >= self.refresh_at.get(pane_id, 0):
            self.report(pane_id, tokens)
            self.refresh_at[pane_id] = now + REFRESH

    def cycle(self):
        agents = self.rpc(self.socket, "agent.list").get("agents")
        if not isinstance(agents, list):
            raise ValueError("Invalid agent list")
        if self.stop_event.is_set():
            return
        workspaces = self.rpc(self.socket, "workspace.list").get("workspaces") if agents else []
        if not isinstance(workspaces, list):
            raise ValueError("Invalid workspace list")
        now = time.monotonic()
        live = {a["pane_id"] for a in agents}
        errors = []
        for heading, members in groups(workspaces, agents):
            fold = self.mode == "focus"
            for index, agent in enumerate(members):
                if self.stop_event.is_set():
                    return
                tokens = {HEADER: heading if index == 0 else None,
                          CHILD: "1" if index and fold else None}
                try:
                    self.update(agent, tokens, now)
                except Exception as exc:
                    # If the lead pane closed, keep its siblings visible.
                    if index == 0:
                        fold = False
                    errors.append(str(exc))
        for pane_id in self.refresh_at.keys() - live:
            if self.stop_event.is_set():
                return
            # A shell may outlive its agent. A closed pane needs no cleanup.
            with contextlib.suppress(Exception):
                self.report(pane_id, CLEAR)
            self.refresh_at.pop(pane_id)
        self.diagnostic(errors[0] if errors else None)

    def clear_view(self):
        return self.rpc(self.socket, "agent.view.clear", {"source": SOURCE})

    def run(self):
        requested_view = False
        try:
            # A scoped clear also reports any other active owner without
            # removing its view. Never fight another plugin for ordering.
            view = self.clear_view()
            if view.get("active") is not False:
                self.diagnostic(f"Agent view already in use by {view.get('source', 'another plugin')}. "
                                "Turn off that view and restart System Monitor.")
                return
            if self.stop_event.is_set():
                return
            requested_view = True
            self.rpc(self.socket, "agent.view.set", agent_view(self.mode))
            while not self.stop_event.is_set():
                try:
                    self.cycle()
                except Exception as exc:
                    self.diagnostic(str(exc))
                self.stop_event.wait(INTERVAL)
        except Exception as exc:
            self.diagnostic(str(exc))
        finally:
            if requested_view:
                with contextlib.suppress(Exception):
                    self.clear_view()
            for pane_id in self.refresh_at:
                with contextlib.suppress(Exception):
                    self.report(pane_id, CLEAR)

    def close(self):
        self.stop_event.set()
        if self.thread.is_alive():
            # Allow one in-flight RPC and the scoped view release (2s each).
            # Individual metadata keys also expire if the server is slow.
            self.thread.join(timeout=5)
