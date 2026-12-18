# Changelog

All notable changes to AT-Field are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added / changed (service 0.4.39, tray 0.4.13) -- 2026-12-17

- **Signals grid: 1h / 6h / 24h picker**, top right, the same windows as the single-graph view
  (user 2026-12-17). `GET /signals?hours=N` (0 < N <= 24, clamped) returns the same spliced
  1 s / 10 s / 60 s series as `/signals/history` and echoes the applied window as `hours`. The tray
  polls wider windows more slowly (5 s at 6 h, 30 s at 24 h). The choice persists like every other
  pref. Against a service older than 0.4.39 -- which ignores the parameter and sends 1 h -- the grid
  says "service too old for 24h, showing 1h" instead of drawing an hour under a 24h label.
- **Tile x axis is time, not sample index.** Needed by the picker: in a 24 h reply the newest hour is
  3,600 of 6,480 samples (at 1 Hz), so index spacing gave it 56 % of the tile.
- **Hover shows date + time** in small print, on the tiles and in the single-graph view (which showed
  time of day only; a 24 h window straddles midnight).
- **Default theme is EVA-01** (was Tokyo-3). Only affects a tray where no theme was ever picked.
- **Removed from the header:** `armed · v0.4.x · N ticks · last 0.5s ago`. It still says
  OBSERVE-ONLY when a host is in that mode (nothing is killed then; that must not be silent).
  **Removed from the single-graph header:** the raw signal id and `source:` line.
- Guards: 4 `/signals?hours=` tests (red when the handler ignores `hours`); tray tests for the picker
  request, the old-service notice, time-based x on a spliced 24 h series, the tile date line, the
  EVA-01 default and the observe-only header -- each red with its feature removed.

### Fixed (tray 0.4.12, service unchanged at 0.4.38)

- **The tray no longer flashes a console window.** A window watcher on Chronos caught it 2026-12-04
  15:01:05: `at-field-tray.exe` ran `sc.exe query ATFieldWatchdog` and a Windows Terminal window
  appeared for ~0.5 s. The tray is a GUI process with no console, so every console program it starts
  gets a NEW console unless it is created with `CREATE_NO_WINDOW`; both of its spawns (`sc.exe` in the
  service-status probe, `powershell.exe` in install/uninstall) were bare `std::process::Command`s.
  Trigger: whenever a single `/health` poll fails, the setup screen mounts and probes the service with
  `sc.exe` -- so it struck at random, with the tray window closed, even though the service had been up
  for days. Every spawn now goes through `hidden_command()` (sets `CREATE_NO_WINDOW`); the elevated
  installer is also started `-WindowStyle Hidden`.
- **Guard:** `tests/test_no_console_windows.py` fails the suite on any `Command::new` in the tray crate
  outside `hidden_command()`, on `hidden_command()` losing the flag, on the Tauri shell plugin, and on
  a Python `subprocess` call in `src/atfield` without `creationflags=` (three console-only CLI/service
  sites are allow-listed with reasons). Red on the old tray code (both spawns named), green on the fix;
  also red for a bare spawn added to lib.rs, the flag removed from the helper, and `creationflags`
  removed from `lhmlib.py`.

### Fixed (tray 0.4.11, service unchanged at 0.4.38)

- **Warn-only events no longer look like failed kills** (the "reverse watermelon", user 2026-12-02).
  A `kill_report` with `killed=[]` and `skipped_reason` "warn only (...)" (process-rss-cap in warn mode)
  or "action.kind == 'log'" (a log-only rule) was drawn as `KILL? Kill skipped` in warning orange; one
  training process produced 51 of them in a day. Nothing was meant to die, so they now read as warnings:
  `MEM  Memory warning: python.exe at ~32.2 GB, over the 32 GB per-process line — nothing killed`
  (name + size from `/memwatch`: the peak reading within 90 s of the event, marked `~` because it is a nearby sample, not the rule's own reading, and shown only when over the line; pid
  otherwise) and `WARN  RAM used (%) warning — nothing killed (log-only rule)`. Real kills (`killed`
  non-empty) and real failures (any other skipped reason) keep their KILL / KILL? styling.
- **Snoozed warnings are muted**: when every owner that could be told (not the unattributed share) has
  `suppressed` in force at the event's time, the row is grey/low-contrast and says `snoozed until hh:mm`
  (or `muted`).
- **Repeats collapse**: warn-only reports with the same rule, pid and snoozed/told state become one row at
  the newest event — `×51 since 10:55 · snoozed until 22:44 · pid 40128 · rule process-rss-cap` (the date is
  added when the run began on an earlier day). Right-click copies that summary plus the newest event's
  full JSON.
- **No desktop pop-up for a snoozed warning**: the tray's "Getting hot" toast fired every ~25 min for the
  snoozed process ("Getting hot: rss bytes at 34581127168", eight in a row in the Windows notification
  store). Before popping, the tray now finds the matching audit report (same signal, within 10 s) and
  stays quiet when all its owners were silenced. A memory warning's toast reads
  `Memory warning: pid 40128 at 32.2 GB` / `Over the 32 GB per-process line (process-rss-cap). Nothing was
  killed.`; heat warnings are unchanged.

## [0.4.38] - 2026-12-01 (service 0.4.38, tray 0.4.10)

### Fixed

