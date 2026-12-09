# Herdr System Monitor & Developer Tools 0.4.1

Lightweight Linux/WSL plugin, Python 3.11+ standard library (tomllib), Herdr 0.8+ with workspace metadata and plugin startup support. No pip, root, systemd, web server, or agent hooks. Version 0.4.0 adds on-demand LazyGit and LazyVim without extra resident processes.

## Install

On the Herdr server (WSL), in a connected Herdr terminal:

```sh
herdr plugin install tuyenhuy026/tuyenng-herdr-plugin
herdr plugin action invoke herdr-system-monitor.start
```

Alternatively, clone and link for local development:

```sh
git clone https://github.com/tuyenhuy026/tuyenng-herdr-plugin.git ~/.local/share/herdr-system-monitor
herdr plugin link "$HOME/.local/share/herdr-system-monitor"
herdr plugin action invoke herdr-system-monitor.start
```

Replace only `[ui.sidebar.spaces]` in the Herdr client's configuration with [sidebar.example.toml](sidebar.example.toml). For a Mac client connecting to WSL, edit the Mac configuration and reload config. Keep agent sidebar and other configuration unchanged. Sidebar width 34+ recommended.

Stop any previous sysmon foreground script or systemd service if running, to avoid competing metadata updates. The original tokens expire by TTL. New server starts run the startup hook automatically; the first installation on an already-running server needs the explicit start action above. No restart is required.

## Upgrade

Stop the monitor and confirm status reports stopped before updating plugin files. For a linked checkout, run `git pull --ff-only` in that directory. For GitHub-installed plugins, use Herdr's plugin update mechanism. Start again. The v0.3.0 sidebar and plugin configurations are unchanged. L1 now displays its own bar relative to the number of logical CPUs visible to Linux, with numeric value `load/cpus`. The bar caps at 100% while the number can exceed CPU capacity. This is a load-average ratio, not CPU utilization. If CPU count is unavailable, show the raw L1 number without a bar. Version 0.3.2 adds opt-in ICMP ping and WSL-aware disk selection without changing the sidebar layout. Existing explicit disk_path settings are respected; change disk_path to "auto" (or "/mnt/c") to monitor Windows C:.

Version 0.3.3 automatically hides unavailable CPU temperature (common in WSL) and expands the GPU temperature meter to up to twice bar_width, capped by the existing 32-column budget. No configuration or sidebar changes are required. When a CPU sensor is available, the paired temperature layout returns automatically. Other metrics retain their existing show_unavailable behavior.

Version 0.4.0 adds four developer-tool actions; the plugin ID, system monitor settings and sidebar layout remain unchanged. Replace existing LazyGit/LazyVim keybindings with [devtools.keys.example.toml](devtools.keys.example.toml) if you want the new tools.

Version 0.4.1 fixes split-pane opening: Herdr requires target_pane_id without workspace_id for split panes, and workspace_id without target_pane_id/direction for dedicated tabs. Existing keybindings and configuration remain unchanged.

From 0.2.0, also replace the client's sidebar config with the new example and reload it, since row tokens changed.

## Optional config

```sh
herdr plugin config-dir herdr-system-monitor
```

Copy [config.example.toml](config.example.toml) to config.toml in the returned directory if you want overrides. Back up existing config first. The example equals the defaults; changes take effect on next plugin start.

- Clock: round Unicode Braille analog clock and full Monday-first monthly calendar, today marked with an asterisk; digital mode optional.
- CPU, RAM, swap, GPU utilization, VRAM, CPU and GPU temperature: individual fractional-block bars, paired to fit the sidebar.
- LOAD (L1): one-minute Linux load average divided by visible logical CPUs. The bar saturates at capacity but numeric load can exceed it; it includes uninterruptible I/O waits.
- Disk: used, total and available capacity (U/T/A), from filesystem statistics, IEC units with upward rounding; not an exact clone of GNU df formatting edge cases. Default disk_path is auto: Windows C: (/mnt/c) when mounted on WSL, otherwise Linux root. Explicit / selects the WSL virtual filesystem. The disk row identifies C:, WSL, /, or FS. An explicitly selected, unmounted Windows drive reports N/A rather than misleading root filesystem capacity.
- Network: RX/TX rates for the selected WSL interface, independent of load. Optional ping is disabled by default. Enable with ping_enabled = true; it sends one ICMP echo to ping_target (default 1.1.1.1) every 60s with a 2s timeout. The result is appended to NET as P:23ms (or P:TO for no reply, P:N/A if unavailable). Requires Linux iputils ping; no additional Python dependencies. Ping measures reachability/RTT to the selected IP, not API latency.
- Unavailable CPU temperature is hidden automatically. When only GPU temperature is displayed, it uses a wider `GPU TEMP` bar (up to twice bar_width within the sidebar budget). If CPU temperature is available, both temperature meters are shown as before. Other unavailable GPU/VRAM/temperature readings display N/A, not zero; show_unavailable can hide them. GPU index selects one NVIDIA GPU. Temperature scale is configurable, not a safety threshold.
- Remove any metric from the metrics array to hide it.

