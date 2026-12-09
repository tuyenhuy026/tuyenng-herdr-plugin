"""Git workspace metadata, sampled off the system monitor's hot path."""
import os
from pathlib import Path
import re
import subprocess
import threading

from gitfetch import AutoFetcher
from githubmon import GithubMonitor, KEYS as GITHUB_KEYS

SOURCE = "sysmon-git"
KEYS = ("repo_ahead", "repo_behind", "repo_modified", "repo_staged",
        "repo_untracked", "repo_conflicts", "repo_state", "repo_sync") + GITHUB_KEYS
CLEAR = dict.fromkeys(KEYS)


def git(path, args, timeout):
    env = dict(os.environ, LC_ALL="C", GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    # Do not inherit a caller's alternate index or repository selection.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_PREFIX", "GIT_QUARANTINE_PATH"):
        env.pop(key, None)
    return subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                           "-C", path, *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, timeout=timeout, check=True).stdout


def directory(value):
    if not isinstance(value, str) or not os.path.isabs(value):
        return None
    try:
        path = Path(value).resolve(strict=True)
        return str(path) if path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def git_root(path, timeout):
    try:
        return directory(os.fsdecode(git(path, ["rev-parse", "--show-toplevel"], timeout).removesuffix(b"\n")))
    except (OSError, subprocess.SubprocessError):
        return None


def parse_status(output):
    """Parse NUL-delimited porcelain v2; never display paths or shell text."""
    oid = head = upstream = None
    ahead = behind = None
    modified = staged = untracked = conflicts = 0
    records = iter(output.split(b"\0"))
    for line in records:
        if not line:
            continue
        if line.startswith(b"# branch.oid "):
            oid = line[len(b"# branch.oid "):]
        elif line.startswith(b"# branch.head "):
            head = line[len(b"# branch.head "):]
        elif line.startswith(b"# branch.upstream "):
            upstream = line[len(b"# branch.upstream "):]
        elif line.startswith(b"# branch.ab "):
            match = re.fullmatch(rb"# branch.ab \+(\d+) -(\d+)", line)
            if not match:
                raise ValueError("Invalid Git ahead/behind record")
            ahead, behind = map(int, match.groups())
        elif line.startswith((b"1 ", b"2 ")):
            xy = line[2:4]
            if len(xy) != 2 or not all(c in b".MADRCT" for c in xy) or line[4:5] != b" ":
                raise ValueError("Invalid Git tracked record")
            staged += xy[0] != ord(".")
            modified += xy[1] != ord(".")
            if line.startswith(b"2 "):
                if not next(records, b""):
                    raise ValueError("Missing Git rename source")
        elif line.startswith(b"u "):
            conflicts += 1
        elif line.startswith(b"? "):
            untracked += 1
        elif line.startswith((b"# ", b"! ")):
            continue
        else:
            raise ValueError("Unknown Git status record")
    if not oid or not head:
        raise ValueError("Missing Git branch metadata")
    tokens = dict(CLEAR)
    clean = not (modified or staged or untracked or conflicts)
    for key, prefix, value in (("repo_modified", "M:", modified),
                               ("repo_staged", "S:", staged),
                               ("repo_untracked", "?:", untracked),
                               ("repo_conflicts", "!:", conflicts)):
        if value:
            tokens[key] = f"{prefix}{value}"
    if clean:
        tokens["repo_state"] = "✓ Clean"
    if oid == b"(initial)":
        tokens["repo_sync"] = "No commits"
    elif head == b"(detached)":
        tokens["repo_sync"] = "Detached"
    elif not upstream:
        tokens["repo_sync"] = "No upstream"
    elif ahead is None or behind is None:
        tokens["repo_sync"] = "Upstream N/A"
    else:
        if ahead:
            tokens["repo_ahead"] = f"↑{ahead}"
        if behind:
            tokens["repo_behind"] = f"↓{behind}"
        if clean and not ahead and not behind:
            tokens["repo_sync"] = "Synced"
    return tokens