- **Tray preferences survive a restart (the "EVA-01 won't save" bug on Demeter).** The theme WAS written
  (six `atfield.theme = eva-01` records in the WebView2 store) and thrown away at every start: the
  localStorage LevelDB log (`%LOCALAPPDATA%\dev.atfield.tray\EBWebView\Default\Local Storage\leveldb`)
  held a torn record at byte 2243, and Chromium's recovery logs `dropping N bytes; Corruption: checksum
  mismatch`, keeps only what precedes it, then REUSES and appends to that same log -- so every later write
  was lost on the next start (13,455 bytes dropped at 16:15, 14,123 at 16:26). Chronos's tray store has the
  same corruption; only the theme made it visible. Every tray preference (theme, tile order, hidden tiles,
  category tab, poll rate) is now mirrored to `%LOCALAPPDATA%\dev.atfield.tray\prefs.json` (temp file +
  rename) and that copy wins at startup; the first start seeds it from whatever localStorage still holds.
- The tray's Rust bridge was unreachable in the real app (`window.__TAURI__` needs `withGlobalTauri`,
  which this app never set), so the in-app service install/uninstall/status calls silently degraded to
  "not in Tauri". It now uses `@tauri-apps/api` (`__TAURI_INTERNALS__`).
- A saved drag order was never applied: the grid started from an empty list on every mount and the first
  poll re-sorted everything by the default.

### Changed

- **Signal tiles in the order you look at them** (user 2026-12-01): CPU temperature, GPU utilization (per
  card), GPU temperatures (each card's core then memory junction / hot spot, card 0 then 1), RAM then
  committed memory, VRAM, CPU load, power, then the rest. The category tabs follow the same order
  (All, Temp, CPU, GPU, Memory, Other) and so does the Rules list. A drag order saved by an older tray
  is dropped (those trays never displayed it -- measured headless: tray 0.4.9 shows the default whatever
  is saved), so everyone lands on the new default; an order dragged from now on is kept, and a new signal
  slots in by priority instead of at the bottom (rule documented in `lib/signal-order.ts`).

### Added

- **Rolling average on every tray graph** (tiles, detail chart, process memory; user 2026-12-01): a
  CENTRED ~1 min time-weighted average (each point averages +-30 s around it, so it lines up with the
  shape; at the live right edge and the left start the window is clipped to the data that exists, never
  extrapolated) that follows the curve, always drawn ON TOP. Tiles and the memory
  graph: the series' colour blended 30 % toward teal (#2dd4bf), 50 % opacity, a soft glow, 0.65x the data
  line. Single-graph view: the roles are swapped -- the AVERAGE is the prominent line (series colour, full
  opacity, a strong two-halo glow, 0.8) and the RAW data is the faint one (blended 75 % toward teal so it reads as
  teal, 20 % opacity, a soft glow that stays a faint haze, 0.52). Where the history is coarser (60 s samples in the 24 h view, a
  reading a minute for process memory) the window widens to 3 sample gaps (3 min) so it always spans >= 2
  samples. Hover shows only "real" and "avg" (the single-graph view adds the time in small print).
- **Single-graph view no longer shimmers as it scrolls** (user 2026-12-02). Measured with consecutive
  headless frames at the real 1 Hz cadence: 10.1 % of the chart's pixels changed every second that neither
  stayed put nor scrolled by a whole pixel -- 3600 s mapped onto ~900 px slid every point 0.25 px per
  sample, so the anti-aliased lines and their blurs were resampled at a new sub-pixel phase each tick. The
  time axis now advances in whole device pixels (`pixelSnappedWindow`: still for ~4 s, then exactly 1 px),
  the y range is rounded to nice steps (`niceBounds`) so small min/max changes don't rescale it, the glow
  filters use a fixed region, and the raw line's haze is wide strokes under a CSS blur (an SVG blur over
  that dense line still changed ~2 % per pixel step). After: 0.10 % at DPR 1, 0.09 % at DPR 2. Raw line
  opacity 20 % -> 15 %.
- **Thinner graph lines:** tiles draw an even 1.1 px data line (non-scaling stroke; the stretched viewBox
  made it ~2 px on steep segments), the single-graph view 0.8 (was 1.25).
- **Right-click an event to copy it** (summary + the full raw event), with a small "Copied" toast.
- **Per-process memory graph from a memory warning.** A memory rule's event (process-rss-cap, RAM /
  commit / swap offender) has a "Memory trend" button: RSS and private bytes over time with the cap
  line. Served by the new `GET /memwatch[?pid=N]`: `memwatch.MemWatch` now also keeps its readings
  locally (one a minute, <= 360 per process, <= 16 processes, a recycled pid starts fresh), sampled by
  the tick loop even with telemetry off -- no psutil call when nothing is watched.

## [0.4.37] - 2026-12-01

### Added

- **Memory warnings name their process, and its trend leaves the host.** Every kill/warning webhook now
  carries `offender: {pid, name}` -- a warn-only `process-rss-cap` report has no `kill_root`, so until now
  the hub could not tell which process a memory warning was about (2026-12-01: a trainer climbed 32 -> 95 GB
  over hours on Chronos, reported as one number per 30 min). A process a MEMORY rule names (the per-process
  cap, or a RAM / commit / swap rule's offender) is watched (`memwatch.MemWatch`: <= 8 per host, dropped on
  exit or a recycled pid, 6 h after it was last flagged), and each telemetry row carries its RSS and private
  bytes under `detail.procs`. Sampled only when a row is sent (one psutil call per watched process per
  minute); no extra process-table walk. Kiroshi graphs it (Overview > MEMORY).

### Changed (config on Chronos and DEMETER, no new build)

- **GPU heat rules use the CPU's method, per card** (user 2026-11-06). `vram-junction-hot`: heat dose over
  90 C, budget 300. `gpu-core-hot`: heat dose over 87 C, 3 C under NVIDIA's published 90 C maximum for the
  RTX 5090, as the CPU's 92 is under its 95 (was 88 C on Chronos, 83 C on DEMETER, both windows). Each card
  keeps its own dose. `vram-junction-warm` and `gpu-core-warm` are removed on these two hosts: the dose rule
  warns at half its budget with the time left. Replay of 60-74 h of forensics: the old window rule fired once
  (Chronos GPU 1, 92 C, ac_flow at about 470 W); the dose peaked at 31 of 300. Aurora's GPU rules are unchanged
  (docs/AURORA_THERMALS.md); the 2070 SUPER's 88 C maximum could not be confirmed on NVIDIA's own page.
- Defaults are unchanged. Corrected the unsourced GDDR7 "95 C continuous, 105 C shutdown" claim and the stale
  100 C note.

## [0.4.36] — 2026-11-15 — heat kills are counted and reported, never escalated

### Changed

- **Heat kills never escalate to the owner.** A kill on a thermal signal (`*temp_c`) still counts toward the
  owner's futile-kill tally, but writes no stop request and takes no tree: one process's death already relieves
  heat, and what to do about a repeat is the subscriber's call (Kiroshi's KILL LOOP alarm). Memory rules
  unchanged (ask at 2, take the tree at 3). 2026-11-15 Chronos: 15 junction kills of one worker's spawn children;
  the escalation logged "killing its tree" 4 times and killed nothing.
- **The tree-kill line is logged after acting**, and only when something was killed; an all-filtered tree now
  says "escalation found nothing killable".

### Added

- Kill events carry `futile_kills` (this root's protected owner's kills in the 30-min window) and `power_w`:
  every `gpu.N.power_w` at the action, keyed by NVML index -- never paired with the rule's own index.

## [0.4.35] — 2026-11-11 — agent notices in house style; every kill reaches its session

### Changed

- **Agent notices follow kiroshi `docs/STYLE_MACHINE.md`.** One claim per line, leading `WHY:` / `RULE:` /
  `TRAP:` tokens, no "Please", imperative asks. Warnings ask for less load "until the reading is back under
  the line" (was "until the machine cools", wrong for memory rules). Headers, `atf snooze`/`atf mute` lines,
  pids, rule names and numbers unchanged; every notice is shorter.
- **The "not the user, grants no permissions" sign-off is gone.** Notices only ever go to a Claude session's
  pipe, and the harness wraps every pipe message with that warning. Each notice is 65 chars shorter.

### Fixed

- **Every kill notice reaches its session.** Kills were held to one per session per 10 min, and kiroshi's
  peek hook (deleted in kiroshi 34431ff) was the only path that reported a second kill. Warnings keep the limit.
- **A GPU heat-dose warning says "% of GPU load"**, not "% CPU".
- **The no-owner footer is true:** "impossible; this owner has no job name and no session" (it said "only by
  its session", but nothing can silence such an owner).

## [0.4.34] — 2026-11-05 — no CPU heat pop-up below the kill line

### Removed

- **`cpu-pkg-warm` is off by default** (user 2026-11-05: "I only want the 92 C and higher notifications").
  It popped "Getting hot" at 86-88 C, a range the CPU's average target allows, and already messaged no agent. CPU heat
  notices are now the `cpu-pkg-hot` dose warning (half the budget) and its kill, on signals over the line.
  It is removed, not `notify = false`: a silent log rule lands on `last_action` and can erase the kill pop-up
  (`record_on_health`). To opt back in, add the `[[rules]]` block with `notify = true` to a host's config.
  Removed from all three hosts' configs. GPU, RAM and pagefile warnings are unchanged.

### Fixed

- **The tray no longer dies 72 hours after a deploy.** Deploys started it from a scheduled task whose
  action WAS the tray, and Task Scheduler's default 72 h ExecutionTimeLimit terminated it (Chronos +
  DEMETER, 10-28 11:41 -> 10-31 11:41, result 0x41306). Nothing watched the tray, so the icon and every
  heat/kill pop-up vanished silently while the service stayed armed. `scripts/register_tray_keepalive.ps1`
  (run elevated) re-registers `ATFieldTrayRelaunch` as a hidden checker (wscript //B) every 15 min and
  2 min after logon that starts the tray only if none is running; the tray is never the task's process,
  so no limit reaches it. Applied on all three hosts 2026-11-01; on DEMETER a killed tray came back at
  the next tick (31 s) with one copy.

## [0.4.33] — 2026-11-04 — the CPU heat rule is a dose: spikes never kill, sustained heat does

### Changed

- **`cpu-pkg-hot` keeps a heat DOSE instead of a 30-s window** (user 2026-11-04: "spikes are ok as long
  as it's not sustained ... the amount of time depends on the heat"). The window rule killed a CPU at
  92.5 C as fast as one at 96 C and forgot everything after 30 s. A rule with `dose_budget` now works like
  an inverse-time breaker: each second over `threshold` adds (reading - threshold), each second at or
  under it drains `dose_drain_per_s` (default 5), and the rule fires at the budget, spending the dose.
  92 C line, 300 degree-seconds: ~5 min at 93 C, ~100 s at 95 C, ~75 s at 96 C; a 30-s spike to 95 C
  never. A reading gap over 10 s (sleep, stalled loop) only drains. Replayed on 91 h of Chronos
  forensics (10-31..11-04): the window rule fired once (11-04 01:37:36, the real kill: ~2 min at 91-93 C,
  then 20 s at 94-96 C); the dose peaked at 68 of 300 on that event. DEMETER (90.9 h) never passed 80 C.
  Window rules are unchanged; `min_fraction_over` is optional on a dose rule.

### Added

- **A dose warning with the time left.** At `dose_warn_fraction` (default 0.5) of the budget, once per
  episode (re-armed when the dose drains to 0), the rule's owners are told the dose, the budget and the
  seconds left at the current reading, and asked to cut their own local compute -- the owning Claude
  session by pipe, a Kiroshi worker through the webhook (`dose`, `dose_budget`, `dose_eta_s`). The kill
  notice says the heat was sustained and that a retry at the same width heats the same way. A window
  warning on a signal whose kill rule is a dose rule (cpu-pkg-warm) stays a tray/log event and no longer
  messages agents (`suppressed.by = "dose_rule_warns"`): one warning per episode, not two. `/rules` shows
  `dose`, `dose_budget`, `dose_drain_per_s`; the audit log's actions carry the dose.

## [0.4.32] — 2026-11-01 — web pages can no longer pause the watchdog; the state dir is admin-write-only

### Security

- **The localhost API refuses browser requests that are not from the tray.** It answered every origin
  with `Access-Control-Allow-Origin: *` on the theory that loopback-only means same-machine-only -- but a
  web page open in any browser on the machine IS on the machine. Reproduced on Chronos (0.4.31): a
  foreign-origin preflight for `POST /pause` was approved, `GET /events` was readable, and a text/plain
  `POST /pause` needs no preflight at all, so CORS never stopped it. Now `_admit()` runs before every
  handler: an `Origin` outside `TRAY_ORIGINS` (tauri.localhost, tauri://localhost, the vite dev server)
  gets 403 and nothing happens; a `Host` naming a DNS domain other than localhost (DNS rebinding) gets
  403. The allowed origin is echoed instead of `*`. Clients that send no Origin -- atf CLI, Kiroshi,
  curl -- are unaffected. Refusals are logged once per origin/host. Tests prove the watchdog is NOT
  paused and the rule NOT changed; each guard was mutated off and its tests went red.
- **`%ProgramData%\ATField` is admin-write-only** (`install_service.ps1` `Protect-StateDir`, so every
  deploy applies it). It inherited ProgramData's ACL, which lets ordinary Users CREATE files: enough for
  an unelevated process to switch the watchdog off indefinitely (an empty `pause.sentinel`), to plant
  files beside `nssm.exe` (runs as SYSTEM), or to pre-create a `deploy-X.Y.Z` staging folder. Now
  SYSTEM + Administrators full, Users read; owners moved to Administrators. Verified on a scratch dir:
  unelevated create, `pause.sentinel` and modify denied; read still works.
- `atf pause` / `atf unpause` from an unelevated shell now say they need elevation instead of a traceback.

## [0.4.31] — 2026-10-28 — no "info only" CPU notices to agents; snooze heat pop-ups from the tray

### Changed

- **A CPU-package warning under the host's average target tells no agent** (user 2026-10-28, on the
  0.4.30 "Info only: no action needed" notice: "that is terrible, please fix!" -- it still cost the
  agent a turn). `agent_inbox.needs_action()`: a `cpu_package_temp_c` warning needs action only when its
  window mean is over this host's target (Tjmax - 3, never above the kill line; the kill line for a CPU
  with no Tjmax). Under it every owner comes back `notified: false`, `suppressed.by = "below_target"`,
  and the event is still written to events.jsonl. Kills and every other rule's warning are unchanged.
- The webhook event carries `actionable` (false for such a warning); Kiroshi b6a7893 does not post
  `actionable: false` warnings to the steward's inbox.

### Added

- **Tray 0.4.9: "Snooze heat pop-ups" (30 minutes / 2 hours / 8 hours) and "Resume heat pop-ups"** in the
  tray menu. Silences the "Getting hot" pop-ups only; kill pop-ups still show and AT-Field keeps watching
  and acting. A warning that arrives during a snooze is consumed, not replayed after it. In memory: a tray
  restart ends the snooze.

## [0.4.30] — 2026-10-27 — the CPU temperature warning states the target

### Changed

- **`cpu-pkg-warm` notice to a Claude session is short and names the target** (user 2026-10-27: "clarify
  target. give CPU type and safe ranges including spikes. keep it super concise"; "make sure this is per
  machine"). The old text ("... Please reduce or pause YOUR OWN local compute ... until the machine cools")
  made an agent over-throttle at 88 C, though the limit is the AVERAGE package temperature. Now:
  `[AT-Field on <host>] CPU package 87 C now, 88.4 C 30-s mean (AMD Ryzen 9 9950X3D, Tjmax 95 C). Target:
  average <= 92 C; spikes above are fine. Info only: ...` -- and "reduce YOUR OWN local compute" only when
  the window mean is over the target. CPU model is read on the host itself (registry
  ProcessorNameString); Tjmax from `cpu_limits.TJMAX_C` (9950X3D 95, i7-9700K 100); target = Tjmax - 3,
  never above that host's live kill line. Unknown CPU -> "Tjmax unknown" plus the kill line, never another
  host's numbers. Thresholds and config are unchanged.
- `Action` carries `window_mean`, `window_s` and `kill_threshold` (the live kill rule on the same signal).
- `/health` carries `cpu: {model, tjmax_c}` -- what the warning will quote on this host.

## [0.4.29] — 2026-10-25 — review fixes for 0.4.27/0.4.28

### Fixed

- **A cap warning right after a thermal warning was never delivered** (review F1). The cap warning shared
  the session's 10-minute warning budget, and the per-process 30-minute memory was stamped anyway, so a
  session told about `cpu-pkg-warm` then heard nothing about its 38 GB process for 30 minutes. A cap
  warning now bypasses the session budget (it has its own: one per process per 30 min).
- **Test gaps** (review F2-F4; the code was right, nothing pinned it): a job mute is refreshed from the
  LIVE worker manifests by the tick loop (without it every mute lapsed an hour after it was set); a
  snoozed notice spends no rate-limit budget; the cap warning names the process's own owner, never a
  memory ranking.

## [0.4.28] — 2026-10-25 — warn-mode cap must not starve the tick loop

### Fixed

- **A process held over the warn line re-paid the cap's expensive facts every 5 s.** In kill mode the
  over-cap process is gone after the first scan, so the full-facts path (protected-pid walk + cmdline
  fetch; 2-4.4 s on Chronos per the 2026-10-25 17:23 kill's `SLOW TICK ... rss_cap 4387 ms`) ran once. In
  0.4.27's warn mode the process stays over, and every scan would pay it again: the 2026-09-03 shape where
  the loop fell to ~0.2 Hz and every rule became unable to fire. A process already told (or already
  spared as protected / never-kill) within the 30-min repeat window now costs only the lean sweep.
  Tests: 20 scans of one warned process pay the full facts once; a spared one likewise. Found by
  reading a 7.5 s first-tick `rss_cap` stall on the 0.4.27 Chronos deploy; that stall itself was the cold
  first sweep (nothing was over the line), so the starvation was prevented, not observed.

## [0.4.27] — 2026-10-25 — every notice to an agent can be snoozed or muted; the RSS cap warns

### Added

- **Snooze / mute on every AT-Field -> agent notice** (near-limit warnings, kill notices, the RSS-cap
  notice, and the `owners` in the Kiroshi webhook). User, 2026-10-25: "they should be able to snooze or for
  time increments or mute for job ... a standard with any notifications from AT-field to agents."
  - **Snooze**: `atf snooze --session <id> | --job <name> [--rule R] --minutes N` (15 / 60 / 240 ...).
  - **Mute**: `atf mute --job <name> [--rule R]`, until the job has had no live worker on this host for
    1 h, or `atf unmute`. `atf notify-prefs` lists them. HTTP: `POST /notify/snooze`, `/notify/mute`,
    `/notify/unmute`, `GET /notify/prefs` on the localhost API.
  - Persisted in `<state_dir>/notify_prefs.json` (survives a restart), expired entries pruned.
  - **Silencing never changes an action.** A kill still happens; the silenced notice is still in
    events.jsonl and the webhook, the owner marked `notified: false` with `suppressed: {by, until, set_by,
    set_at, rule}`. Prefs are checked before the rate limit, so a silenced notice spends no budget.
  - **Every pipe message ends with a one-line footer** giving the exact command that silences that owner
    for that rule on that host (the frozen bundle's full `atf.exe` path); webhook owners carry the same
    line as `silence`.
  - `atf notify-drill --live`: the service sends the caller's own session a TEST notice through the same
    gate and prints the events.jsonl record (delivered, or suppressed once snoozed). No webhook.

### Changed

- **The per-process RSS cap WARNS by default.** New `[kill] max_process_rss_action = "warn" | "kill"`,
  default `"warn"`: a process over `max_process_rss_gb` gets its owner told (pid, size vs the line, the
  config key; snooze/mute apply), once per process per 30 min while it stays over, and nothing is killed.
  `"kill"` keeps the old hard cap as an explicit opt-in. 2026-10-25 the 32 GB kill cap killed a legitimate
  35.6-38.2 GB fit four times on mostly idle Chronos and DEMETER; the user: "is it smart to have a HARD
  lock on mem?? I wouldn't think so". The machine-wide memory rules still kill when the MACHINE runs out.
  A config that sets only `max_process_rss_gb` now warns where it used to kill.

## [0.4.26] — 2026-10-25 — review fixes for 0.4.25

### Fixed

- **A memory kill could be skipped while the tree still held the memory.** 0.4.25 named the tree's fattest
  member as the offender -- in the incident tree one of thirty short-lived 1.5 GB children. `execute()`
  re-walks from that pid with the live provider, so a child that exited during the 2-10 s scan made the whole
  kill a "PID no longer exists" skip. The offender is now the tree's ROOT (long-lived; its own walk returns
  itself). Test: the children exit between the scan and the kill, and the slot still dies.
- **Test gap:** two slots under one protected worker must rank as two trees (the grouping walk has to stop
  below the protected worker); no test could see it before.

### Behaviour change carried by 0.4.25 (stated here because it was not)

- **The per-process RSS cap is live again.** It had been blind since 0.4.15 (the lean scan returned no
  processes). Chronos and DEMETER both configure `max_process_rss_gb = 32.0`, so any single unprotected
  killable process over 32 GB is now killed within ~5 s, with no grace. Chronos's config says "nothing
  legitimate on this box goes near 32 GB", but MDBPE builds measured up to 96 GB in one process while the cap
  was blind (2026-09-23). Raise or zero the cap in config BEFORE the next such build (config is the
  operator's; this release does not touch it).

### Known

- A `system.commit_percent` rule still ranks by working-set RSS; a paged-out commit holder reads small
  (29 processes on Chronos with private > 2x RSS). Summing `memory_info().private` per tree for commit
  signals is the next step.

## [0.4.25] — 2026-10-25 — a memory rule kills the job holding the memory

### Fixed

- **Memory rules ranked single processes, so memory spread over many children was invisible** (was issue #3).
  2026-10-25 03:47 on Chronos, `pagefile-pressure` fired at 99.7 % commit and killed a ~3 GB viewer server
  while ~45 GB sat in ONE Kiroshi slot: a codebook build fanning out 30 children of ~1.5 GB each under a
  protected (`atfield_never_kill`) worker. The kill takes a whole tree, so the ranking now does too: RSS is
  summed over each kill tree (the candidates `find_kill_root` maps to the same root, stopping below a
  protected client) and the fattest tree dies. A single process fatter than any tree still wins. The trees are
  walked over the process table the scan already returned (no extra psutil call per ancestor: < 1 ms for
  472 processes on Chronos); a parent that started after its child is a recycled PID, as in psutil.
- **The per-process RSS cap had seen no process since 0.4.15.** `PsutilProvider.list_all_lean()` built
  `ProcInfo(created_at=...)` -- no such field -- so every process raised inside its `try` and was skipped:
  the scan returned `[]` (measured live: 0 of 472). Every test of the cap used a fake `list_all_lean`. A new
  test reads the real table and must find its own process with its real ppid, RSS and start time.

### Known

- A memory kill still spends 2.3 s (warm) to 10 s (cold) in the full `list_all()` scan before choosing,
  measured on Chronos with 472 processes -- unchanged by this release; worth a lean-first scan like the cap's.

## [0.4.24] — 2026-10-24 — system.page_fault_rate

### Added

- **`system.page_fault_rate`**: ALL page faults per second (`\Memory\Page Faults/sec`, PDH), soft and
  demand-zero faults included, next to `system.hard_fault_rate` (which counts only pages read back from
  disk). Why: on 2026-10-24 a Kiroshi job (lever-v14n256) ran 16 numpy workers that each streamed fresh
  GB-sized temporaries. The host took ~2.7 M soft faults/s, and per-worker speed fell 4x versus running
  alone, while every capacity gauge (CPU %, RAM %, commit %, temperatures) read healthy. Logged only: no
  rule acts on it until its normal range is known. Cost ~10 us per read. Same best-effort contract as
  hard_fault_rate: an unregistered counter costs only this signal.

## [0.4.23] — 2026-10-18 — a GPU rule kills the process USING the GPU, or nobody

### Fixed

- **GPU kills targeted the fattest process on the host** (issue #2). 2026-10-18 12:45 on
  Chronos `gpu.1.mem_junction_temp_c` (an LHM signal, whose index cannot be mapped to an
  NVML device) crossed vram-junction-hot; with no candidates the actuator ranked the whole
  host by RSS and killed an idle viewer (5 GB of smplx + torch). The heater -- both cards at
  99%, 575 W -- ran on until its owner stopped it 50 s later.
  Now every `gpu.*` rule targets `NvmlCollector.process_utilization()` (NVML per-process
  SM %, mean over 10 s): the top user, if it is at or over 20% and killable-named. Otherwise
  NOTHING is killed and the report says why ("source not identified ... top: pid/name/%",
  "is not in killable_names", or "GPU use not measurable"). An NVML signal reads its own
  device; an LHM signal reads the top user across all devices (exact for one heater). The
  RSS fallback for GPU rules is gone. Owners of a GPU warning are ranked by GPU use ("NN% GPU").
  On WDDM the compute-process list (the old kill input) names every context holder
  (36 pids on one Chronos card, no usage); ProcessUtilization reports only real users.
  Measured on Chronos 2026-10-18 (20 s fp16 matmul on one card, an idle CUDA holder on
  the other): the heater read 52 -> 90% SM on its own card, absent from the other; the
  idle holder was ABSENT throughout; identical from an `ssh` session-0 shell.
- DELIBERATE CHANGE: with per-process GPU use unmeasurable (no NVML, or the call
  unsupported), a GPU rule now skips with a WARNING instead of killing by RSS: a kill the
  rule cannot tie to the heat sheds nothing (measured above) and costs someone's work.

- Known decision: "the loader or nobody". If the top live GPU user is not killable-named or
  is PROTECTED (a manifest's never-kill), nothing is killed -- a lighter python is never
  taken in its place; the report names the top user. A rule's own NVML card that fails to
  read is "not measurable", not "source not identified".
- A Kiroshi worker owns its slots' load whether or not its manifest is protected
  (ownership keys on `role == "worker"` in any live client manifest).

### Removed

- `NvmlCollector.process_map()` / `refresh_process_map()` (their only caller was the kill
  path), and the `gpu.processes` signal with its 5-s compute-process enumeration (nothing
  consumed the count; the service stripped it before the policy). `atf notify-drill` is now a
  dry run with `--signal` (GPU axis included); `--pid/--send/--session` are gone (the pipe was
  proven by a real event on 2026-10-17). `tools/gpu_use_probe.py` prints what a GPU rule
  reads (read-only, not shipped).

## [0.4.22] — 2026-10-17 — a kill notice is never swallowed; Aurora's phantom junction found every time; cpu-pkg-hot 92 °C

### Fixed

- **Kill notices.** 0.4.21 limited owner messages to one per session per 10 min across all
  rules, so on 2026-10-17 a `cpu-pkg-warm` warning to session 27fcdc64 swallowed the
  `cpu-pkg-hot` kill of its pid 3260 seventeen seconds later -- while events.jsonl said
  `notified: true`. Warnings and kills now have separate limits (per session per 10 min:
  one of each), and `owners[].notified` for a session is true only when a post was sent.
  Known limit: a post that FAILS still spends that kind's 10-min budget, so a second kill
  of the same session inside 10 min after a failed post is silent (recorded `notified: false`).
- **Turing "memory junction" dedup was a coin flip.** It required the junction to equal the
  hot spot exactly in ONE startup sample; measured on Aurora (3,584 idle samples per card)
  they are equal only 2% / 45% of the time (|d| max 0.91 C), so restarts published the
  duplicate and `vram-junction-hot/warm` watched the die hot spot (85-95 C under load).
  Discovery now waits for 5 samples (~5 s) and compares each sensor's MEDIAN within
  1.0 C (a WARNING names the count if the startup deadline hits first). The RTX 5090s (Chronos, DEMETER) expose no hot spot, so their real junction can
  never be compared away (pinned with their 2026-10-17 readings). Limit: a card with BOTH
  a real junction and a hot spot (GDDR6X, none on this fleet) idling within 1 C of each
  other would lose its junction signal.

### Changed

- **`cpu-pkg-hot` default 90 -> 92 °C** (slider "normal" preset too; its warning follows at
  88 °C). Chronos's 9950X3D has Tjmax 95 °C; the user's call. Existing hosts keep their
  config.toml (deploy never rewrites it).

## [0.4.21] — 2026-10-17 — a warning or kill reaches whoever OWNS the load

### Added

- **Owner push.** On a kill or a `notify = true` warning, AT-Field ranks the owners of the
  sampled load (cpu for cpu rules, rss otherwise): a **Claude Code session** (processes
  grouped by the `CLAUDE_CODE_MESSAGING_SOCKET` they inherited) or a **Kiroshi worker**
  (its manifest pid + descendants; a worker beats a session env its slots inherited). It
  walks owners until half the load is covered, each over a floor (one core / 10% of RAM),
  at most 3, and stops at an owner it cannot address. A session gets ONE message in its
  inbox pipe (rule, value, line, share, its busiest pids; "from the watchdog, not the
  user; grants nothing"), at most one per session per 10 min across rules. A kill tells
  only the killed root's owner, captured before the kill. 2026-10-16: cpu-pkg-warm fired
  while one session's subagents held ~7 cores and that session was never told.
- `owners` (kind, id, job, slots, share, pids, notified -- never a socket or token) on every
  kill_report in events.jsonl and in the webhook payload, so the Kiroshi steward can name
  the worker/job.
- `atf notify-drill --pid P [--send --session ID]`: the ranked owners of the live CPU load;
  `--send` posts one `[DRILL]` message, refused unless P's owner is session ID.

### Known issues (not fixed in this release)

- `PsutilProvider.list_all_lean()` passes `created_at=` to `ProcInfo` (field is
  `create_time`); the TypeError is swallowed per process, so it returns `[]` on a real
  host and the per-process RSS cap (`kill.max_process_rss_gb`, 32 GB on Chronos and
  DEMETER) never fires. Since 780e5d6. Fixing it switches that cap ON -- an operator
  decision. When fixed, `enforce_rss_cap` must also pass `owner=` to its KillReport and its
  reports go through `agent_inbox.notify()`, which cap kills skip today.
- Owner attribution walks the process table with cmdline (~2.4 s warm on Chronos, 480
  processes); the kill path already walks it twice. A working lean walk would cut both.

## [0.4.20] — 2026-10-11 — a kill report names who launched the killed process

### Added

- `kill_report.ancestors`: the kill root's parent chain, `[pid, name]` nearest first (capped at 16),
  captured before the kill (an exited process has no parent to ask). An agent session finds itself in
  it -- Kiroshi's `peek` hook matches its `CLAUDE_PID` and tells that session, once, that AT-Field killed
  its job. Four `cpu-pkg-hot` kills on 2026-10-11 went unnoticed by the agents that launched them, one of
  which relaunched at three times the load.

## [0.4.19] — 2026-10-03 — warnings before the kill line; kill reports are retried

### Added

- **Near-limit warnings.** `notify = true` on a `log`/`throttle` rule marks it a warning
  (refused on `kill` rules: a kill always notifies). The defaults gain one under each
  heat / memory kill line: `cpu-pkg-warm` 86 °C, `gpu-core-warm` 79 °C,
  `vram-junction-warm` 86 °C, `ram-high` 80 %, `pagefile-high` 85 %, cooldown 600 s.
- `/health` `last_warning` {rule, signal, value, threshold, kill_rule, kill_threshold}.
  A warning never touches `last_action`: rules fire in config order, and a warning
  firing in the same tick as its kill used to overwrite it and lose the kill pop-up.
- Tray: a "Getting hot" notification on a new warning (at most one per rule per 10 min;
  the first poll is a baseline).
- Subscriber events carry `notify` and `value` (null when not finite).

### Changed

- **Undelivered kill / warning / guard-health reports are spooled and retried**
  (`reporter_spool.jsonl` in the state dir, at most 500, backoff 15 s → 300 s) instead of
  sent once and dropped. 4xx refusals are not retried; telemetry is never spooled.

## [0.4.18] — 2026-10-02 — NVML is never rebuilt in-process

### Changed

- **Inverts 0.4.13's "rebuild the session on sustained DEGRADED".** Measured on Aurora
  with `tools/nvml_resume_probe.py` across a real sleep: a session left alone heals by
  itself; one rebuilt (`nvmlShutdown`+`nvmlInit`) during the sleep-entry garbage can
  never read `GetMemoryInfo` again, because `nvml.dll` is pinned in the process. 0.4.17
  did exactly that on Aurora's 2026-09-26 sleep and rebuilt every second for six days,
  holding the collector DEGRADED and its GPU core-temperature rules suspect.
- A wall-clock gap > 30 s (sleep, hibernate, Fast Startup "shut down") restarts the
  failure clock. Failure persisting 120 s, or a replaced driver stable for a check
  interval, asks for a FRESH PROCESS (exit 3; NSSM restarts it).
- Restart budget across lifetimes: at most 3 per 6 h (`restart_budget.json` in the
  state dir); past it the service stays up and the collector's rules starve loudly.
- VRAM used > total is withheld (a wrapped uint64 passed the bytes plausibility check).
- NVML error codes are logged when the failing set changes (they were swallowed).

## [0.4.17] — 2026-09-26 — an idle host's temperatures reach the hub

### Added

- **Periodic host telemetry.** Until now AT-Field pushed only EVENTS off the
  machine (a kill, a guard gone inert), so a hub learned a host's temperatures
  only from a worker's heartbeat, and the Kiroshi dashboard card for an IDLE
  host showed none. Every `general.telemetry_interval_s` seconds (default 60;
  `0` = off) AT-Field now posts ONE compact row to the newest registered
  `atfield_event_webhook` (the same field kill events use; no new endpoint):
  `kind`/`type` `telemetry`, `rule` `atfield.telemetry`, `signal` `host`, and
  in `detail` a JSON `{"v":1,"ts":…,"signals":{name:[value, unix_ts]}}` of
  every believable thermal signal and every percent-unit reservoir (RAM,
  commit, swap, VRAM %). The first row goes on the first tick.
- The rule is deliberately not `fleet.*`: Kiroshi reads `fleet.*` rows as
  posted ABOUT a host by its liveness probe; this one is the host speaking.
- Only the NEWEST manifest's webhook gets it. Kill events still go to every
  registered URL, but stale manifests stay on disk (DEMETER had 116, naming
  two hubs), and a once-a-minute ping to each would feed dead or wrong hubs.
- A reading the tick loop withholds from the rules as unbelievable is withheld
  from the row too. No webhook registered: no post, no delivery thread.

## [0.4.16] — 2026-09-25 — pagefile-pressure divides by the limit the host can reach

### Fixed

- **`pagefile-pressure` fired at 90 % of a commit limit Windows would have
  raised.** DEMETER (125.6 GB RAM, system-managed page file, commit limit
  133.6 GB on the day) lost 14 slots on 2026-09-24 and was paused. A
  system-managed page file grows as commit nears today's limit, so today's
  limit is not the ceiling.

  `system.commit_percent` now divides commit by the limit the host can
  **reach**, read from `HKLM\...\Memory Management\PagingFiles`:
  a system-managed file (`?:\pagefile.sys`, or `X:\pagefile.sys 0 0`) may grow
  to `max(3 x RAM, 4 GB)`, a custom file to its configured MAX MB, each bounded
  by the free space on the page file's drive. A literal `?:` is resolved through
  `ExistingPageFiles` (DEMETER: `C:`), never left as a `?:\` fallback. If the
  policy can't be read, the old today's-limit behaviour is used unchanged. A fixed
  custom file (Chronos, 131072 MB) gives exactly the old number.

### Added

- `system.commit_percent_current_limit`: the old today's-limit percent, still
  published so the difference stays visible.
- `commit_limit_basis` in the system collector's probe metadata (and so in
  `atf doctor`): shows which limit the percent is divided by.

## [0.4.15] — 2026-09-08 — The RSS cap stops starving the tick loop

### Fixed

- **`enforce_rss_cap` was 99.94% of Chronos's tick.** Measured live:
  `SLOW TICK: 4367.0ms against a 1000.0ms budget -- slowest phase rss_cap at
  4364.6ms`, 6,557 times, holding the loop at 0.36 Hz against a configured
  1 Hz and leaving its thermal rules at 2.4x margin. This is the same
  component that starved the loop to 0.22 Hz on 2026-09-03 and let the machine
  run an hour at Tjmax; it was rate-limited then rather than made cheap, and
  the limit was not enough.

  The cost is `cmdline()`: on a 466-process box, ELEVATED (how the service
  runs), it is 2,060 ms of a 2,091 ms walk, and without it the walk is 32.7 ms.
  It was paid TWICE per run — once in `_protected_pids()`, which does a full
  `list_all()` whenever `never_kill_cmdline_patterns` is configured, and once
  in the candidate scan. Chronos has those patterns set; DEMETER and Aurora do
  not, pay one walk, and run at 0.78 Hz. That asymmetry was the whole mystery.

  Now the sweep is cheap first (`list_all_lean()`, no cmdline) and the
  expensive facts — protected pids, cmdline, the never-kill filter — are
  fetched only if something is actually over the cap. In 1,812 recorded events
  across three hosts, nothing real ever has been.

  **Safety is unchanged and tested:** a process matching
  `never_kill_cmdline_patterns` and over the cap is still spared, and that test
  goes red only when *both* independent never-kill layers are removed.

  Privilege level inverts these numbers — unelevated, `cmdline()` costs 12.6 ms
  and `memory_info()` costs 1,098 ms — so a fix designed from an ordinary
  shell would have removed the wrong call and made the walk 23x worse.

## [0.4.14] — 2026-09-08 — Say what is eating the tick, and what is heating the chip

### Added

- **A slow tick now names the phase that ate it.** Per-phase wall-clock across
  the loop (pause / collect / credibility / presence / mirror / forensics /
  engine / rss_cap / dispatch / heartbeat), and one WARNING when a tick exceeds
  twice its period, naming the slowest phase with its cost and the full
  breakdown. Pure observation — no threshold that changes behaviour, nothing
  that can itself starve the loop.

  This is the diagnostic that was missing on 2026-09-03, when a per-tick RSS cap
  added as a *safety feature* drove the loop to 0.22 Hz and left every rule
  mathematically unable to fire while `/health` still reported
  `armed, rules_active: 7, rules_starved: 0`. Chronos then ran 719 of 766
  samples in one hour at or above 90 °C, peaking 95.62 °C. `min_samples` now
  adapts to the observed cadence and `rules_unable_to_fire` reports the
  symptom — but nothing said what was *consuming* the tick, and Chronos still
  runs at 0.36 Hz with 18 `RULE CANNOT FIRE` events logged while
  `bench_tick.py` accounts for 0.18 ms of a 2,770 ms tick.

- **`system.cpu_package_power_w`** — the variable that actually explains CPU
  temperature. Its absence is why a healthy cooler was once diagnosed as a
  failing pump and the user was advised to service it: the chip pulls
  80–126 W at 11–27% "usage", so utilization is the wrong variable.
  Measured on Chronos at idle: **77.4 W**. Diagnostic only — it is not a guard,
  has no authored wall, and a test pins that it does not classify as thermal.

## [0.4.13] — 2026-09-07 — What the liveness review found

An adversarial review of 0.4.12 ran seven mutations against the suite; five
survived it green. Two were real holes, not just missing tests.

### Fixed

- **`/health.signals_not_live` could not name a signal that never arrived.**
  It iterated the state mirror, and a never-seen signal is not in the mirror —
  so `rules_starved` said 1 while the list that exists so a reader need not
  act on a bare count was empty. A service restarted into a wedged card lands
  in that state and stays there, because a rule with no first sample has
  nothing to go stale.
- **The loop deleted impossible readings instead of marking them.** They were
  popped before the mirror, the forensic stream and the credibility split ever
  saw them, so a stream of them produced no forensic file at all — the 0.4.12
  changelog claim that the stream preserves suspect samples was false of the
  shipped code. The split now happens at the plausibility gate: an impossible
  reading still makes its rule abstain, by being withheld from the engine
  rather than erased.
- **Signal age is measured on the monotonic clock.** A backward wall-clock step
  (NTP, DST, VM resume) made one `/rules` payload report a rule `starved` and
  its signal `live` at once; a forward step flushed a healthy machine to
  `stale` and emptied `/headroom`. The engine already measured starvation
  monotonically, so the two now agree by construction.
- `is_credible`'s docstring inverted its code. Behaviour is unchanged and now
  stated as one principle: **absent** information is trusted (an unknown
  `source_id` defaults to healthy, so a bookkeeping gap cannot mute a rule),
  **present but unrecognised** is not.

## [0.4.12] — 2026-09-07 — One liveness verdict

### Fixed

- **A correct alarm retracted itself.** `PolicyEngine._track_starvation` cleared
  `rule.starved` on ANY arriving sample, with no test of whether the sample
  meant anything. On 2026-09-03 at 12:46:48, 17.5 hours after both GPU
  core-temp rules were correctly starved, the wedged NVML session began
  publishing a constant `0.0 °C` — and the engine logged `state: recovered`,
  "rule is guarding again". `/health` dropped from 2 starved rules to 1 and
  `/headroom` began publishing **1.0**, perfect headroom, for a rule that could
  never fire. That is worse than never alarming, because it manufactures
  confidence.
- **Liveness is now decided once and rendered everywhere.** Four places
  answered "is this signal trustworthy" and gave four answers: the engine
  (`starved`), `/headroom` (dropped starved rules implicitly), and
  `/headroom/detail` and `/signals` (which included frozen values with no
  mark at all). `ServiceState.liveness()` is the single verdict —
  `never` / `suspect` / `stale` / `live` — computed from two facts that are not
  judgement calls: the sample's age, and the health of the collector that
  produced it.
- **The engine now receives only credible samples**
  (`service.split_by_credibility`). Fixing it at that shared entrance means
  "any arriving sample clears starvation" becomes true again, so the pure
  engine and its tests are untouched. Note this matters for exactly one
  collector: nvml is the only one that returns partial samples while DEGRADED
  (system and lhmlib return `{}`, amd goes FAILED) — and those partials were
  the wedge.
- **`/headroom` now accounts for every kill rule**, in exactly one of
  `per_rule` or the new `excluded` map. Previously a starved rule vanished from
  the payload with no record of why — it had no `last_value`, so it hit an
  early `continue` — while a rule reading a fresh garbage zero stayed in the
  fold at 1.0. That is how the two headroom endpoints came to describe
  different machines.

### Added

- `signals.is_credible(sample, collector_health_name)` — the pure predicate.
- `liveness` and `age_s` on every signal in `/signals` and `/headroom/detail`,
  and `liveness` on every rule in `/rules`. Non-live signals are **marked, never
  removed**: a consumer has to be able to see and name a dead signal, and
  dropping it is precisely how a partial failure becomes invisible downstream.
- `/health.signals_not_live` — the count was already there and was not enough;
  a reader cannot act on "1". Each entry names the signal, its verdict, its age
  and the rule it leaves unguarded.
- The forensic stream marks suspect samples rather than dropping them. "What
  was the sensor saying while the guard was off" is the question that file
  exists to answer.

All wire additions are additive; a consumer that does not know the fields is
unaffected, and Kiroshi already honours `liveness` when it appears.

## [0.4.11] — 2026-09-07 — Surviving a driver swap, and one honest headroom

The release that carries the two 2026-09-05 headroom fixes to the fleet. They
had been committed and pushed for two days while every host ran the 09-02
build, which is its own lesson: committed is not deployed.

### Fixed

- **A boot-start service outlived the driver it opened NVML against.** Chronos
  booted, AT-Field started 25 s later against driver 610.88, and Windows PnP
  installed 616.56 ten minutes after that. The session held dead handles for
  4.2 days: GPU 1's calls raised (six signals frozen), GPU 0's returned
  NVML_SUCCESS with `core_temp_c = 0.0` and `power_w = 0.041`. Both GPU
  core-temp kill rules were inert and `/headroom` published 1.0 for one of
  them. The collector now rebuilds its session on sustained DEGRADED (with
  monotonic backoff), watches the installed driver version out-of-band via
  `nvml.dll`'s FileVersion, and — bounded to once per process, above a 120 s
  uptime floor, and only on the driver-swap witness — exits 3 so NSSM can hand
  it a fresh process, which is the documented cure for a library/kernel-module
  mismatch.
- **One failed session rebuild permanently blinded the NVML collector.**
  `_reinit_session()` clears `_handles` on failure and `sample()` returned `{}`
  for an empty handle list, short-circuiting the health accounting and every
  recovery path. A collector publishing nothing looks exactly like a quiet one,
  so nothing noticed.
- **`is_plausible` accepted 0.0 °C.** The celsius floor moves from −50 to 5.
  Powered silicon sits above ambient; a running machine reporting 0 °C is
  reporting nothing. The trade, stated plainly: a machine booted in a
  sub-freezing room has its first samples rejected and its thermal rules starve
  until the silicon passes 5 °C — loud, visible and self-correcting, in place of
  a silent four-day outage.
- **`/headroom` was a one-way ratchet for any thermal rule** (`4a7e799`, from
  2026-09-05). `(threshold − latest)/threshold` treats 0 °C as idle, so a 90 °C
  wall put SAFE at ≤58.5 °C and a loaded 32-core box could only ever shrink.
  Thermal headroom is now `(threshold − mean)/thermal_band_c` with the band
  authored per rule and published as a fact, which also lets the consumer delete
  its own private copy of that limit.
- **The two headroom endpoints described the same machine with different
  arithmetic** (`c79d1c3`, from 2026-09-05) — a 60 s median against a per-rule
  mean, 52% apart on a ramp. One `_detail_center` now backs both.

## [0.4.4] — 2026-06-28 — Reliable in-place upgrades

### Fixed

- **Upgrade-over-running-service race.** Installing a new release on top of an
  existing AT-Field install could leave the service in a half-upgraded state:
  the new `atfield-service.exe` got written, but stale `.pyc` files under
  `_internal/atfield/` did not (the old service was still holding them open
  during NSIS file replacement). The new exe then loaded the old bytecode and
  `/health` would report the *previous* version even though the registry said
  the new one. In some cases the service also failed to start at all after the
  upgrade, requiring a manual `sc start ATFieldWatchdog`. Hardened in three
  layers:
  - `uninstall_service.ps1` now force-kills any lingering `atfield-service`,
    `atfield-sensors`, and `atf` processes after `nssm remove`, waiting up to
    10s with a 250ms poll. This is what the NSIS pre-uninstall hook calls
    during upgrades, so files are truly unlocked before NSIS replaces them.
  - `install_service.ps1` does the same defensive kill at startup, in case it
    is invoked outside the NSIS hook (e.g. `atf install` on a manual rerun).
  - `install_service.ps1` now polls for `Get-Service` to reach `Running` for
    up to 30s after `nssm start`, instead of trusting the first status read
    after a 2s sleep. NSSM returns the moment SCM accepts the start request,
    not when the PyInstaller bundle has finished its (sometimes slow) cold
    bootstrap on a freshly-extracted install.

  Net effect: upgrading from any prior 0.4.x to 0.4.4+ is a single click with
  no manual `sc start` and no stale-bytecode mismatch.

## [0.4.3] — 2026-06-27 — CPU utilization, signal category tabs

### Added

- **CPU utilization signal.** The `system` collector now emits
  `system.cpu_used_percent` (system-wide busy %, via psutil; primed in
  `probe()` so the first sample is a real value, not the 0.0 cold-start
  artifact). Shows up as "CPU used (%)" on the dashboard. No new kill-rule
  ships with it -- high CPU during training is expected, not pathological;
  CPU package temp already covers the actual damage case.
- **Signals screen category tabs.** A new **All / GPU / CPU / Memory** tab
  strip filters the grid down to one bucket at a time, with live counts
  next to each label (e.g. "GPU 6"). The active tab persists per machine
  via the `atfield.signal_category` localStorage key. Composes with the
  existing Manage / hide / drag-reorder system -- hidden stays hidden in
  every tab, and "Other" (voltages and anything uncategorized) only
  surfaces under "All" so per-resource views stay tightly scoped.

  VRAM lives under GPU (not Memory) because it's the *GPU's* memory --
  same grouping every hardware monitor uses. The Memory tab is strictly
  system memory pressure (RAM %, commit %, page file %), answering "is my
  box about to OOM / thrash the page file?".

### Added

- **`pip install atfield` is now real.** The release workflow publishes the
  wheel + sdist to PyPI via Trusted Publishing (GitHub OIDC, no stored tokens).
  pip is now the recommended, SmartScreen-free path to the headless watchdog;
  the one-click installer remains the way to also get the tray dashboard.
- **Branded NSIS installer.** The setup wizard now ships the AT-Field logo as
  its icon plus custom header and sidebar artwork (Tokyo-3 dark + the orange
  hexagon), replacing the generic NSIS chrome. Generated reproducibly by
  `scripts/gen_installer_images.py`.

### Changed

- **Repositioned: "built for AI rigs, useful for any heavy GPU/CPU workload."**
  README, PyPI description, tray store copy, and the About modal now lead with
  the broader hardware-protection story (renders, sims, overclock testing,
  general OOM protection) while keeping AI training as the hero use case.
  README also gains badges and broadened search keywords for discoverability.
- **First-launch tray toast reworded** from "AT-Field is watching" to
  "AT-Field is on guard" with a protection-focused body (less surveillance-y).

The one-step installer shipped in 0.4.0 worked on the dev machine but silently
failed to register the watchdog on a truly clean PC ("service unreachable"
after install). Three independent clean-machine bugs are fixed here.

### Fixed

- **Installer hook pointed at the wrong path.** Tauri v2 stages bundle
  resources directly under the install dir (`$INSTDIR\atfield\…`), but the
  NSIS post-install/pre-uninstall hooks called `$INSTDIR\resources\atfield\…`.
  That path never existed, so the service installer script never ran. The dev
  machine masked it because it already had the service from an earlier setup.
- **`install_service.ps1` aborted on a clean machine.** Its idempotency probe
  ran `nssm status <service>`; for a not-yet-installed service NSSM writes
  "Can't open service!" to stderr, which under `$ErrorActionPreference='Stop'`
  PowerShell promotes to a terminating error — killing the install before it
  could register anything. The existence check now uses
  `Get-Service -ErrorAction SilentlyContinue` (no side effects).
- **NSSM is now bundled** (win64 2.24) instead of downloaded from `nssm.cc` at
  install time. The download step routinely returned HTTP 503 and was the most
  fragile part of setup; `install_service.ps1` now copies the vendored copy
  shipped beside it and only falls back to the network when one isn't present.

### Changed

- Documentation and code comments corrected to reference the real
  `…\AT-Field\atfield\` bundle path (not `…\resources\atfield\`).

## [0.4.0] — 2026-06-24 — One-step install, dashboard polish, hardened sensors

### Added

- **One-step elevated installer.** The Windows installer is now a per-machine
  install whose NSIS post-install hook registers the `ATFieldWatchdog` service
  automatically (and the pre-uninstall hook removes it on uninstall). The
  single UAC consent at launch covers the whole setup — there's no separate
  in-app "Install watchdog" step. The dashboard's Install/Uninstall watchdog
  buttons remain as a repair/fallback path.
- **About modal** with the app version, support links (GitHub star, Buy me a
  coffee), open-source credits, and a nod to its namesake.
- **Signal hide/show** with persisted per-signal visibility, plus
  priority-based ordering of both signals and rules and a "Reset order"
  control.
- **`grant_service_control.ps1`** to grant a non-elevated user start/stop
  control of the watchdog service (no UAC for routine restarts).

### Changed

- **Default theme renamed to "Tokyo-3"** (the calm, no-bloom out-of-box look).
  Saved values from the earlier ids (`nerv`, `civvie`) migrate forward so
  existing users aren't reset to default after upgrade.
- **LHM sensor transport rebuilt: library helper instead of the web
  server.** AT-Field now reads `LibreHardwareMonitorLib.dll` directly via a
  small bundled .NET helper (`atfield-sensors.exe`, from
  `helper/AtfieldSensors.cs`, built with the in-box C# compiler) that streams
  sensors as JSON lines — see `src/atfield/collectors/lhmlib.py`. This
  replaces the fragile LHM GUI/HTTP web-server path (which depended on a
  `http://+:<port>/` URL ACL, a Session-0 WinForms GUI, and silently
  swallowed listener failures). Verified delivering CPU package temp and
  per-GPU memory-junction temp as `LocalSystem`. The legacy LHM GUI is no
  longer auto-started (opt-in via `ATFIELD_RUN_LHM_GUI=1`).
