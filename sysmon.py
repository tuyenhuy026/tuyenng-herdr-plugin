#!/usr/bin/env python3
"""Linux-only Herdr metadata reporter; optional bounded NVIDIA probe."""
import argparse
import calendar
import csv
import math
import contextlib
import dataclasses
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib

from agentgroups import AgentGroups
from gitmon import GitMonitor

METRICS = ("clock", "cpu", "ram", "swap", "disk", "load", "net", "gpu", "vram", "temp")
CALENDAR_KEYS = tuple(f"sys_calendar_{i}" for i in range(8))
KEYS = tuple("sys_" + m for m in METRICS) + CALENDAR_KEYS + (
    "sys_gpu_vram", "sys_storage", "sys_activity",
    "sys_cpu_gpu", "sys_ram_vram", "sys_swap_load",
)
# Herdr permits 16 metadata keys per request. Publish just the displayed
# fields plus the legacy digital clock to keep one RPC per sampling cycle.
PUBLISH_KEYS = CALENDAR_KEYS + ("sys_clock", "sys_cpu_gpu", "sys_ram_vram",
                                "sys_swap_load", "sys_temp", "sys_disk", "sys_net")
SOURCE = "sysmon"
GIB = 1024 ** 3
RPC_TIMEOUT = 2.0
RECHECK_SECONDS = 60
FAIL_LIMIT = 3


@dataclasses.dataclass(frozen=True)
class Config:
    interval_seconds: int = 10
    workspace_label: str = "~"
    network_interface: str = "auto"
    ping_enabled: bool = False
    ping_target: str = "1.1.1.1"
    ping_interval_seconds: int = 60
    ping_timeout_seconds: int = 2
    disk_path: str = "auto"
    bar_width: int = 8
    clock_format: str = "%a %d %B %Y %H:%M"
    clock_style: str = "analog_calendar"
    gpu_index: int = 0
    gpu_interval_seconds: int = 30
    temperature_interval_seconds: int = 30
    temperature_bar_max_c: int = 100
    show_unavailable: bool = True
    agent_groups: str = "off"
    git_status_enabled: bool = True
    git_status_interval_seconds: int = 15
    git_status_timeout_seconds: int = 3
    git_auto_fetch: bool = False
    git_fetch_interval_seconds: int = 300
    git_fetch_timeout_seconds: int = 15
    github_status_enabled: bool = False
    github_status_interval_seconds: int = 300
    github_status_timeout_seconds: int = 10
    metrics: tuple = METRICS

    @property
    def ttl_ms(self):
        return max(30, 3 * self.interval_seconds) * 1000

    @classmethod
    def load(cls, path):
        if not path.exists():
            return cls()
        with path.open("rb") as f:
            values = tomllib.load(f)
        unknown = set(values) - {f.name for f in dataclasses.fields(cls)}
        if unknown:
            raise ValueError("Unknown configuration keys: " + ", ".join(sorted(unknown)))
        obj = cls(**values)
        for name, low, high in (("interval_seconds", 1, 300), ("bar_width", 0, 16),
                                ("ping_interval_seconds", 10, 3600), ("ping_timeout_seconds", 1, 10),
                                ("gpu_index", 0, 255), ("gpu_interval_seconds", 10, 600),
                                ("temperature_interval_seconds", 10, 600),
                                ("temperature_bar_max_c", 50, 150),
                                ("git_status_interval_seconds", 5, 600),
                                ("git_status_timeout_seconds", 1, 10),
                                ("git_fetch_interval_seconds", 60, 86400),
                                ("git_fetch_timeout_seconds", 1, 120),
                                ("github_status_interval_seconds", 60, 86400),
                                ("github_status_timeout_seconds", 1, 120)):
            v = getattr(obj, name)
            if type(v) is not int or not low <= v <= high:
                raise ValueError(f"{name} must be an integer in {low}..{high}")
        for name in ("workspace_label", "network_interface", "disk_path", "clock_format"):
            v = getattr(obj, name)
            if not isinstance(v, str) or not v.strip() or "\x00" in v:
                raise ValueError(f"{name} must be a nonempty string")
        if obj.clock_style not in ("analog_calendar", "digital"):
            raise ValueError("clock_style must be analog_calendar or digital")
        if obj.agent_groups not in ("off", "grouped", "focus"):
            raise ValueError("agent_groups must be off, grouped or focus")
        if type(obj.git_status_enabled) is not bool:
            raise ValueError("git_status_enabled must be a boolean")
        if type(obj.git_auto_fetch) is not bool:
            raise ValueError("git_auto_fetch must be a boolean")
        if type(obj.github_status_enabled) is not bool:
            raise ValueError("github_status_enabled must be a boolean")
        if type(obj.ping_enabled) is not bool:
            raise ValueError("ping_enabled must be a boolean")
        if not isinstance(obj.ping_target, str):
            raise ValueError("ping_target must be a literal IPv4 or IPv6 address")
        try:
            ipaddress.ip_address(obj.ping_target)
        except ValueError as exc:
            raise ValueError("ping_target must be a literal IPv4 or IPv6 address") from exc
        if type(obj.show_unavailable) is not bool:
            raise ValueError("show_unavailable must be a boolean")
        if not isinstance(obj.metrics, (list, tuple)) or any(
            not isinstance(m, str) or m not in METRICS for m in obj.metrics
        ) or len(set(obj.metrics)) != len(obj.metrics):
            raise ValueError("metrics must be an array of unique supported metric names")
        return dataclasses.replace(obj, metrics=tuple(obj.metrics))


