# Herdr System Monitor & Developer Tools 0.6.0

Lightweight Linux/WSL plugin, Python 3.11+ standard library (tomllib), Herdr 0.8+ with workspace metadata and plugin startup support. No pip, root, systemd, web server, or agent hooks. For optional workspace headings and automatic folding, see [Agent groups](#agent-groups-by-workspace-v060).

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

Version 0.5.0 adds read-only per-workspace Git monitoring, enabled by default. Existing system metrics, plugin ID and DevTools shortcuts are unchanged. Replace **only** the `[ui.sidebar.spaces]` section with [sidebar.example.toml](sidebar.example.toml) to show the new tokens. The Git summary shares the first calendar row, so the layout stays within 16 rows and the home calendar is unchanged.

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

## Agent groups by workspace (v0.6.0)

The Agents panel can show the workspace once above its agents. The number in brackets counts **all** agents in that workspace. The heading belongs to the first agent, so clicking it focuses that pane. Each visible agent keeps its own click target, status and tab.

```text
[3] asr-inference · 2 working
  ○ codex · idle · cod
  ◐ agy · working · gmi
  ◐ claude · working · cc
[2] api · 1 blocked
  ○ codex · idle · cod
  ● claude · blocked · cc
```

This compact example omits task titles. The supplied layout keeps them on a second line when available.

| Server setting | Agents shown |
| --- | --- |
| `agent_groups = "off"` | Default. Leaves Herdr's view alone and starts no extra worker. |
| `agent_groups = "grouped"` | All agents, in workspace order, with one heading per workspace. |
| `agent_groups = "focus"` | All agents in the current workspace. Other workspaces show their first agent plus any `blocked` or unseen `done` agents. Selecting a workspace expands it automatically. |

### Enable or change modes

1. On the **server**, stop System Monitor and wait for the status line to say stopped. For a GitHub-managed install on Herdr 0.9.4+, run `herdr plugin update herdr-system-monitor` once the new version is on your installed ref. For a linked checkout, update the checkout instead.

   ```sh
   herdr plugin action invoke herdr-system-monitor.stop
   herdr plugin action invoke herdr-system-monitor.status
   herdr plugin config-dir herdr-system-monitor
   ```

2. In `config.toml` in the printed plugin directory, add or edit the **top-level** setting `agent_groups = "grouped"` or `agent_groups = "focus"`. Preserve your other settings. Start the monitor and check its status.

   ```sh
   herdr plugin action invoke herdr-system-monitor.start
   herdr plugin action invoke herdr-system-monitor.status
   ```

3. On the **client** rendering the TUI (e.g. Mac when attached to WSL), back up `~/.config/herdr/config.toml`. Replace only `[ui.sidebar.agents]` and its `rows_by_agent` overrides with [agents.example.toml](agents.example.toml) for Herdr 0.9+. Keep the Spaces layout and keybindings. Reload the client configuration. For one line per agent, comment out the `["terminal_title_stripped"]` row.

   For Herdr 0.8 or a minimal configuration, use this layout instead.

   ```toml
   [ui.sidebar.agents]
   row_gap = 0
   rows = [
     ["$sys_agent_group"],
     ["state_icon", "$harness_logo", "agent", "state_text", "tab"],
     ["terminal_title_stripped"]
   ]
   ```

   To keep custom colors, insert `["$sys_agent_group"]` as the first row of **each** agent layout, set `row_gap = 0`, remove the repeated `workspace` token and move `tab` up beside the state. Missing tokens such as Radar's optional `$harness_logo` disappear.

Herdr supports one [agent view](https://herdr.dev/tui/docs/socket-api/#agent-view-queries) per server. If another view is active at startup, grouping reports the owner in the status action and leaves that view in place. For Radar, set its Agents panel to **Herdr** and order to **off** in Radar settings before editing the client layout. Keep the custom rows outside Radar's managed blocks. If your panel already says `grouped` with Herdr's native sorting, there is no Radar order to disable.

While grouping is active the panel label is `groups` or `focus`. Herdr uses the same projection for agent navigation and mobile lists. Only the expanded desktop sidebar renders custom headings. Agent processes, notifications and workspace order are unchanged. To undo, stop the monitor, restore your previous client rows, set `agent_groups = "off"`, then start the monitor and reload the client.

The worker polls `agent.list` and, when agents exist, `workspace.list` every three seconds. It groups by workspace ID, including the home workspace, and adds IDs to duplicate labels. It patches only `sys_agent_group` and `sys_agent_child` on changed panes or for a 15-second refresh. It runs inside System Monitor even with Git monitoring disabled. Stopping releases only this plugin's view and clears its metadata. If the worker disappears, the 45-second token expiry makes folded agents visible again.

## Workspace Git Monitor

The branch row displays colored ahead/behind counts from the local upstream ref; the next row displays the working-tree summary. Example:

```text
asr-inference
  develop · ↑2 · ↓3
  M:4 · S:2 · ?:1
voice-engine
  master
  !:2 · No upstream
voice-agent
  master
  ✓ Clean · Synced
```

| Token | Meaning |
| --- | --- |
| M:n | Tracked paths with unstaged changes |
| S:n | Paths with staged changes |
| ?:n | Individual untracked files (ignored files excluded) |
| !:n | Unmerged/conflicting paths |
| ↑n / ↓n | Commits ahead of / behind the locally known upstream |
| ✓ Clean | No staged, unstaged, untracked or conflicting changes |
| Synced | Clean and equal to the locally known upstream |
| No commits | HEAD has no initial commit |
| No upstream | No configured/resolved tracking branch |
| Detached / Upstream N/A | Detached HEAD or upstream comparison unavailable |
| Git N/A / Multiple repos | Known checkout cannot be scanned, or no unique repo can be selected |

A partially staged file can contribute to both M and S. Renames count as one path. Zero counters are omitted. Conflict paths are counted separately from M/S. Herdr may truncate long rows at narrow sidebar widths.

```toml
git_status_enabled = true
git_status_interval_seconds = 15
git_status_timeout_seconds = 3
# Optional remote tracking (v0.5.1)
git_auto_fetch = false
git_fetch_interval_seconds = 300
git_fetch_timeout_seconds = 15
# Optional GitHub open PRs and issues (v0.5.1)
github_status_enabled = false
github_status_interval_seconds = 300
github_status_timeout_seconds = 10
```

These are optional top-level settings in the plugin config (not the Herdr client config). They take effect on the next monitor start. A single worker thread in the existing daemon scans only open workspaces, excludes the configured home workspace, uses Herdr checkout paths when present, and otherwise resolves a unique Git root from the active tab or workspace panes. It deduplicates scans by checkout root, not shared .git directory (distinct worktrees have different working trees). Git calls are sequential and bounded by a per-command timeout, with no overlapping scans. A new cycle starts 15s after the previous one completes by default. Git metadata uses its own source and TTL (45s by default), so stale results expire if monitoring stops. No extra process runs persistently.

Git status is read-only (optional index locks and lazy-fetch disabled). Ahead/behind and Synced compare locally known remote-tracking refs. By default, refresh refs manually or with LazyGit. With git_auto_fetch enabled, the optional fetch worker refreshes them in the background. No automatic pull, merge, rebase or push. Git output contains no file names in the sidebar. Disable with git_status_enabled = false; to keep native ahead/behind display when disabled, restore the second sidebar row to ["branch", "git_status"]. The updated layout uses custom ahead/behind tokens instead of the native token to avoid duplicate counters and show data even for grouped worktrees.

### Optional Auto Fetch (v0.5.1)

Set git_auto_fetch = true in the plugin config and restart the monitor. It requires git_status_enabled = true. A separate worker thread in the existing process refreshes only repositories discovered in open workspaces (excluding the home workspace), starting after the first status scan. Linked worktrees sharing a common Git directory are fetched once per interval, using one representative checkout's remote configuration. Separate clones remain independent. Fetches are sequential; the default interval is 300 seconds after each repository's attempt completes (checked at status-scan cadence). The interval accepts 60–86400 seconds. Timeout is per remote (default 15 seconds, range 1–120). Failed attempts retry at the next interval, not every status scan. An in-progress fetch can complete after its workspace closes.

Only configured branch-to-remote-tracking refspecs (refs/heads/... to refs/remotes/...) are accepted, including negative branch refspecs. Nonstandard mappings such as mirrors or local branch destinations are skipped and reported as failures. Fetch preserves local branches, index, working files and FETCH_HEAD; tags, pruning, recursive submodule fetches and automatic maintenance are disabled. Fetch updates objects and remote-tracking refs, and uses configured credentials/transport without prompting; private repositories require working noninteractive authentication. Timeout and monitor shutdown cancel the fetch process group. No extra daemon or dependencies. Fetch failed / Fetch timeout replaces the normal sync label when applicable; counts still reflect the last locally known refs. For unborn/detached branches or missing upstream, their original explanatory labels take precedence; see Git diagnostic in the status action. The existing sidebar config and shortcuts do not need changes.

### Optional GitHub PR / Issue Monitor (v0.5.1)

Set github_status_enabled = true and git_status_enabled = true in plugin config.toml. This feature is independent of git_auto_fetch. It requires GitHub CLI (`gh`) in the Herdr server PATH and an existing authenticated session with permission to read the repositories. Check with `gh auth status --hostname github.com`; if necessary use `gh auth login --hostname github.com`. No token is stored by the plugin.

The worker resolves GitHub repository names from clone URLs (HTTPS or standard SSH, including SSH over port 443). It prefers a GitHub origin, otherwise a unique GitHub remote. Forks therefore show the origin fork's counts, not the upstream project's counts. Ambiguous remotes are not guessed. Non-GitHub repositories have no GitHub row. GitHub Enterprise/custom SSH aliases are not supported by this resolver unless Git URL rewriting resolves them to a supported clone URL.

The additional row uses `PR:n` for all open pull requests (including drafts), and `I:n` for all open issues, across the repository, not just the current branch. Zero is displayed only after a successful API response. One read-only GraphQL query per unique owner/repository per interval counts both; no file content, PR titles or issue descriptions are fetched. The default interval is 300 seconds after an attempt (checked at status-scan cadence), configurable from 60 to 86400 seconds. The timeout defaults to 10 seconds (1–120 seconds). A separate opt-in worker thread avoids blocking the system/Git status monitor or Auto Fetch. It does not create, update or close any issue or PR. Missing gh displays GH: no gh; authentication, rate limit or other API failures display GH: N/A, and timeouts display GH: timeout. Failed counts are cleared rather than reported as zero.

To display the extra row, use the updated [sidebar.example.toml](sidebar.example.toml), which shares the second calendar row with GitHub tokens without adding a seventeenth row. The home workspace and system metrics remain unchanged. No daemon is added.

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
- Git monitor: one status worker thread and, only when enabled, separate Auto Fetch and GitHub count workers. No extra daemon. Network polling is opt-in. One status command per distinct checkout per cycle; root resolution and metadata RPCs are separate from hardware sampling. Real WSL CPU and I/O overhead have not been benchmarked.
- Clock/calendar generated only when minute changes. 16 configured sidebar rows and 15 metadata keys including legacy digital clock. CPU/GPU, RAM/VRAM, swap/L1 and available CPU/GPU temperatures paired to fit; a missing CPU temperature is omitted.
- NVIDIA GPU, VRAM and GPU temperature use one bounded nvidia-smi query every 30s (2s timeout). Fallback executable /usr/lib/wsl/lib/nvidia-smi. No CUDA initialization or driver installation.
- CPU temperature reads only CPU-labelled sysfs sensors; highest available value. WSL may not expose Windows host sensors. No PowerShell or Windows helper. CPU/RAM represent WSL Linux; disk refers to the chosen filesystem.
- Low CPU scheduling priority (nice +10), no growing logs/database. TTL removes old values after 30s by default. Actual overhead not measured on target WSL.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests use a simulated Herdr Unix socket, fake NVIDIA data, fake sensor files, simulated WSL mount selection and mocked ICMP probe results; live WSL/Herdr hardware and actual network RTT are not tested. Developer tools tests cover real temporary Git repositories/worktrees and mocked pane RPCs/Neovim quit requests; the live Herdr UI and real Neovim remote quit still require smoke testing. Git monitor tests use real temporary repositories (including a local bare remote, staged/unstaged changes, conflicts and worktrees) and simulated metadata RPCs.

Auto Fetch tests cover a real local bare remote, remote commits and unchanged local index/HEAD/working files/FETCH_HEAD, deduplication, invalid refspecs, failures, retry intervals and timeout/cancellation. Live remote credentials and WSL integration require smoke testing.

GitHub monitor tests exercise local Git remote discovery, simulated gh API responses, zero counts, timeout/cancellation, repository deduplication and metadata integration. No real GitHub credentials are used in tests.

Agent group tests simulate Herdr's agent and workspace lists, metadata updates, view ownership and shutdown. For a live check, open several agents across two workspaces, switch between them in focus mode, then close the first pane of one group and check that its heading transfers.