- **Dashboard polish:** a 4-role color model across the EVA themes;
  disabled-rule cards now name the missing collector and link to the fix; the
  Events screen was redesigned for at-a-glance crash triage; sparklines
  rescale with the threshold as a ceiling for consistent readability; and the
  GPU "VRAM junction temp" signal was renamed "VRAM temp".
- **Lower idle cost:** idle CPU usage cut ~7x and LHM startup hardened.
- **Docs:** `install.md` is now a lean user guide; the installer-build steps
  (and the service-must-be-stopped file-lock gotcha) moved to `packaging.md`.

### Removed

- **HWiNFO Shared Memory collector** (added earlier in this unreleased
  cycle, never shipped in a tagged release). The free version's 12-hour
  Shared-Memory cap (auto-deactivates and requires manual re-enabling) and
  the inability to enable it programmatically made it unreliable for an
  always-on watchdog. The bundled LHM library helper already provides the
  same watchdog-relevant signals (CPU package temp, GPU memory-junction
  temp, PSU rail voltages) for free, forever, with zero configuration. May
  return later as an optional third-party plugin.

### Fixed

- **Installer packaging:** bundle the headless sensor helper and all
  LibreHardwareMonitor DLLs, and resolve the install scripts deterministically
  under `_internal/scripts`, so a clean-machine install has working sensors.