## Enable ping and select disk

Edit config.toml in the directory returned by `herdr plugin config-dir herdr-system-monitor`. Add or replace these top-level settings (do not duplicate keys):

```toml
disk_path = "auto"
ping_enabled = true
ping_target = "1.1.1.1"
ping_interval_seconds = 60
ping_timeout_seconds = 2
```

Use `df -h /mnt/c` to compare the C: row with Windows storage. If you prefer to monitor the Linux VHD filesystem, use `disk_path = "/"`. Test ping manually with `ping -n -c 1 -W 2 1.1.1.1`. If ping is missing, install the distribution's iputils-ping package only if you want this feature. It runs a short-lived child process; there is no additional daemon or RPC. The latest result is collected during the regular sample cycle.

## LazyGit / LazyVim

Optional: requires the existing `lazygit`, `nvim` (with your LazyVim configuration and remote server support), and `git` commands on the Herdr server's PATH. No jq, extra Neovim plugin, headless daemon, agent hooks or polling. Nothing is launched until you use an action.

Copy the four blocks in [devtools.keys.example.toml](devtools.keys.example.toml) into your Herdr config, **replacing** old bindings with the same keys, then run `herdr server reload-config`.

| Key | Action | Scope |
| --- | --- | --- |
| prefix+alt+g | lazygit-split | Open/close the right split in the current tab |
| prefix+shift+g | lazygit-tab | Open/focus a dedicated Git tab; toggle again in that tab to close |
| prefix+alt+v | lazyvim-split | Open/close the right split in the current tab |
| prefix+shift+v | lazyvim-tab | Open/focus a dedicated editor tab; toggle again in that tab to close |

The split belongs to the invoking tab, the dedicated tab is reused within the same workspace and resolved repository/worktree (directory for non-Git Neovim usage). The plugin opens a normal right split alongside the invoking pane, not a full-height sidebar across nested splits; Herdr controls split size. It prefers the live foreground working directory, validates Git roots with git rev-parse, and refuses to launch LazyGit without a valid repository. It does not initialize repositories or edit your LazyGit, LazyVim or Bash configuration.

LazyGit closes its tracked plugin pane; finish any Git operation and commit-message edits before toggling it off. LazyVim starts the normal UI with a private built-in Neovim server socket, not a headless daemon. Closing sends a normal `:qa` request to that editor after checking for modified buffers. Unsaved buffers keep the editor open with a warning. If its server is unavailable, the editor stays open; use `:qa` yourself. No forced editor quit. The plugin tracks only panes it opened, checks terminal identity and scope, and does not adopt manually opened or old third-party panes. A renamed/moved/restored pane may require manual closure; a timeout during pane creation can leave an untracked pane. Stale records and unused known sockets are pruned on later actions.

After verifying the new shortcuts, quit old tool panes normally and uninstall the old third-party plugin if desired:

```sh
herdr plugin uninstall herdr-lazygit
```

Your Lazygit customCommands (including AI commit generation) remain in its own config. Do not install another Neovim integration just to use these four actions.

## Operations

```sh
herdr plugin action invoke herdr-system-monitor.status
herdr plugin action invoke herdr-system-monitor.stop
herdr plugin action invoke herdr-system-monitor.start
```

Stop sets a persistent pause flag respected by the startup hook. Start clears it. The daemon clears its metadata and exits on its next cycle (plus bounded RPC/probe time). Wait until stopped before restarting; stop before disabling or unlinking. File lock prevents duplicate daemons per server socket. Daemon exits after three consecutive transport failures. A new Herdr server startup launches it again.

## Resources and hardware

- CPU/RAM/swap/disk/load/network sampled every 10s; direct Unix-socket RPC once per sample, workspace lookup every 60s. No recurring Herdr CLI subprocess.
- Clock/calendar generated only when minute changes. 16 configured sidebar rows and 15 metadata keys including legacy digital clock. CPU/GPU, RAM/VRAM, swap/L1 and available CPU/GPU temperatures paired to fit; a missing CPU temperature is omitted.
- NVIDIA GPU, VRAM and GPU temperature use one bounded nvidia-smi query every 30s (2s timeout). Fallback executable /usr/lib/wsl/lib/nvidia-smi. No CUDA initialization or driver installation.
- CPU temperature reads only CPU-labelled sysfs sensors; highest available value. WSL may not expose Windows host sensors. No PowerShell or Windows helper. CPU/RAM represent WSL Linux; disk refers to the chosen filesystem.
- Low CPU scheduling priority (nice +10), no growing logs/database. TTL removes old values after 30s by default. Actual overhead not measured on target WSL.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests use a simulated Herdr Unix socket, fake NVIDIA data, fake sensor files, simulated WSL mount selection and mocked ICMP probe results; live WSL/Herdr hardware and actual network RTT are not tested. Developer tools tests cover real temporary Git repositories/worktrees and mocked pane RPCs/Neovim quit requests; the live Herdr UI and real Neovim remote quit still require smoke testing.
