import datetime
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import sysmon

ROOT = Path(__file__).resolve().parents[1]


class FakeHerdr(socketserver.UnixStreamServer):
    def __init__(self, path):
        self.requests = []
        self.workspaces = [{"workspace_id": "w-home", "label": "~"},
                           {"workspace_id": "w-project", "label": "project"}]
        super().__init__(path, Handler)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        obj = json.loads(self.rfile.readline())
        self.server.requests.append(obj)
        method = obj["method"]
        if method == "ping":
            result = {"type": "pong"}
        elif method == "workspace.list":
            result = {"type": "workspace_list", "workspaces": self.server.workspaces}
        elif method == "workspace.report_metadata":
            if len(obj["params"]["tokens"]) > 16:
                self.wfile.write((json.dumps({"id": obj["id"], "error": {"code": "too_many_tokens"}}) + "\n").encode())
                return
            result = {"type": "workspace_metadata_reported"}
        else:
            self.wfile.write((json.dumps({"id": obj["id"], "error": {"code": "bad_method"}}) + "\n").encode())
            return
        self.wfile.write((json.dumps({"id": obj["id"], "result": result}) + "\n").encode())


class UnitTests(unittest.TestCase):
    def test_cpu(self):
        self.assertEqual(sysmon.cpu_percent((100, 40), (200, 65)), 75)
        self.assertIsNone(sysmon.cpu_percent((100, 40), (100, 40)))
        self.assertIsNone(sysmon.cpu_percent((100, 40), (80, 20)))

    def test_network(self):
        self.assertEqual(sysmon.net_rates((100, 200), (1100, 2200), 10), (100, 200))
        self.assertIsNone(sysmon.net_rates((100, 200), (0, 1), 10))
        self.assertIsNone(sysmon.net_rates(None, (0, 1), 10))

    def test_ping_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            self.assertFalse(sysmon.Config.load(p).ping_enabled)
            p.write_text('ping_enabled = true\nping_target = "2606:4700:4700::1111"\n')
            self.assertTrue(sysmon.Config.load(p).ping_enabled)
            for bad in ('ping_enabled = 1', 'ping_target = "-f"', 'ping_target = "example.org"',
                        'ping_timeout_seconds = 0', 'ping_interval_seconds = 1'):
                p.write_text(bad)
                with self.assertRaises(ValueError):
                    sysmon.Config.load(p)

    def test_ping_result_labels(self):
        for code, output, expected in (
            (0, "64 bytes: icmp_seq=1 ttl=55 time=23.42 ms", "P:23ms"),
            (0, "64 bytes: time=0.82 ms", "P:0.8ms"),
            (0, "64 bytes: time<1 ms", "P:<1ms"),
            (1, "100% packet loss", "P:TO"),
            (2, "permission denied", "P:N/A"),
            (0, "unexpected output", "P:N/A"),
        ):
            self.assertEqual(sysmon.ping_label(code, output), expected)

    def test_ping_optional_and_bounded(self):
        from unittest.mock import Mock
        child = Mock()
        child.poll.side_effect = [None, 0]
        child.communicate.return_value = ("time=23.42 ms", None)
        probe = sysmon.PingProbe(sysmon.Config(ping_enabled=True))
        with patch.object(sysmon.shutil, "which", return_value="/bin/ping"), \
             patch.object(sysmon.subprocess, "Popen", return_value=child) as popen:
            self.assertEqual(probe.sample(0), "P:...")
            self.assertEqual(probe.sample(1), "P:...")
            child.communicate.assert_not_called()
            self.assertEqual(probe.sample(10), "P:23ms")
            self.assertEqual(probe.sample(59), "P:23ms")
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0], ["/bin/ping", "-n", "-c", "1", "-W", "2", "-w", "2", "--", "1.1.1.1"])
            self.assertEqual(popen.call_args.kwargs["env"]["LC_ALL"], "C")
            probe.sample(60)
            self.assertEqual(popen.call_count, 2)
        self.assertIsNone(sysmon.Sampler(sysmon.Config()).ping)
        self.assertIsNone(sysmon.Sampler(sysmon.Config(ping_enabled=True, metrics=("cpu",))).ping)

    def test_ping_missing_and_timeout_cleanup(self):
        from unittest.mock import Mock
        probe = sysmon.PingProbe(sysmon.Config(ping_enabled=True))
        with patch.object(sysmon.shutil, "which", return_value=None):
            self.assertEqual(probe.sample(0), "P:N/A")
        child = Mock()
        child.poll.return_value = None
        with patch.object(sysmon.shutil, "which", return_value="/bin/ping"), \
             patch.object(sysmon.subprocess, "Popen", return_value=child):
            probe.sample(60)
            self.assertEqual(probe.sample(64), "P:TO")
            child.kill.assert_called_once()
            child.communicate.assert_called_once_with(timeout=0.2)
            self.assertIsNone(probe.process)

    def test_ping_network_row_and_disabled(self):
        cfg = sysmon.Config(ping_enabled=True, metrics=("net",), network_interface="eth0")
        sampler = sysmon.Sampler(cfg)
        with patch.object(sysmon, "read_interfaces", side_effect=[{"eth0": (10, 20)}, {"eth0": (1034, 2068)}]), \
             patch.object(sampler.ping, "sample", return_value="P:23ms"), \
             patch.object(sysmon.time, "monotonic", side_effect=[0.0, 1.0]):
            first = sampler.sample()
            second = sampler.sample()
        self.assertIn("P:23ms", first["sys_net"])
        self.assertEqual(second["sys_net"], "NET  \u21931K \u21912K/s  P:23ms")
        self.assertLessEqual(len(second["sys_net"]), 32)
        self.assertNotIn("sys_ping", sysmon.PUBLISH_KEYS)
        sampler = sysmon.Sampler(sysmon.Config(ping_enabled=True, metrics=("net",), show_unavailable=False))
        with patch.object(sampler.ping, "sample", return_value="P:N/A"), \
             patch.object(sysmon, "read_interfaces", return_value={}):
            self.assertNotIn("P:", sampler.sample()["sys_net"])

    def test_bars(self):
        self.assertEqual(sysmon.bar(50, 8), "\u2588" * 4 + "\u2591" * 4)
        self.assertEqual(len(sysmon.bar(200, 8)), 8)
        self.assertEqual(sysmon.bar(50, 0), "")
        self.assertIn("0.0/0G", sysmon.usage("SWAP", 0, 0, 8))

    def test_compact_meters_and_disk(self):
        from types import SimpleNamespace
        self.assertEqual(sysmon.compact_bar(50, 4), "\u2588\u2588\u2591\u2591")
        self.assertEqual(len(sysmon.compact_bar(24, 4)), 4)
        for a, b in [
            (sysmon.meter("CPU", "33%", 33), sysmon.meter("GPU", "24%", 24)),
            (sysmon.capacity_meter("RAM", 7.5 * sysmon.GIB, 27 * sysmon.GIB),
             sysmon.capacity_meter("VRAM", 3.4 * sysmon.GIB, 8 * sysmon.GIB)),
            (sysmon.capacity_meter("RAM", 128 * sysmon.GIB, 256 * sysmon.GIB),
             sysmon.capacity_meter("VRAM", 80 * sysmon.GIB, 96 * sysmon.GIB)),
            (sysmon.capacity_meter("SWAP", .6 * sysmon.GIB, 7 * sysmon.GIB), sysmon.meter("L1", "6.33")),
            (sysmon.temperature_meter("TCPU", 52, 100, True), sysmon.temperature_meter("TGPU", 47, 100, True)),
        ]:
            line = sysmon.paired_meters(a, b, 8)
            self.assertLessEqual(len(line), 32)
            for item in (a, b):
                self.assertIn(item[0], line)
                self.assertIn(item[1], line)
            for part, item in zip(line.split("  "), (a, b)):
                if item[2] is not None:
                    self.assertTrue(any(0x2580 <= ord(c) <= 0x259f for c in part))
        self.assertEqual(sysmon.paired_meters(sysmon.meter("TCPU", "N/A"), None, 8), "TCPU N/A")
        self.assertIsNone(sysmon.temperature_meter("TCPU", None, 100, False))
        disk = SimpleNamespace(total=1007 * sysmon.GIB, used=59.5 * sysmon.GIB, free=900 * sysmon.GIB)
        self.assertEqual(sysmon.disk_text(disk), "DISK U:60G T:1007G A:900G")

    def test_disk_location_auto_and_explicit(self):
        with patch.object(sysmon, "is_wsl", return_value=True), \
             patch.object(sysmon.os.path, "ismount", side_effect=lambda p: p == "/mnt/c"):
            self.assertEqual(sysmon.disk_location("auto"), ("/mnt/c", "C:"))
            self.assertEqual(sysmon.disk_location("/"), ("/", "WSL"))
            self.assertEqual(sysmon.disk_location("/mnt/c/project"), ("/mnt/c/project", "C:"))
            self.assertEqual(sysmon.disk_location("/mnt/d"), (None, "D:"))
        with patch.object(sysmon, "is_wsl", return_value=True), \
             patch.object(sysmon.os.path, "ismount", return_value=False):
            self.assertEqual(sysmon.disk_location("auto"), ("/", "WSL"))
            self.assertEqual(sysmon.disk_location("/mnt/c"), (None, "C:"))
        with patch.object(sysmon, "is_wsl", return_value=False):
            self.assertEqual(sysmon.disk_location("auto"), ("/", "/"))
        self.assertEqual(sysmon.Config().disk_path, "auto")

    def test_disk_wsl_host_capacity_and_missing_mount(self):
        from types import SimpleNamespace
        disk = SimpleNamespace(total=953 * sysmon.GIB, used=731 * sysmon.GIB, free=222 * sysmon.GIB)
        with patch.object(sysmon, "is_wsl", return_value=True), \
             patch.object(sysmon.os.path, "ismount", return_value=True), \
             patch.object(sysmon.shutil, "disk_usage", return_value=disk) as usage:
            values = sysmon.Sampler(sysmon.Config(metrics=("disk",))).sample()
            usage.assert_called_once_with("/mnt/c")
            self.assertEqual(values["sys_disk"], "DISK C: U:731G T:953G A:222G")
            self.assertLessEqual(len(values["sys_disk"]), 32)
        with patch.object(sysmon, "is_wsl", return_value=True), \
             patch.object(sysmon.os.path, "ismount", return_value=False), \
             patch.object(sysmon.shutil, "disk_usage") as usage:
            values = sysmon.Sampler(sysmon.Config(metrics=("disk",), disk_path="/mnt/c")).sample()
            usage.assert_not_called()
            self.assertEqual(values["sys_disk"], "DISK C: N/A")

    def test_load_meter_normalized_and_saturated(self):
        for load, expected in ((0, 0), (4, 25), (8, 50), (16, 100), (24, 150)):
            m = sysmon.load_average_meter(load, 16)
            self.assertEqual(m, ("L1", f"{load:.2f}/16", expected))
            line = sysmon.paired_meters(sysmon.capacity_meter("SWAP", .6 * sysmon.GIB, 7 * sysmon.GIB), m, 8)
            self.assertLessEqual(len(line), 32)
            self.assertIn(m[1], line)
            self.assertTrue(any(0x2580 <= ord(c) <= 0x259f for c in line.split("  ")[-1]))
        self.assertEqual(sysmon.compact_bar(150, 4), sysmon.compact_bar(100, 4))
        self.assertEqual(sysmon.load_average_meter(6.33, None), ("L1", "6.33", None))
        with patch.object(sysmon.os, "cpu_count", return_value=16),              patch.object(sysmon.os, "getloadavg", return_value=(6.33, 5.11, 4.56)):
            values = sysmon.Sampler(sysmon.Config(metrics=("load",))).sample()
        self.assertIn("6.33/16", values["sys_swap_load"])
        self.assertIn("LOAD 6.33 5.11 4.56", values["sys_load"])
        self.assertIsNone(values["sys_net"])

    def test_configuration(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            self.assertEqual(sysmon.Config.load(p).ttl_ms, 30000)
            p.write_text('interval_seconds = 20\nmetrics = ["cpu"]\n')
            self.assertEqual(sysmon.Config.load(p).ttl_ms, 60000)
            self.assertEqual(sysmon.Config.load(p).metrics, ("cpu",))
            for bad in ('interval_seconds = 0', 'bar_width = 17', 'metrics = ["unknown"]', 'clock_style = "invalid"', 'gpu_interval_seconds = 1', 'show_unavailable = "yes"', 'oops = true', 'interval_seconds = true'):
                p.write_text(bad)
                with self.assertRaises(ValueError):
                    sysmon.Config.load(p)

    def test_git_monitor_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            cfg = sysmon.Config.load(p)
            self.assertTrue(cfg.git_status_enabled)
            self.assertEqual(cfg.git_status_interval_seconds, 15)
            self.assertEqual(cfg.git_status_timeout_seconds, 3)
            p.write_text("git_status_enabled = false\ngit_status_interval_seconds = 30\n")
            self.assertFalse(sysmon.Config.load(p).git_status_enabled)
            self.assertEqual(sysmon.Config.load(p).git_status_interval_seconds, 30)
            for bad in ("git_status_enabled = 1", "git_status_interval_seconds = 0",
                        "git_status_timeout_seconds = 11"):
                p.write_text(bad)
                with self.assertRaises(ValueError):
                    sysmon.Config.load(p)

    def test_git_auto_fetch_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            cfg = sysmon.Config.load(p)
            self.assertFalse(cfg.git_auto_fetch)
            self.assertEqual(cfg.git_fetch_interval_seconds, 300)
            self.assertEqual(cfg.git_fetch_timeout_seconds, 15)
            p.write_text("git_auto_fetch = true\ngit_fetch_interval_seconds = 120\ngit_fetch_timeout_seconds = 10\n")
            cfg = sysmon.Config.load(p)
            self.assertTrue(cfg.git_auto_fetch)
            self.assertEqual(cfg.git_fetch_interval_seconds, 120)
            self.assertEqual(cfg.git_fetch_timeout_seconds, 10)
            for bad in ("git_auto_fetch = 1", "git_fetch_interval_seconds = 59",
                        "git_fetch_interval_seconds = 86401", "git_fetch_timeout_seconds = 0",
                        "git_fetch_timeout_seconds = 121"):
                p.write_text(bad)
                with self.assertRaises(ValueError):
                    sysmon.Config.load(p)

    def test_github_status_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            cfg = sysmon.Config.load(p)
            self.assertFalse(cfg.github_status_enabled)
            self.assertEqual(cfg.github_status_interval_seconds, 300)
            self.assertEqual(cfg.github_status_timeout_seconds, 10)
            p.write_text("github_status_enabled = true\ngithub_status_interval_seconds = 120\ngithub_status_timeout_seconds = 15\n")
            cfg = sysmon.Config.load(p)
            self.assertTrue(cfg.github_status_enabled)
            self.assertEqual(cfg.github_status_interval_seconds, 120)
            self.assertEqual(cfg.github_status_timeout_seconds, 15)
            for bad in ("github_status_enabled = 1", "github_status_interval_seconds = 59",
                        "github_status_timeout_seconds = 0"):
                p.write_text(bad)
                with self.assertRaises(ValueError):
                    sysmon.Config.load(p)

    def test_sample_and_disabled_metrics(self):
        cfg = sysmon.Config(metrics=("cpu", "ram", "swap", "disk", "load", "net", "clock"), network_interface="eth0")
        sampler = sysmon.Sampler(cfg)
        with patch.object(sysmon, "read_cpu", side_effect=[(100, 50), (200, 100)]), \
             patch.object(sysmon, "read_memory", return_value=(2 * sysmon.GIB, 8 * sysmon.GIB, 0, 0)), \
             patch.object(sysmon, "read_interfaces", side_effect=[{"eth0": (10, 20)}, {"eth0": (1034, 2068)}]), \
             patch.object(sysmon.time, "monotonic", side_effect=[0.0, 1.0]):
            first = sampler.sample()
            second = sampler.sample()
        self.assertIsNone(first["sys_cpu"])
        self.assertIn("50.0%", second["sys_cpu"])
        self.assertIn("2.0/8G", second["sys_ram"])
        self.assertIn("\u21931K \u21912K/s", second["sys_net"])
        self.assertNotIn("L1", second["sys_net"])
        self.assertIn("L1", second["sys_swap_load"])
        self.assertIn("A:", second["sys_disk"])
        self.assertNotIn("%", second["sys_disk"])
        self.assertIsNone(sysmon.Sampler(sysmon.Config(metrics=())).sample()["sys_swap_load"])
        self.assertTrue(all(v is None or len(v) <= 80 for v in second.values()))
        disabled = sysmon.Sampler(sysmon.Config(metrics=("clock",))).sample()
        self.assertTrue(disabled["sys_clock"])
        self.assertTrue(all(disabled[k] is None for k in sysmon.KEYS
                            if k not in ("sys_clock", *sysmon.CALENDAR_KEYS)))

    def test_calendar_month_width_and_today(self):
        for year in (2024, 2026, 2027):
            for month in range(1, 13):
                now = datetime.datetime(year, month, 8, 18, 29)
                lines = sysmon.calendar_lines(now)
                self.assertLessEqual(len(lines), 8)
                self.assertTrue(all(len(line) <= 30 for line in lines))
                self.assertTrue(all(line == line.strip() for line in lines))
                self.assertEqual(sum(line.count("*") for line in lines), 1)
                self.assertIn(now.strftime("%B"), lines[0])
                self.assertIn("18:29", lines[0])
                self.assertIn(" 8*", "\n".join(lines))
        self.assertNotEqual(sysmon.analog_clock(datetime.datetime(2026, 12, 8, 3, 0)),
                            sysmon.analog_clock(datetime.datetime(2026, 12, 8, 6, 0)))

    def test_nvidia_partial_support(self):
        with patch.object(sysmon.shutil, "which", return_value="/bin/nvidia-smi"), \
             patch.object(sysmon.subprocess, "run", return_value=subprocess.CompletedProcess([], 0,
                          "24, 1024, 8192, [Not Supported]\n", "")) as run:
            self.assertEqual(sysmon.read_nvidia(0), (24, 1024, 8192, None))
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            self.assertIn("--id=0", run.call_args.args[0])
        with patch.object(sysmon.shutil, "which", return_value="/bin/nvidia-smi"), \
             patch.object(sysmon.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 2)):
            self.assertEqual(sysmon.read_nvidia(0), (None, None, None, None))

    def test_temperature_cpu_sensors_only(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            for i, name, value in [(0, "coretemp", "53000"), (1, "amdgpu", "95000"),
                                    (2, "k10temp", "61000")]:
                hw = root / f"hwmon{i}"
                hw.mkdir()
                (hw / "name").write_text(name)
                (hw / "temp1_input").write_text(value)
            self.assertEqual(sysmon.read_cpu_temperature(root, root / "absent"), 61)
            self.assertIsNone(sysmon.read_cpu_temperature(root / "absent", root / "absent"))

    def test_hardware_interval_and_optional_fields(self):
        sampler = sysmon.Sampler(sysmon.Config(metrics=("gpu", "vram", "temp")))
        with patch.object(sysmon, "read_nvidia", return_value=(23, 2048, 8192, 57)) as gpu, \
             patch.object(sysmon, "read_cpu_temperature", return_value=None) as temp, \
             patch.object(sysmon.time, "monotonic", side_effect=[0, 10, 20, 30]):
            values = [sampler.sample() for _ in range(4)]
        self.assertEqual(gpu.call_count, 2)
        self.assertEqual(temp.call_count, 2)
        self.assertIn("GPU ", values[-1]["sys_cpu_gpu"])
        self.assertTrue(values[-1]["sys_cpu_gpu"].endswith("23%"))
        self.assertIn("2.0/8G", values[-1]["sys_ram_vram"])
        self.assertNotIn("TCPU", values[-1]["sys_temp"])
        self.assertTrue(values[-1]["sys_temp"].startswith("GPU TEMP "))
        self.assertEqual(len(values[-1]["sys_temp"].split()[2]), 16)
        self.assertTrue(values[-1]["sys_temp"].endswith("57\u00b0C"))
        self.assertIn("\u2588", values[-1]["sys_temp"])
        with patch.object(sysmon, "read_nvidia", return_value=(None, None, None, None)), \
             patch.object(sysmon, "read_cpu_temperature", return_value=None):
            values = sysmon.Sampler(sysmon.Config(metrics=("gpu", "vram", "temp"),
                                    show_unavailable=False)).sample()
        self.assertTrue(all(v is None for v in values.values()))

    def test_temperature_layout_tracks_sensor_availability(self):
        sampler = sysmon.Sampler(sysmon.Config(metrics=("temp",)))
        with patch.object(sysmon, "read_nvidia", return_value=(None, None, None, 33)), \
             patch.object(sysmon, "read_cpu_temperature", side_effect=[None, 52, None]), \
             patch.object(sysmon.time, "monotonic", side_effect=[0, 30, 60]):
            first, second, third = [sampler.sample()["sys_temp"] for _ in range(3)]
        self.assertEqual(first, "GPU TEMP " + sysmon.compact_bar(33, 16) + " 33\u00b0C")
        self.assertEqual(third, first)
        self.assertTrue(second.startswith("TCPU "))
        self.assertIn("52\u00b0C", second)
        self.assertIn("TGPU ", second)
        self.assertTrue(second.endswith("33\u00b0C"))
        self.assertLessEqual(max(map(len, (first, second, third))), 32)

    def test_temperature_layout_respects_bar_width_and_missing_gpu(self):
        for width in (0, 1, 8, 16):
            with self.subTest(width=width), \
                 patch.object(sysmon, "read_nvidia", return_value=(None, None, None, 33)), \
                 patch.object(sysmon, "read_cpu_temperature", return_value=None):
                row = sysmon.Sampler(sysmon.Config(metrics=("temp",), bar_width=width)).sample()["sys_temp"]
                self.assertLessEqual(len(row), 32)
                self.assertNotIn("TCPU", row)
                self.assertTrue(row.endswith("33\u00b0C"))
                if width == 0:
                    self.assertEqual(row, "GPU TEMP 33\u00b0C")
                else:
                    self.assertEqual(len(row.split()[2]), min(width * 2, 18))
        with patch.object(sysmon, "read_nvidia", return_value=(None, None, None, None)), \
             patch.object(sysmon, "read_cpu_temperature", return_value=52):
            row = sysmon.Sampler(sysmon.Config(metrics=("temp",))).sample()["sys_temp"]
            self.assertTrue(row.startswith("TCPU "))
            self.assertTrue(row.endswith("TGPU N/A"))
            row = sysmon.Sampler(sysmon.Config(metrics=("temp",), show_unavailable=False)).sample()["sys_temp"]
            self.assertNotIn("TGPU", row)

    def test_temperature_layout_when_both_sensors_unavailable(self):
        with patch.object(sysmon, "read_nvidia", return_value=(None, None, None, None)), \
             patch.object(sysmon, "read_cpu_temperature", return_value=None):
            row = sysmon.Sampler(sysmon.Config(metrics=("temp",))).sample()["sys_temp"]
            self.assertEqual(row, "GPU TEMP N/A")
            values = sysmon.Sampler(sysmon.Config(metrics=("temp",), show_unavailable=False)).sample()
            self.assertIsNone(values["sys_temp"])
            values = sysmon.Sampler(sysmon.Config(metrics=("gpu", "vram", "temp"))).sample()
            self.assertEqual(values["sys_cpu_gpu"], "GPU N/A")
            self.assertEqual(values["sys_ram_vram"], "VRAM N/A")

    def test_sidebar_limits(self):
        import tomllib
        layout = tomllib.loads((ROOT / "sidebar.example.toml").read_text())
        rows = layout["ui"]["sidebar"]["spaces"]["rows"]
        self.assertEqual(len(rows), 16)
        self.assertLessEqual(len(sysmon.PUBLISH_KEYS), 16)
        self.assertTrue(all(row[0]["token"][1:] in sysmon.PUBLISH_KEYS for row in rows[2:]))
        from gitmon import KEYS
        custom_git = {item["token"][1:] for row in rows for item in row
                      if isinstance(item, dict) and item["token"].startswith("$repo_")}
        self.assertEqual(custom_git, set(KEYS))
        self.assertTrue(all(len(row) <= 16 for row in rows))

    def test_lock(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "lock"
            fd = sysmon.lock_fd(path)
            try:
                self.assertIsNone(sysmon.lock_fd(path))
            finally:
                os.close(fd)
            second = sysmon.lock_fd(path)
            self.assertIsNotNone(second)
            os.close(second)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hsm-")
        self.root = Path(self.tmp.name)
        self.sock = str(self.root / "herdr.sock")
        self.server = FakeHerdr(self.sock)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "config.toml").write_text("interval_seconds = 1\n")
        self.env = dict(os.environ, HERDR_SOCKET_PATH=self.sock,
                        HERDR_PLUGIN_CONFIG_DIR=str(self.config),
                        HERDR_PLUGIN_STATE_DIR=str(self.root / "state"))
        self.alive = True

    def action(self, action):
        return subprocess.run([sys.executable, "-B", str(ROOT / "sysmon.py"), action],
                              env=self.env, capture_output=True, text=True, timeout=5)

    def wait_for(self, condition, timeout=7):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(.05)
        self.fail("Timed out waiting for condition")

    def reports(self):
        return [r["params"] for r in self.server.requests
                if r["method"] == "workspace.report_metadata"]

    def shutdown(self):
        if self.alive:
            self.server.shutdown()
            self.server.server_close()
            self.alive = False

    def tearDown(self):
        self.action("stop")
        self.wait_for(lambda: "stopped" in self.action("status").stdout, timeout=8)
        self.shutdown()
        self.tmp.cleanup()

    def test_rpc_schema_and_workspace_selection(self):
        self.assertEqual(sysmon.find_workspace(self.sock, "~"), ("w-home", None))
        self.assertIn("not found", sysmon.find_workspace(self.sock, "missing")[1])
        self.server.workspaces.append({"workspace_id": "other", "label": "~"})
        self.assertIn("ambiguous", sysmon.find_workspace(self.sock, "~")[1])
        with self.assertRaises(sysmon.RpcError):
            sysmon.rpc(self.sock, "nonexistent")

    def test_start_duplicate_stop_pause_and_restart(self):
        self.assertEqual(self.action("start").returncode, 0)
        self.wait_for(lambda: bool(self.reports()))
        self.assertIn("already running", self.action("start").stdout)
        first = self.reports()[0]
        self.assertEqual(first["workspace_id"], "w-home")
        self.assertEqual(first["source"], "sysmon")
        self.assertEqual(first["ttl_ms"], 30000)
        self.assertEqual(set(first["tokens"]), set(sysmon.PUBLISH_KEYS))
        self.assertIn("running", self.action("status").stdout)
        self.action("stop")
        self.wait_for(lambda: "stopped (paused)" in self.action("status").stdout)
        self.assertEqual(self.reports()[-1]["tokens"], dict.fromkeys(sysmon.PUBLISH_KEYS))
        self.assertIn("skipping startup", self.action("startup").stdout)
        self.assertEqual(self.action("start").returncode, 0)
        self.wait_for(lambda: self.reports()[-1]["tokens"]["sys_clock"] is not None)

    def test_server_loss_stops_daemon(self):
        self.assertEqual(self.action("startup").returncode, 0)
        self.wait_for(lambda: bool(self.reports()))
        self.shutdown()
        self.wait_for(lambda: "System Monitor: stopped" in self.action("status").stdout, timeout=8)
        self.assertIn("Last diagnostic", self.action("status").stdout)

    def test_absent_workspace_does_not_fall_back(self):
        self.server.workspaces = [{"workspace_id": "project", "label": "project"}]
        self.assertEqual(self.action("start").returncode, 0)
        self.wait_for(lambda: "not found" in self.action("status").stdout)
        self.assertFalse(self.reports())
        self.server.workspaces.append({"workspace_id": "new-home", "label": "~"})
        self.wait_for(lambda: bool(self.reports()))
        self.assertEqual(self.reports()[0]["workspace_id"], "new-home")


if __name__ == "__main__":
    unittest.main()