## [0.3.0] — 2026-05-15 — Robustness, forensics, and sensor coverage

This release is the response to a hard system reboot the user
experienced during a flux-fill workload on dual RTX 5090s. The
investigation surfaced three product gaps: no per-tick history that
survived the crash, no PSU rail voltage monitoring, and a brittle
LHM-config approach that broke between LHM versions. v0.3 closes
all three plus surfaces the new failure modes in the dashboard.

### Added

- **Default `vram-pressure` rule** (`gpu.*.vram_used_percent` @ 92%,
  30s window, 75% fraction-over). Catches CUDA OOM — the #1 training
  crash cause and previously uncovered by the defaults. Tier metadata
  added so the slider Aggressive/Normal/Relaxed presets work
  immediately. Auto-disables on rigs without a GPU collector.
- **`/health.lhm_supervisor`** field exposes the per-spawn supervisor
  status (running / http_ready / pid / restart_count / last_error /
  next_retry_at) plus a derived single-token `state` (`ready`,
  `process_up_no_http`, `backoff`, `stopping`, `down`) for switch-on-
  string UI rendering. The dashboard's StatusScreen renders a
  `SupervisorPill` on the LHM collector card with state-specific
  detail (PID + restart count when ready, retry countdown when in
  backoff, the supervisor's error string when `process_up_no_http`).
- **First-launch tray toast.** When the autostart writer registers
  the tray for the first time on a user account, fires a system
  notification pointing to the Win11 overflow chevron — addressing
  the "tray didn't show up after reboot" report (which was actually
  Win11 hiding new tray icons by default; autostart was working
  correctly all along).
- **Forensic rolling buffer** (`src/atfield/forensics.py`). Every
  sampled signal is staged in memory and flushed to
  `%ProgramData%\ATField\forensics.jsonl` every 5 seconds. The
  previous run's file is rotated to `forensics-prev.jsonl` (with two
  more numbered archives behind it) on service start, so a hard
  system crash (Kernel-Power 41, BSOD, power loss) doesn't take the
  pre-crash signal history with it. Format is append-only JSONL --
  the only format that's guaranteed partially-readable after a power
  loss. Auto-rotates at 50 MB; ~250 MB on-disk cap.
