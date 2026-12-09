"""Opt-in remote tracking refresh; never merge or update local branches."""
import os
from pathlib import Path
import signal
import subprocess
import threading
import time


def common_dir(root, git, timeout):
    try:
        raw = git(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout)
        path = Path(os.fsdecode(raw.removesuffix(b"\n"))).resolve(strict=True)
        return str(path) if path.is_dir() else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def tracking_refspecs(raw):
    """Only configured branch-to-remote-tracking mappings are eligible."""
    specs = [os.fsdecode(s) for s in raw.split(b"\0") if s]
    positive = False
    for spec in specs:
        if spec.startswith("^refs/heads/") and ":" not in spec:
            continue
        source, sep, dest = spec.removeprefix("+").partition(":")
        if not sep or not source.startswith("refs/heads/") or not dest.startswith("refs/remotes/"):
            raise ValueError("Unsafe or unsupported fetch refspec")
        positive = True
    if not positive:
        raise ValueError("No remote-tracking refspec")
    return specs


def fetch_remote(root, remote, specs, timeout, stopped):
    # Respect the configured credentials/SSH transport, but never prompt.
    env = dict(os.environ, LC_ALL="C", GIT_TERMINAL_PROMPT="0",
               GCM_INTERACTIVE="never", GIT_ASKPASS="/bin/false",
               SSH_ASKPASS="/bin/false", SSH_ASKPASS_REQUIRE="never",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_PREFIX", "GIT_QUARANTINE_PATH"):
        env.pop(key, None)
    if stopped():
        return "cancelled"
    argv = ["git", "-c", "protocol.ext.allow=never", "-c", "fetch.writeCommitGraph=false",
            "-C", root, "fetch", "--no-tags", "--no-prune", "--no-prune-tags",
            "--no-recurse-submodules", "--no-auto-maintenance", "--no-write-fetch-head",
            "--refmap=", "--", remote, *specs]
    try:
        child = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
    except OSError:
        return "failed"
    deadline = time.monotonic() + timeout
    while True:
        code = child.poll()
        if code is not None:
            return "ok" if code == 0 else "failed"
        remaining = deadline - time.monotonic()
        if stopped() or remaining <= 0:
            # Kill only this fetch's process group, including SSH/helpers.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            return "cancelled" if stopped() else "timeout"
        try:
            child.wait(timeout=min(0.2, remaining))
        except subprocess.TimeoutExpired:
            pass


def fetch_repo(root, git, status_timeout, timeout, stopped):
    try:
        remotes = [os.fsdecode(r) for r in git(root, ["remote"], status_timeout).splitlines() if r]
    except (OSError, subprocess.SubprocessError):
        return "failed"
    result = "ok" if remotes else "no remote"
    for remote in remotes:
        if stopped():
            return "cancelled"
        # Never pass a URL or a flag in place of a configured remote name.
        if not remote or remote.startswith("-") or any(c.isspace() for c in remote):
            result = "failed"
            continue
        try:
            raw = git(root, ["config", "--null", "--get-all", f"remote.{remote}.fetch"], status_timeout)
            specs = tracking_refspecs(raw)
            outcome = fetch_remote(root, remote, specs, timeout, stopped)
        except (OSError, ValueError, subprocess.SubprocessError):
            outcome = "failed"
        if outcome == "cancelled":
            return outcome
        if outcome == "timeout" or (outcome != "ok" and result != "timeout"):
            result = outcome
    return result


class AutoFetcher:
    """One worker, deduplicated by common Git directory; no overlapping fetches."""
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
        # Accessed only by the fetch worker.
        self.common = {}
        self.due = {}
        self.outcomes = {}
        self.thread = threading.Thread(target=self.run, name="herdr-gitfetch", daemon=True)

    def start(self):
        self.thread.start()

    def update(self, roots):
        with self.lock:
            self.roots = set(roots)
            self.results = {r: v for r, v in self.results.items() if r in self.roots}
        self.wake.set()

    def snapshot(self):
        with self.lock:
            return set(self.roots)

    def outcome(self, root):
        with self.lock:
            return self.results.get(root)

    def scan(self):
        roots = self.snapshot()
        self.common = {r: c for r, c in self.common.items() if r in roots}
        groups = {}
        for root in sorted(roots):
            if self.stop_event.is_set():
                return
            if root not in self.common:
                identity = common_dir(root, self.git, self.status_timeout)
                if identity:
                    self.common[root] = identity
                else:
                    with self.lock:
                        if root in self.roots:
                            self.results[root] = "failed"
                    continue
            groups.setdefault(self.common[root], []).append(root)
        self.due = {c: t for c, t in self.due.items() if c in groups}
        self.outcomes = {c: v for c, v in self.outcomes.items() if c in groups}
        for identity, checkouts in groups.items():
            if self.stop_event.is_set():
                return
            active = sorted(set(checkouts) & self.snapshot())
            if not active:
                continue
            if time.monotonic() >= self.due.get(identity, 0):
                result = fetch_repo(active[0], self.git, self.status_timeout,
                                    self.timeout, self.stop_event.is_set)
                if result == "cancelled":
                    return
                self.outcomes[identity] = result
                self.due[identity] = time.monotonic() + self.interval
            with self.lock:
                for root in checkouts:
                    if root in self.roots:
                        self.results[root] = self.outcomes[identity]

    def run(self):
        while not self.stop_event.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stop_event.is_set():
                break
            try:
                self.scan()
            except Exception:
                # Never let a fetch failure kill the Git status worker. Avoid
                # recording credential-bearing command output or remote URLs.
                with self.lock:
                    for root in self.roots:
                        self.results[root] = "failed"

    def close(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)