class TransportError(Exception):
    pass


class RpcError(Exception):
    pass


def rpc(path, method, params=None):
    payload = {"id": "sysmon", "method": method, "params": params or {}}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(RPC_TIMEOUT)
            sock.connect(path)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            with sock.makefile("rb") as reader:
                line = reader.readline(4 * 1024 * 1024 + 1)
        if not line.endswith(b"\n") or len(line) > 4 * 1024 * 1024:
            raise ValueError("missing or oversized response")
        response = json.loads(line)
        if not isinstance(response, dict) or response.get("id") != "sysmon":
            raise ValueError("unexpected response id")
    except (OSError, ValueError) as exc:
        raise TransportError(f"{method}: {exc}") from exc
    if response.get("error") is not None:
        error = response["error"]
        if isinstance(error, dict):
            error = error.get("code", "error")
        raise RpcError(f"{method}: {error}")
    result = response.get("result")
    if not isinstance(result, dict):
        raise TransportError(f"{method}: invalid result")
    return result


def report(path, workspace_id, tokens, ttl_ms=None):
    params = {"workspace_id": workspace_id, "source": SOURCE, "tokens": tokens}
    if ttl_ms is not None:
        params["ttl_ms"] = ttl_ms
    return rpc(path, "workspace.report_metadata", params)


def clear(path, workspace_id):
    if workspace_id:
        with contextlib.suppress(TransportError, RpcError):
            report(path, workspace_id, dict.fromkeys(PUBLISH_KEYS))


def find_workspace(path, label):
    workspaces = rpc(path, "workspace.list").get("workspaces", [])
    if not isinstance(workspaces, list):
        raise TransportError("workspace.list: invalid workspaces")
    matches = [w["workspace_id"] for w in workspaces
               if isinstance(w, dict) and w.get("label") == label
               and isinstance(w.get("workspace_id"), str)]
    # Never attach to a different workspace or guess if the label is ambiguous.
    return (matches[0], None) if len(matches) == 1 else (
        None, f"Workspace {label!r} {'not found' if not matches else 'is ambiguous'}")


def read_cpu():
    with open("/proc/stat", encoding="ascii") as f:
        parts = f.readline().split()
    if parts[0] != "cpu" or len(parts) < 9:
        raise ValueError("Invalid /proc/stat")
    v = list(map(int, parts[1:9]))
    return sum(v), v[3] + v[4]


def cpu_percent(before, after):
    total = after[0] - before[0]
    idle = after[1] - before[1]
    if total <= 0 or idle < 0:
        return None
    return min(100.0, max(0.0, 100.0 * (1.0 - idle / total)))


def read_memory():
    values = {}
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            name, _, rest = line.partition(":")
            if name in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                values[name] = int(rest.split()[0]) * 1024
    return (max(0, values["MemTotal"] - values["MemAvailable"]), values["MemTotal"],
            max(0, values["SwapTotal"] - values["SwapFree"]), values["SwapTotal"])


def read_interfaces():
    result = {}
    with open("/proc/net/dev", encoding="ascii") as f:
        for line in f:
            if ":" in line:
                name, data = line.split(":", 1)
                fields = data.split()
                if len(fields) >= 16:
                    result[name.strip()] = (int(fields[0]), int(fields[8]))
    return result