- **`atf forensics` CLI** for reading the rolling buffer.
  `--since 5m / 1h / 24h / all`, `--signal <substring>`, output as
  `--format table | jsonl | csv`. Includes the previous run's
  archive by default so it works right after a crash without
  manually concatenating files.
- **Rail voltage signals** from LibreHardwareMonitor: when LHM
  enumerates them, AT-Field now exposes `system.psu_12v_volts`,
  `system.psu_5v_volts`, `system.psu_3v3_volts`, and
  `system.cpu_vcore_volts`. Catches PSU sag patterns that correlate
  with NVIDIA TDR / Kernel-Power 41 events on high-transient cards.
  No default rules ship -- thresholds depend on PSU quality and
  board design; users can add a rule via the slider after watching
  their own baseline.
- **`docs/sensors.md`**: full strategy doc covering the layered
  sensor stack (NVML → ROCm-SMI → psutil → bundled LHM →
  auto-detected HWiNFO), license matrix, and roadmap for v0.3
  (HWiNFO Shared Memory collector) and v0.4 (kernel-mode driver).
- **`atf doctor`** now reports the forensic buffer's freshness as
  one of its checks, distinguishing a fresh install (no buffer
  yet) from a stale buffer (service stopped sampling).

### Fixed

- **LHM 0.9.6 compatibility regression.** The v0.2 approach of shipping
  a static pre-baked `LibreHardwareMonitor.config` next to the binary
  broke when LHM 0.9.6 began rewriting the file from its in-memory
  defaults on first boot, silently disabling the HTTP server and
  leaving the dashboard "Degraded". Replaced with `atfield.lhm_config`
  + a supervisor pre-spawn hook: every time the supervisor spawns LHM
  it merges the AT-Field-required keys (`runWebServerMenuItem=True`,
  `webServerPortNumeric.Value=<port>`, `startMinMenuItem=True`,
  `minimizeToTrayMenuItem=True`, `checkUpdatesAtStartMenuItem=False`)
  into whatever's currently on disk, preserving any unrelated keys
  the user set via the LHM UI. Atomic write (temp file + `os.replace`)
  so a power loss mid-write can't leave an unparseable config.
  Version-agnostic: any LHM 0.9.x release that honors the standard
  .NET `appSettings` schema works.