def read_status(root, timeout):
    try:
        return parse_status(git(root, ["status", "--porcelain=v2", "--branch", "-z",
                                      "--ahead-behind", "--untracked-files=all",
                                      "--ignore-submodules=none"], timeout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return dict(CLEAR, repo_state="Git N/A")


def resolve_workspace(workspace, panes, cache, timeout, stopped):
    """Use Herdr's explicit checkout identity; otherwise do not guess across repos."""
    worktree = workspace.get("worktree") or {}
    if isinstance(worktree, dict) and worktree.get("checkout_path"):
        root = directory(worktree["checkout_path"])
        return root, None if root else "Git N/A"
    own = [p for p in panes if p.get("workspace_id") == workspace["workspace_id"]]
    active = [p for p in own if p.get("tab_id") == workspace.get("active_tab_id")]
    for group in (active, own):
        roots = set()
        for pane in group:
            if stopped():
                return None, None
            # Herdr's initial CWD anchors the workspace; foreground CWD is a
            # fallback for shells originally started outside the repository.
            for value in (pane.get("cwd"), pane.get("foreground_cwd")):
                path = directory(value)
                if not path:
                    continue
                if path not in cache:
                    cache[path] = git_root(path, timeout)
                if cache[path]:
                    roots.add(cache[path])
                    break
            if len(roots) > 1:
                return None, "Multiple repos"
        if roots:
            return roots.pop(), None
    return None, None


class GitMonitor:
    """One low-priority worker thread in the existing sysmon process."""
    def __init__(self, socket_path, rpc, home_label, interval, timeout, diagnostic=lambda _: None,
                 auto_fetch=False, fetch_interval=300, fetch_timeout=15,
                 github_enabled=False, github_interval=300, github_timeout=10):
        self.socket = socket_path
        self.rpc = rpc
        self.home_label = home_label
        self.interval = interval
        self.timeout = timeout
        self.diagnostic = diagnostic
        self.stop_event = threading.Event()
        self.published = set()
        self.fetcher = AutoFetcher(git, timeout, fetch_interval, fetch_timeout) if auto_fetch else None
        self.github = GithubMonitor(git, timeout, github_interval, github_timeout) if github_enabled else None
        self.thread = threading.Thread(target=self.run, name="herdr-gitmon", daemon=True)

    def start(self):
        if self.fetcher is not None:
            self.fetcher.start()
        if self.github is not None:
            self.github.start()
        self.thread.start()

    def report(self, workspace_id, tokens):
        self.rpc(self.socket, "workspace.report_metadata", {
            "workspace_id": workspace_id, "source": SOURCE, "tokens": tokens,
            "ttl_ms": max(45, 3 * self.interval) * 1000,
        })

    def cycle(self):
        workspaces = self.rpc(self.socket, "workspace.list").get("workspaces")
        if not isinstance(workspaces, list) or any(not isinstance(w, dict) for w in workspaces):
            raise ValueError("Invalid workspace list")
        projects = [w for w in workspaces if isinstance(w.get("workspace_id"), str)
                    and w.get("label") != self.home_label]
        panes = []
        if any(not (isinstance(w.get("worktree"), dict) and w["worktree"].get("checkout_path")) for w in projects):
            panes = self.rpc(self.socket, "pane.list").get("panes")
            if not isinstance(panes, list) or any(not isinstance(p, dict) for p in panes):
                raise ValueError("Invalid pane list")
        roots, statuses = {}, {}
        errors = []
        for workspace in projects:
            if self.stop_event.is_set():
                break
            wid = workspace["workspace_id"]
            root, warning = resolve_workspace(workspace, panes, roots, self.timeout, self.stop_event.is_set)
            if self.stop_event.is_set():
                break
            if root:
                if root not in statuses:
                    statuses[root] = read_status(root, self.timeout)
                tokens = statuses[root]
                if self.fetcher is not None:
                    outcome = self.fetcher.outcome(root)
                    if outcome in ("failed", "timeout"):
                        # Keep counts from the last locally known refs, but
                        # never present a failed refresh as Synced.
                        label = "Fetch timeout" if outcome == "timeout" else "Fetch failed"
                        if tokens.get("repo_sync") in (None, "Synced"):
                            tokens = dict(tokens, repo_sync=label)
                        errors.append(label)
                if self.github is not None:
                    tokens = dict(tokens, **self.github.outcome(root))
            elif warning:
                tokens = dict(CLEAR, repo_state=warning)
            elif wid in self.published:
                tokens = CLEAR
            else:
                continue
            if self.stop_event.is_set():
                break
            try:
                self.report(wid, tokens)
                if tokens != CLEAR:
                    self.published.add(wid)
                else:
                    self.published.discard(wid)
            except Exception as exc:
                # A workspace can close between list and report. Other
                # workspaces still get fresh data, and stale tokens expire.
                errors.append(str(exc))
        if not self.stop_event.is_set():
            current_ids = {w["workspace_id"] for w in projects}
            for wid in self.published - current_ids:
                if self.stop_event.is_set():
                    break
                # Workspace may have been renamed to the monitor's home label.
                if any(w.get("workspace_id") == wid for w in workspaces):
                    try:
                        self.report(wid, CLEAR)
                    except Exception as exc:
                        errors.append(str(exc))
                        continue
                self.published.discard(wid)
        if self.fetcher is not None and not self.stop_event.is_set():
            self.fetcher.update(statuses)
        if self.github is not None and not self.stop_event.is_set():
            self.github.update(statuses)
        self.diagnostic(errors[0] if errors else None)

    def run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    self.cycle()
                except Exception as exc:
                    self.diagnostic(str(exc))
                # No overlapping scans or catch-up bursts, even on huge repos.
                self.stop_event.wait(self.interval)
        finally:
            for wid in self.published:
                try:
                    self.report(wid, CLEAR)
                except Exception:
                    pass  # TTL remains the fallback when the server is gone.

    def close(self):
        self.stop_event.set()
        if self.fetcher is not None:
            self.fetcher.close()
        if self.github is not None:
            self.github.close()
        # Never block the hardware monitor's shutdown on slow Git/RPC I/O.
        if self.thread.is_alive():
            self.thread.join(timeout=1)