def choose_interface(configured, interfaces):
    if configured != "auto":
        return configured
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            routes = [line.split() for line in f.readlines()[1:]]
        defaults = [(int(r[6]), r[0]) for r in routes if len(r) >= 7
                    and r[1] == "00000000" and int(r[3], 16) & 1 and r[0] in interfaces]
        if defaults:
            return min(defaults)[1]
    except (OSError, ValueError):
        pass
    return "eth0" if "eth0" in interfaces else next((i for i in sorted(interfaces) if i != "lo"), None)


def net_rates(before, after, elapsed):
    if before is None or after is None or elapsed <= 0:
        return None
    if after[0] < before[0] or after[1] < before[1]:
        return None
    return ((after[0] - before[0]) / elapsed, (after[1] - before[1]) / elapsed)


def bar(pct, width):
    n = max(0, min(width, round(pct * width / 100)))
    return "\u2588" * n + "\u2591" * (width - n)


def usage(label, used, total, width):
    pct = 100 * used / total if total > 0 else 0
    graph = bar(pct, width) + " " if width else ""
    return f"{label:4} {graph}{used / GIB:.1f}/{total / GIB:.0f}G"


def speed(value):
    for scale, unit in ((1024 ** 3, "G"), (1024 ** 2, "M")):
        if value >= scale:
            return f"{value / scale:.1f}{unit}"
    return f"{value / 1024:.0f}K"


def ping_label(returncode, output):
    if returncode == 1:
        return "P:TO"  # no echo reply (including unreachable)
    if returncode != 0:
        return "P:N/A"
    match = re.search(r"\btime([=<])([0-9]+(?:\.[0-9]+)?)\s*ms\b", output)
    if not match:
        return "P:N/A"
    operator, value = match.groups()
    ms = float(value)
    if not math.isfinite(ms):
        return "P:N/A"
    if operator == "<":
        return f"P:<{value}ms"
    return f"P:{ms:.1f}ms" if ms < 10 else f"P:{ms:.0f}ms"


class PingProbe:
    """One short-lived ICMP child, no thread or blocking wait in sample()."""
    def __init__(self, config):
        self.config = config
        self.process = None
        self.next = float("-inf")
        self.deadline = 0.0
        self.value = "P:..."

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=0.2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                if process.stdout is not None:
                    process.stdout.close()

    def sample(self, now):
        if self.process is not None:
            code = self.process.poll()
            if code is not None:
                process, self.process = self.process, None
                try:
                    output, _ = process.communicate()
                    self.value = ping_label(code, output)
                except (OSError, subprocess.TimeoutExpired):
                    self.value = "P:N/A"
                finally:
                    if process.stdout is not None:
                        process.stdout.close()
            elif now >= self.deadline:
                # iputils enforces -w; this also prevents overlapping hung probes.
                self.close()
                self.value = "P:TO"
        if self.process is None and now >= self.next:
            cfg = self.config
            self.next = now + cfg.ping_interval_seconds
            self.deadline = now + cfg.ping_timeout_seconds + 1
            binary = shutil.which("ping")
            if binary is None:
                self.value = "P:N/A"
            else:
                try:
                    self.process = subprocess.Popen(
                        [binary, "-n", "-c", "1", "-W", str(cfg.ping_timeout_seconds),
                         "-w", str(cfg.ping_timeout_seconds), "--", cfg.ping_target],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, encoding="utf-8", errors="replace", env=dict(os.environ, LC_ALL="C"),
                    )
                except OSError:
                    self.value = "P:N/A"
        return self.value


# A 16x16 dot raster, encoded as 8x4 Unicode Braille characters. The
# half-height terminal cell aspect ratio makes the clock face nearly circular.
def analog_clock(when):
    pixels = set()
    cx = cy = 7.5
    for y in range(16):
        for x in range(16):
            if 6.6 <= math.hypot(x - cx, y - cy) <= 7.7:
                pixels.add((x, y))
    for value, period, radius in ((when.hour % 12 + when.minute / 60, 12, 4),
                                  (when.minute, 60, 6)):
        angle = 2 * math.pi * value / period
        for step in range(radius * 3 + 1):
            r = step / 3
            pixels.add((round(cx + r * math.sin(angle)), round(cy - r * math.cos(angle))))
    bits = ((1, 8), (2, 16), (4, 32), (64, 128))
    return ["".join(chr(0x2800 + sum(bits[dy][dx] for dy in range(4) for dx in range(2)
                 if (x + dx, y + dy) in pixels)) for x in range(0, 16, 2))
            for y in range(0, 16, 4)]