- **LHM HTTP-ready probe.** The supervisor now polls
  `127.0.0.1:<port>` for up to 15 s after spawn and records a clear
  `LhmStatus.last_error` if the server doesn't come up — distinguishing
  "process is alive but server never bound" from "process exited"
  on the dashboard. New `LhmStatus.http_ready` boolean exposes the
  result to the API.

### Changed

- **GPU/CPU device detection in the LHM collector** now matches
  vendor names ("NVIDIA GeForce RTX 5090", "Intel Core i9-13900K",
  "AMD Ryzen 9 7950X3D") rather than requiring the literal word
  "GPU"/"CPU" in the device label, which LHM rarely uses.

- **Per-rule advanced controls** on the Rules tab. Threshold slider was
  the v0.2 primary control; this expands the "Advanced…" toggle on each
  card to let the user edit `window_s` (sustained-for seconds),
  `cooldown_s` (per-rule override of the post-action cooldown), and
  `action` (kill / throttle / log). Each editor commits debounced and
  surfaces server validation errors inline.
- **`PATCH /rules/<base_rule>` accepts a multi-field body**. Beyond the
  v0.2 `{threshold}`-only contract, the API now accepts any subset of
  `{threshold, window_s, cooldown_s, action, min_fraction_over}` in a
  single request. Each field is bounds-checked before the comment-
  preserving on-disk rewrite.
