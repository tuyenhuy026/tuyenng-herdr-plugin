"""Optional read-only GitHub PR/issue counts via the existing gh credentials."""
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from urllib.parse import urlsplit

KEYS = ("repo_prs", "repo_issues", "repo_github_state")
CLEAR = dict.fromkeys(KEYS)
QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN) { totalCount }
    issues(states: OPEN) { totalCount }
  }
}"""


def github_slug(url):
    """Accept direct github.com clone URLs only, never expose URL credentials."""
    url = url.strip()
    match = re.fullmatch(r"(?:[^@/:]+@)?github\.com:([^\s]+)", url, re.IGNORECASE)
    if match:
        path = match.group(1)
    else:
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("https", "http", "ssh", "git"):
                return None
            if parsed.hostname != "github.com" and not (parsed.scheme == "ssh" and parsed.hostname == "ssh.github.com"):
                return None
            if parsed.query or parsed.fragment:
                return None
            path = parsed.path.strip("/")
        except ValueError:
            return None
    path = path.removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or any(p in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in parts):
        return None
    return tuple(p.lower() for p in parts)


def resolve_repo(root, git, timeout):
    remotes = [os.fsdecode(r) for r in git(root, ["remote"], timeout).splitlines() if r]
    targets = set()
    for remote in sorted(remotes, key=lambda r: r != "origin"):
        if remote.startswith("-") or any(c.isspace() for c in remote):
            continue
        url = git(root, ["remote", "get-url", "--", remote], timeout)
        slug = github_slug(os.fsdecode(url))
        if slug:
            if remote == "origin":
                return slug
            targets.add(slug)
    if len(targets) > 1:
        raise ValueError("Ambiguous GitHub remote")
    return next(iter(targets), None)


def parse_counts(output):
    data = json.loads(output)
    if not isinstance(data, dict) or data.get("errors"):
        raise ValueError("GitHub API error")
    repo = data["data"]["repository"]
    pr, issues = repo["pullRequests"]["totalCount"], repo["issues"]["totalCount"]
    if any(type(n) is not int or n < 0 for n in (pr, issues)):
        raise ValueError("Invalid GitHub counts")
    return dict(CLEAR, repo_prs=f"PR:{pr}", repo_issues=f"I:{issues}")


def read_counts(slug, timeout, stopped):
    gh = shutil.which("gh")
    if not gh:
        return dict(CLEAR, repo_github_state="GH: no gh")
    if stopped():
        return CLEAR
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
               GH_NO_EXTENSION_UPDATE_NOTIFIER="1", GH_HOST="github.com",
               GIT_TERMINAL_PROMPT="0", GH_DEBUG="")
    argv = [gh, "api", "graphql", "--hostname", "github.com", "-f", "query=" + QUERY,
            "-f", "owner=" + slug[0], "-f", "name=" + slug[1]]
    try:
        child = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
    except OSError:
        return dict(CLEAR, repo_github_state="GH: N/A")
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if stopped() or remaining <= 0:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    child.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                return CLEAR if stopped() else dict(CLEAR, repo_github_state="GH: timeout")
            try:
                output, _ = child.communicate(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                pass
        if child.returncode:
            raise ValueError("GitHub CLI error")
        return parse_counts(output)
    except (OSError, ValueError, KeyError, TypeError):
        return dict(CLEAR, repo_github_state="GH: N/A")
    finally:
        if child.stdout:
            child.stdout.close()


class GithubMonitor:
    """An optional thread; one query per unique GitHub repo per interval."""
    def __init__(self, git, status_timeout, interval, timeout):
        self.git = git
        self.status_timeout = status_timeout
        self.interval = interval
        self.timeout = timeout
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.roots = set()
        self.results = {}
        self.targets = {}
        self.cache = {}
        self.thread = threading.Thread(target=self.run, name="herdr-github", daemon=True)

    def start(self):
        self.thread.start()

    def update(self, roots):
        with self.lock:
            self.roots = set(roots)
            self.results = {r: t for r, t in self.results.items() if r in self.roots}
        self.wake.set()

    def outcome(self, root):
        with self.lock:
            return self.results.get(root, CLEAR)

    def scan(self):
        with self.lock:
            roots = set(self.roots)
        self.targets = {r: t for r, t in self.targets.items() if r in roots}
        results = {}
        active = set()
        for root in sorted(roots):
            if self.stop_event.is_set():
                return
            target, due = self.targets.get(root, (None, 0))
            if time.monotonic() >= due:
                try:
                    target = resolve_repo(root, self.git, self.status_timeout)
                except (OSError, subprocess.SubprocessError):
                    target = "GH: N/A"
                except ValueError:
                    target = "GH: ambiguous"
                self.targets[root] = (target, time.monotonic() + self.interval)
            if isinstance(target, tuple):
                active.add(target)
                tokens, next_due = self.cache.get(target, (CLEAR, 0))
                if time.monotonic() >= next_due:
                    with self.lock:
                        still_open = root in self.roots
                    if not still_open or self.stop_event.is_set():
                        continue
                    tokens = read_counts(target, self.timeout, self.stop_event.is_set)
                    self.cache[target] = (tokens, time.monotonic() + self.interval)
                results[root] = tokens
            else:
                results[root] = dict(CLEAR, repo_github_state=target)
        self.cache = {s: t for s, t in self.cache.items() if s in active}
        with self.lock:
            self.results = {r: t for r, t in results.items() if r in self.roots}

    def run(self):
        while not self.stop_event.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stop_event.is_set():
                break
            try:
                self.scan()
            except Exception:
                with self.lock:
                    self.results = {r: dict(CLEAR, repo_github_state="GH: N/A") for r in self.roots}

    def close(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)