def calendar_lines(when):
    # One token per physical row: no ANSI escapes, tabs, or embedded newlines.
    # 8 rows maximum, 30 columns maximum with a Monday-first calendar.
    # A two-digit day plus '*' occupies one 3-column cell; '*' marks today.
    month = f"{when.strftime('%B')} {when.year}"
    dial = analog_clock(when)
    weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(when.year, when.month)
    left = [when.strftime("%H:%M").center(8)] + dial + [f"{when.day:02d}/{when.month:02d}".center(8), " " * 8, " " * 8]
    right = [month.center(21), "Mo Tu We Th Fr Sa Su "]
    for week in weeks:
        right.append("".join(f"{d:2d}{'*' if d == when.day else ' '}" if d else "   " for d in week))
    # Herdr trims metadata values. Braille blank preserves leading columns.
    result = []
    for i, line in enumerate(right):
        row = (left[i] + " " + line).rstrip()
        leading = len(row) - len(row.lstrip(" "))
        result.append("\u2800" * leading + row[leading:])
    return result


def optional_number(value):
    try:
        number = float(value.strip())
    except (ValueError, AttributeError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def read_nvidia(index):
    # WSL may expose nvidia-smi outside PATH. Query only one GPU, once per
    # slower hardware interval; do not initialize CUDA or spawn PowerShell.
    binary = shutil.which("nvidia-smi")
    if not binary and os.access("/usr/lib/wsl/lib/nvidia-smi", os.X_OK):
        binary = "/usr/lib/wsl/lib/nvidia-smi"
    if not binary:
        return (None, None, None, None)
    try:
        output = subprocess.run([binary, f"--id={index}",
            "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits"], capture_output=True, text=True,
            timeout=2, check=True).stdout
        row = next(csv.reader(output.splitlines()), [])
        if len(row) != 4:
            return (None, None, None, None)
        pct, used, total, temp = map(optional_number, row)
        if pct is not None and pct > 100:
            pct = None
        if total is None or total <= 0 or used is None or used > total:
            used = total = None
        if temp is not None and temp > 150:
            temp = None
        return (pct, used, total, temp)
    except (OSError, subprocess.SubprocessError, ValueError):
        return (None, None, None, None)


def read_cpu_temperature(hwmon_root=Path("/sys/class/hwmon"), thermal_root=Path("/sys/class/thermal")):
    # Only CPU-labelled sensors. Never mistake a GPU, disk or ACPI zone for CPU.
    values = []
    def add(path):
        try:
            degrees = int(path.read_text().strip()) / 1000
            if -20 <= degrees <= 150:
                values.append(degrees)
        except (OSError, ValueError):
            pass
    for hw in hwmon_root.glob("hwmon*"):
        try:
            name = (hw / "name").read_text().strip().lower()
        except OSError:
            continue
        if name not in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal"):
            continue
        for sensor in hw.glob("temp*_input"):
            add(sensor)
    for zone in thermal_root.glob("thermal_zone*"):
        try:
            kind = (zone / "type").read_text().strip().lower()
        except OSError:
            continue
        if kind in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "cpu", "soc_thermal_cpu"):
            add(zone / "temp")
    return max(values, default=None)


def human_size(value):
    """IEC units, rounded upward like df -h; use actual available bytes."""
    value = max(0, value)
    unit = 0
    while value >= 1024 and unit < 6:
        value /= 1024
        unit += 1
    if unit == 0:
        return str(math.ceil(value)) + "B"
    rounded = math.ceil(value * 10) / 10 if value < 10 else math.ceil(value)
    if rounded >= 1024 and unit < 6:
        return "1.0" + "KMGTPE"[unit]
    return (f"{rounded:.1f}" if rounded < 10 else f"{rounded:.0f}") + "KMGTPE"[unit - 1]


def is_wsl():
    return "microsoft" in os.uname().release.lower() or bool(os.environ.get("WSL_DISTRO_NAME"))


def disk_location(configured):
    """Resolve the monitored filesystem, and never mistake an unmounted drive for C:."""
    wsl = is_wsl()
    path = configured
    if path == "auto":
        path = "/mnt/c" if wsl and os.path.ismount("/mnt/c") else "/"
    drive = re.match(r"^/mnt/([a-zA-Z])(?:/|$)", path) if wsl else None
    if drive:
        label = drive.group(1).upper() + ":"
        mount = "/mnt/" + drive.group(1)
        return (path if os.path.ismount(mount) else None), label
    return path, ("WSL" if wsl else "/") if path == "/" else "FS"