- **`config_writer.update_rule_field()`**: generalized
  comment-preserving, atomic-write rule field mutator. Replaces an
  existing field line in place when present, injects a new one at the
  end of the rule block when not (e.g. `cooldown_s` often omitted from
  defaults). The dashboard whitelists which fields it's allowed to
  mutate via `MUTABLE_RULE_FIELDS`.

### Changed

- **`update_rule_threshold` is now a thin wrapper** over
  `update_rule_field`. Existing callers (CLI, profile presets) keep
  their contract; multi-field PATCH callers use the generalized writer.
- **`/rules` GET surfaces `cooldown_s`** so the editor can show what's
  actually on disk vs. inheriting from
  `kill.post_kill_cooldown_seconds`.

## [0.2.0] — Tauri tray app + dashboard

User-mode tray icon and dashboard alongside the LocalSystem watchdog
service. The watchdog itself is unchanged on the wire (same
`config.toml`, same `events.jsonl`, same kill semantics); the tray adds
a way to *see* what it's doing without grepping logs.

### Added

- **Tauri tray app + dashboard.** Always-on tray icon (Healthy /
  Degraded / Alerting / Down) with a right-click menu (Pause for
  30 m / 1 h / 4 h / Until reboot, Open events.jsonl, Open
  watchdog.log, About, Quit). Left-click toggles the main dashboard
  window. Closing the window hides it -- the tray is the persistent
  surface, the window is a lens.
- **Localhost HTTP API on `127.0.0.1:8765`** (`http.server`-only, no
  FastAPI). Endpoints: `GET /health`, `/signals`, `/signals/history`,
  `/rules`, `/events`; `POST /pause`, `/unpause`, `/reload`,
  `/profile`; `PATCH /rules/<name>`. Loopback bind by default.
- **Dashboard tabs:** Signals (drag-and-drop sortable sparkline grid;
  click a tile to drill into 1 h / 6 h / 24 h history with
  multi-resolution downsampling), Rules (per-rule cards + threshold
  sliders), Events (audit log tail with click-to-expand JSON), Status
  (collector health, version, uptime).
- **Per-rule threshold sliders** with live "Aggressive / Normal /
  Relaxed" tier tooltip while dragging. Debounced PATCH on release;
  service hot-reloads the engine without restart.
- **Profile preset row** (Aggressive / Normal / Relaxed / Custom).
  Custom auto-illuminates when any slider diverges from the canonical
  preset.
- **Kill notifications:** Windows system toast via
  `tauri-plugin-notification` plus an in-app red banner. Headline
  reads "killed train.py" -- the script is extracted from the killed
  process tree's command line and persisted into `events.jsonl` and
  `/health.last_action.script`.
- **HKCU\Run autostart** for the tray app via `winreg`. Idempotent;
  no UAC prompt; user can disable from Task Manager → Startup.
- **Multi-resolution signal history** server-side: 1 Hz for the last
  hour, 10 s averages for 1 – 6 h, 60 s averages for 6 – 24 h. ~115 KB
  per signal.
- **Atomic comment-preserving config rewrites** for slider edits via
  a regex-based mutator (no new TOML round-trip dependency).
- **Brand assets** under `brand/`: hand-painted AT-Field logo set
  with size variants for tray, taskbar, and installer icons.

### Changed

- **Default tray window: 1160 × 720** (was 720 × 720) so the
  two-column Signals grid lands on first launch.
- **Default tab → Signals.** The live data view is what people open
  the dashboard *for*; Status moved to last position.
- **Sparkline color ramp:** brand-coherent (warm slate → brand
  orange at threshold → deep red over) instead of the
  high-saturation plasma colormap. Color is anchored to the value's
  *distance from threshold* rather than the visible Y range, so it
  reads consistently regardless of zoom.
- **Sparkline opacity gradient:** quadratic curve with peaks at
  ~100% opaque and troughs at ~30%. Spikes pop, quiet stretches
  recede.
- **Signal display names** rewritten for glanceability:
  `gpu.0.core_temp_c → "GPU 0 Core Temp (°C)"`. Bytes-suffixed
  signals are hidden from the default Signals grid (their percent
  companion shows the same intensity in a more glanceable unit);
  bytes still on the wire for power-user tooling.
- **System memory signals** renamed to match Windows Task Manager
  terminology: `system.commit_percent → "Committed memory (%)"`,
  `system.swap_used_percent → "Page file used (%)"`.
- **CPU rename:** "CPU package" → "CPU" everywhere user-facing.
- **Rules UI:** humanized titles + descriptions ("GPU running hot")
  instead of raw rule names. Trigger thresholds and lines drawn in
  brand red.
- **Refresh button** now bumps a `refreshGen` counter every screen
  subscribes to, so one click refreshes every poll loop
  simultaneously.

### Fixed

- SVG `<text>` elements inherit `var(--font-sans)` instead of
  falling back to Times New Roman.
- "Service unreachable" copy in the dashboard header now suggests
  concrete next steps (start the service, check the port).

## [0.1.0] — Initial watchdog

First public release. The complete watchdog loop with no UI: a Python
service running as `LocalSystem`, configured by `config.toml`, with an
audit trail in `events.jsonl`.

### Added

- **Conservative-profile defaults** (PLANNING.md §3 / §8): five rules
  for VRAM-junction, GPU-core, system-RAM, pagefile, and CPU-package
  temperature thresholds.
- **Three-tier collector stack:**
  - Tier 1 / NVML (`pynvml`) for per-GPU temps, VRAM usage, power
    draw.
  - Tier 2 / `psutil` for system RAM, swap, CPU.
  - Tier 3 / LibreHardwareMonitor HTTP plugin for VRAM-junction temp
    on consumer GPUs and CPU-package temp.
- **Sliding-window rule evaluation:** N-of-M samples over threshold
  triggers an action. Per-rule cooldowns prevent action storms.
- **Process-tree-aware kill:** walks the tree, finds the launcher
  parent (the dispatcher you actually want to kill), respects
  configurable `killable` / `launcher` / `never_kill` allowlists.
- **Audit trail:** every signal sample, rule verdict, and action is
  appended to `events.jsonl`. Watchdog stdout/stderr to
  `watchdog.log`.
- **CLI:** `atf install`, `atf uninstall`, `atf run`, `atf status`,
  `atf show-config`, `atf events`. Service registration via NSSM.
- **PowerShell installer** (`scripts/install_service.ps1`) that
  downloads NSSM, registers the service as `LocalSystem`, sets it to
  auto-start, and starts it.
- **Multi-OS CI** (Windows + Linux + macOS) running 129 tests with
  ruff lint.

[Unreleased]: https://github.com/alonsorobots/at-field/compare/v0.4.4...HEAD
[0.4.4]: https://github.com/alonsorobots/at-field/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/alonsorobots/at-field/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/alonsorobots/at-field/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/alonsorobots/at-field/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/alonsorobots/at-field/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/alonsorobots/at-field/releases/tag/v0.3.0
[0.2.0]: https://github.com/alonsorobots/at-field/releases/tag/v0.2.0
[0.1.0]: https://github.com/alonsorobots/at-field/releases/tag/v0.1.0