def disk_text(disk, label=None):
    prefix = "DISK " + label if label else "DISK"
    return f"{prefix} U:{human_size(disk.used)} T:{human_size(disk.total)} A:{human_size(disk.free)}"


def compact_bar(percent, width):
    """Eighth-block resolution keeps paired short meters useful."""
    units = max(0, min(width * 8, round(percent * width * 8 / 100)))
    full, part = divmod(units, 8)
    return "\u2588" * full + ("\u258f\u258e\u258d\u258c\u258b\u258a\u2589"[part - 1] if part else "") + "\u2591" * (width - full - bool(part))


def meter(label, text, pct=None):
    return (label, text, pct)


def paired_meters(left, right, max_width, budget=32):
    """Compose up to two meters within the sidebar's usable columns.

    Each side retains its own bar. Missing data is not drawn as zero.
    A lone meter can use the configured full width.
    """
    parts = [m for m in (left, right) if m is not None]
    if not parts:
        return None
    base = sum(len(label) + 1 + len(text) for label, text, _ in parts) + 2 * (len(parts) - 1)
    n = sum(pct is not None for _, _, pct in parts)
    width = min(max_width, max(0, (budget - base) // n - 1)) if n else 0
    return "  ".join(label + " " + (compact_bar(pct, width) + " " if pct is not None and width else "") + text
                     for label, text, pct in parts)


def capacity_meter(label, used, total):
    if total <= 0:
        return meter(label, "off")
    # Keep numeric labels compact at a 34-column sidebar width.
    u, t = used / GIB, total / GIB
    unit = "G"
    if t >= 1024:
        u, t, unit = u / 1024, t / 1024, "T"
    used_text = f"{u:.1f}" if u < 10 else f"{u:.0f}"
    total_text = f"{t:.1f}" if t < 10 and t != int(t) else f"{t:.0f}"
    return meter(label, f"{used_text}/{total_text}{unit}", 100 * used / total)


def load_average_meter(load, logical_cpus):
    """Normalize system-wide L1 against Linux-visible logical CPU capacity.

    The bar saturates at capacity, while the text preserves overload.
    This is a load ratio, not CPU utilization; I/O waits contribute too.
    """
    if not logical_cpus or logical_cpus <= 0:
        return meter("L1", f"{load:.2f}")
    return meter("L1", f"{load:.2f}/{logical_cpus}",
                 100 * max(0, load) / logical_cpus)


def temperature_meter(label, degrees, maximum, show_unavailable):
    if degrees is None:
        return meter(label, "N/A") if show_unavailable else None
    return meter(label, f"{degrees:.0f}\u00b0C", 100 * max(0, degrees) / maximum)


class Sampler:
    def __init__(self, config):
        self.config = config
        self.enabled = frozenset(config.metrics)
        self.prev_cpu = self.prev_net = None
        self.prev_time = None
        self.interface = None
        self.gpu_next = self.temp_next = float("-inf")
        self.gpu = (None, None, None, None)
        self.cpu_temp = None
        self.calendar_minute = None
        self.calendar_cache = []
        self.ping = PingProbe(config) if config.ping_enabled and "net" in self.enabled else None

    def close(self):
        if self.ping is not None:
            self.ping.close()

    def sample(self):
        now = time.monotonic()
        elapsed = now - self.prev_time if self.prev_time is not None else 0
        values = dict.fromkeys(KEYS)
        cfg = self.config
        if "clock" in self.enabled:
            when = datetime.datetime.now()
            values["sys_clock"] = when.strftime(cfg.clock_format)
            if cfg.clock_style == "analog_calendar":
                minute = when.replace(second=0, microsecond=0)
                if self.calendar_minute != minute:
                    self.calendar_cache = calendar_lines(when)
                    self.calendar_minute = minute
                values.update(zip(CALENDAR_KEYS, self.calendar_cache))
            else:
                values[CALENDAR_KEYS[0]] = values["sys_clock"]
        pct = None
        if "cpu" in self.enabled:
            try:
                current = read_cpu()
                pct = cpu_percent(self.prev_cpu, current) if self.prev_cpu else None
                self.prev_cpu = current
                if pct is not None:
                    graph = bar(pct, cfg.bar_width) + " " if cfg.bar_width else ""
                    values["sys_cpu"] = f"CPU  {graph}{pct:4.1f}%"
            except (OSError, ValueError, IndexError):
                self.prev_cpu = None
                values["sys_cpu"] = "CPU  unavailable"
        cpu_meter = ram_meter = swap_meter = load_meter = gpu_meter = vram_meter = None
        # CPU percentage is unknown on the first sample, not 0%.
        if "cpu" in self.enabled and values["sys_cpu"]:
            cpu_meter = meter("CPU", f"{pct:.0f}%", pct) if pct is not None else meter("CPU", "N/A")
        if self.enabled.intersection(("ram", "swap")):
            try:
                ru, rt, su, st = read_memory()
                if "ram" in self.enabled:
                    values["sys_ram"] = usage("RAM", ru, rt, cfg.bar_width)
                    ram_meter = capacity_meter("RAM", ru, rt)
                if "swap" in self.enabled:
                    values["sys_swap"] = usage("SWAP", su, st, cfg.bar_width)
                    swap_meter = capacity_meter("SWAP", su, st)
            except (OSError, ValueError, KeyError, IndexError):
                for name in self.enabled.intersection(("ram", "swap")):
                    values["sys_" + name] = name.upper() + "  unavailable"
                if "ram" in self.enabled:
                    ram_meter = meter("RAM", "N/A")
                if "swap" in self.enabled:
                    swap_meter = meter("SWAP", "N/A")
        if "disk" in self.enabled:
            path, label = disk_location(cfg.disk_path)
            try:
                if path is not None:
                    values["sys_disk"] = disk_text(shutil.disk_usage(path), label)
                else:
                    values["sys_disk"] = f"DISK {label} N/A"
            except OSError:
                values["sys_disk"] = f"DISK {label} N/A"
        if "load" in self.enabled:
            load = os.getloadavg()
            values["sys_load"] = "LOAD " + " ".join(f"{x:.2f}" for x in load)
            load_meter = load_average_meter(load[0], os.cpu_count())
        if "net" in self.enabled:
            try:
                interfaces = read_interfaces()
                iface = self.interface
                if iface not in interfaces:
                    iface = choose_interface(cfg.network_interface, interfaces)
                current = interfaces.get(iface)
                rates = net_rates(self.prev_net, current, elapsed) if iface == self.interface else None
                self.interface, self.prev_net = iface, current
                if rates is not None:
                    values["sys_net"] = f"NET  \u2193{speed(rates[0])} \u2191{speed(rates[1])}/s"
                elif current is None:
                    values["sys_net"] = "NET  unavailable"
            except (OSError, ValueError):
                self.prev_net = None
                values["sys_net"] = "NET  unavailable"
        if self.ping is not None:
            label = self.ping.sample(now)
            if label != "P:N/A" or cfg.show_unavailable:
                values["sys_net"] = (values["sys_net"] or "NET  \u2193-- \u2191--/s") + "  " + label
        if self.enabled.intersection(("gpu", "vram", "temp")) and now >= self.gpu_next:
            self.gpu = read_nvidia(cfg.gpu_index)
            self.gpu_next = now + cfg.gpu_interval_seconds
        if "temp" in self.enabled and now >= self.temp_next:
            self.cpu_temp = read_cpu_temperature()
            self.temp_next = now + cfg.temperature_interval_seconds
        pct, used, total, gpu_temp = self.gpu
        if "gpu" in self.enabled:
            if pct is not None:
                values["sys_gpu"] = f"GPU  {bar(pct, cfg.bar_width)} {pct:.0f}%" if cfg.bar_width else f"GPU {pct:.0f}%"
                gpu_meter = meter("GPU", f"{pct:.0f}%", pct)
            elif cfg.show_unavailable:
                values["sys_gpu"] = "GPU N/A"
                gpu_meter = meter("GPU", "N/A")
        if "vram" in self.enabled:
            if used is not None and total is not None:
                values["sys_vram"] = usage("VRAM", used * 1024**2, total * 1024**2, cfg.bar_width)
                vram_meter = capacity_meter("VRAM", used * 1024**2, total * 1024**2)
            elif cfg.show_unavailable:
                values["sys_vram"] = "VRAM N/A"
                vram_meter = meter("VRAM", "N/A")
        if "temp" in self.enabled:
            # WSL often has no CPU sensor. Reclaim its space for GPU temperature
            # without changing how other unavailable metrics are displayed.
            if self.cpu_temp is None:
                values["sys_temp"] = paired_meters(
                    None, temperature_meter("GPU TEMP", gpu_temp, cfg.temperature_bar_max_c,
                                            cfg.show_unavailable),
                    cfg.bar_width * 2)
            else:
                values["sys_temp"] = paired_meters(
                    temperature_meter("TCPU", self.cpu_temp, cfg.temperature_bar_max_c, False),
                    temperature_meter("TGPU", gpu_temp, cfg.temperature_bar_max_c, cfg.show_unavailable),
                    cfg.bar_width)
        values["sys_cpu_gpu"] = paired_meters(cpu_meter, gpu_meter, cfg.bar_width)
        values["sys_ram_vram"] = paired_meters(ram_meter, vram_meter, cfg.bar_width)
        values["sys_swap_load"] = paired_meters(swap_meter, load_meter, cfg.bar_width)
        self.prev_time = now
        # Herdr caps presentation values at 80 characters; never send ANSI.
        return {k: v[:80] if v is not None else None for k, v in values.items()}


class State:
    def __init__(self):
        self.socket = os.environ.get("HERDR_SOCKET_PATH")
        if not self.socket:
            raise ValueError("HERDR_SOCKET_PATH missing: invoke through Herdr plugin actions")
        config_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
        state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
        if not config_dir or not state_dir:
            raise ValueError("Missing Herdr plugin directories: invoke through Herdr")
        self.config_path = Path(config_dir) / "config.toml"
        # Plugins are registered globally; each Herdr session must get its own
        # lock and persistent stopped flag even if the state directory is shared.
        session_key = hashlib.sha256(os.fsencode(self.socket)).hexdigest()[:20]
        self.directory = Path(state_dir) / session_key
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = self.directory / "daemon.lock"
        self.control_lock = self.directory / "control.lock"
        self.paused = self.directory / "paused"
        self.error = self.directory / "last_error.txt"
        self.git_error = self.directory / "git_last_error.txt"
        self.agent_error = self.directory / "agent_groups_error.txt"

    def diagnostic(self, message, path=None):
        # Store only the latest error, only on change; never grow a log.
        path = self.error if path is None else path
        try:
            if not message:
                path.unlink(missing_ok=True)
            elif not path.exists() or path.read_text() != message[:500]:
                temp = path.with_suffix(".tmp")
                temp.write_text(message[:500], encoding="utf-8")
                temp.replace(path)
        except OSError:
            pass


def lock_fd(path, nonblocking=True):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def control(state):
    fd = lock_fd(state.control_lock, nonblocking=False)
    try:
        yield
    finally:
        os.close(fd)


def is_running(state):
    fd = lock_fd(state.lock)
    if fd is None:
        return True
    os.close(fd)
    return False


def start(state, automatic=False):
    with control(state):
        if automatic and state.paused.exists():
            print("System Monitor is paused; skipping startup")
            return 0
        fd = lock_fd(state.lock)
        if fd is None:
            if state.paused.exists():
                print("Stop pending; invoke start again once status reports stopped")
                return 1
            print("System Monitor is already running")
            return 0
        try:
            Config.load(state.config_path)  # fail visibly before spawning
            # Verify that this is a live Herdr session; do not spawn a server.
            rpc(state.socket, "ping")
            if not automatic:
                state.paused.unlink(missing_ok=True)
            state.diagnostic(None)
            state.diagnostic(None, state.git_error)
            state.diagnostic(None, state.agent_error)
            # Inherit the locked file descriptor. The parent returns quickly;
            # the daemon owns the kernel lock until it exits, with no pid kills.
            subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), "_run", str(fd)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, pass_fds=(fd,), start_new_session=True,
            )
            print("System Monitor started")
        finally:
            os.close(fd)
    return 0


def stop(state):
    with control(state):
        state.paused.touch(mode=0o600, exist_ok=True)
        if is_running(state):
            print("Stop requested; the monitor clears its rows and exits on its next cycle.")
        else:
            print("System Monitor is stopped")
    return 0


def status(state):
    with control(state):
        running = is_running(state)
        paused = state.paused.exists()
        print("System Monitor: " + ("stopping" if running and paused else
              "running" if running else "stopped (paused)" if paused else "stopped"))
        try:
            cfg = Config.load(state.config_path)
            print(f"Workspace: {cfg.workspace_label} | interval: {cfg.interval_seconds}s | TTL: {cfg.ttl_ms // 1000}s")
            print(f"Agent groups: {cfg.agent_groups}")
            if cfg.agent_groups != "off" and state.agent_error.exists():
                print("Agent groups diagnostic: " + state.agent_error.read_text(encoding="utf-8"))
            git_interval = f"{cfg.git_status_interval_seconds}s" if cfg.git_status_enabled else "disabled"
            print(f"Git monitor: {git_interval}")
            fetch_enabled = cfg.git_status_enabled and cfg.git_auto_fetch
            print(f"Git auto-fetch: {cfg.git_fetch_interval_seconds}s, timeout {cfg.git_fetch_timeout_seconds}s per remote" if fetch_enabled else "Git auto-fetch: disabled (local refs only)")
            github_enabled = cfg.git_status_enabled and cfg.github_status_enabled
            print(f"GitHub PR/Issues: {cfg.github_status_interval_seconds}s, timeout {cfg.github_status_timeout_seconds}s" if github_enabled else "GitHub PR/Issues: disabled")
            if cfg.git_status_enabled and state.git_error.exists():
                print("Git diagnostic: " + state.git_error.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Configuration error: {exc}")
        if state.error.exists():
            print("Last diagnostic: " + state.error.read_text(encoding="utf-8"))
    return 0


def run(state, fd):
    sampler = None
    git_monitor = None
    agent_groups = None
    target = None
    terminate = False

    def request_stop(*_):
        nonlocal terminate
        terminate = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        with contextlib.suppress(OSError):
            os.nice(10)
        cfg = Config.load(state.config_path)
        sampler = Sampler(cfg)
        if cfg.agent_groups != "off":
            agent_groups = AgentGroups(state.socket, rpc, cfg.agent_groups,
                                       lambda message: state.diagnostic(message, state.agent_error))
            agent_groups.start()
        if cfg.git_status_enabled:
            git_monitor = GitMonitor(state.socket, rpc, cfg.workspace_label,
                                     cfg.git_status_interval_seconds, cfg.git_status_timeout_seconds,
                                     lambda message: state.diagnostic(message, state.git_error),
                                     auto_fetch=cfg.git_auto_fetch,
                                     fetch_interval=cfg.git_fetch_interval_seconds,
                                     fetch_timeout=cfg.git_fetch_timeout_seconds,
                                     github_enabled=cfg.github_status_enabled,
                                     github_interval=cfg.github_status_interval_seconds,
                                     github_timeout=cfg.github_status_timeout_seconds)
            git_monitor.start()
        sampler.sample()  # seed CPU/network counters; no artificial first 0%
        time.sleep(min(1, cfg.interval_seconds))
        next_lookup = 0.0
        failures = 0
        while not terminate and not state.paused.exists():
            now = time.monotonic()
            try:
                if target is None or now >= next_lookup:
                    new_target, warning = find_workspace(state.socket, cfg.workspace_label)
                    if new_target != target:
                        clear(state.socket, target)
                    target = new_target
                    next_lookup = now + RECHECK_SECONDS
                    state.diagnostic(warning)
                if target:
                    sample = sampler.sample()
                    report(state.socket, target, {k: sample[k] for k in PUBLISH_KEYS}, cfg.ttl_ms)
                    state.diagnostic(None)
                else:
                    sampler.sample()  # keep counters warm while workspace is absent
                failures = 0
            except TransportError as exc:
                failures += 1
                next_lookup = 0.0
                state.diagnostic(str(exc))
                if failures >= FAIL_LIMIT:
                    break  # tolerate short live handoffs, but do not outlive the server
            except RpcError as exc:
                next_lookup = 0.0
                state.diagnostic(str(exc))
                failures = 0
            # One sleep per sampling cycle; NVIDIA probe runs at its own slower interval.
            time.sleep(max(0.0, cfg.interval_seconds - (time.monotonic() - now)))
    except Exception as exc:
        state.diagnostic(f"Monitor stopped: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if agent_groups is not None:
            agent_groups.close()
        if git_monitor is not None:
            git_monitor.close()
        if sampler is not None:
            sampler.close()
        clear(state.socket, target)
        os.close(fd)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("startup", "start", "stop", "status", "_run"))
    parser.add_argument("fd", nargs="?", type=int)
    args = parser.parse_args()
    try:
        state = State()
        if args.action == "_run":
            if args.fd is None:
                parser.error("internal _run requires inherited lock descriptor")
            return run(state, args.fd)
        if args.action in ("start", "startup"):
            return start(state, automatic=args.action == "startup")
        return stop(state) if args.action == "stop" else status(state)
    except (OSError, ValueError, TransportError, RpcError) as exc:
        print(f"System Monitor: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
