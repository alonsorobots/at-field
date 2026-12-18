/*
 * Display formatting utilities used by every screen.
 *
 * All "the API says X, the UI should say Y" translations live here so
 * the screens stay declarative and the rules for naming things stay in
 * one place. Anything you'd want to tweak after a friend tries the app
 * lives in this file.
 */

import type { EffectiveRuleView } from "./api";

// ─────────────────────────────────────────────────────────────────────
// Script name extraction (kill report headline)
// ─────────────────────────────────────────────────────────────────────

const PY_VALUELESS_SHORT_FLAGS = new Set("BOdEhiIqRsSuvVx".split(""));
const PY_VALUE_TAKING_SHORT_FLAGS = new Set(["-W", "-X", "-c"]);

function basename(p: string): string {
  if (!p) return p;
  const idx = Math.max(p.lastIndexOf("\\"), p.lastIndexOf("/"));
  return idx >= 0 ? p.slice(idx + 1) : p;
}

/**
 * Best-effort "what was the user actually running?" extraction from a
 * process cmdline. Mirrors `script_name_from_cmdline` in the Python
 * actuator -- kept in sync so old events.jsonl entries (written before
 * the server-side helper landed) still get a friendly headline.
 *
 * Examples:
 *   ['python.exe', 'train.py', '--lr', '1e-4']         → 'train.py'
 *   ['python.exe', '-m', 'torch.distributed.run', ...] → 'torch.distributed.run'
 *   ['python.exe', '-u', 'scripts/train.py']           → 'train.py'
 *   ['powershell.exe', '-File', 'C:\\foo\\bar.ps1']    → 'bar.ps1'
 *   ['cmd.exe', '/c', 'run.bat']                       → 'run.bat'
 *   ['python.exe', '-c', 'import torch; ...']          → '<inline -c>'
 *   ['python.exe']                                     → null
 */
export function extractScriptName(cmdline: string[] | undefined | null): string | null {
  if (!cmdline || cmdline.length < 2) return null;
  const argv = cmdline.slice(1);

  let i = 0;
  while (i < argv.length) {
    const arg = argv[i];

    if (arg === "-c") return "<inline -c>";
    if (arg === "-Command") return "<inline -Command>";

    if (arg === "-m") return i + 1 < argv.length ? argv[i + 1] : null;

    const lc = arg.toLowerCase();
    if ((lc === "-file" || lc === "-f") && i + 1 < argv.length) {
      return basename(argv[i + 1]);
    }
    if ((arg === "/c" || arg === "/k" || arg === "/C" || arg === "/K") && i + 1 < argv.length) {
      return basename(argv[i + 1]);
    }
    if (arg === "--") {
      return i + 1 < argv.length ? basename(argv[i + 1]) : null;
    }
    if (arg.startsWith("--")) {
      i += 1;
      continue;
    }
    if (arg.startsWith("-") && arg.length >= 2) {
      if (PY_VALUE_TAKING_SHORT_FLAGS.has(arg)) {
        i += 2;
        continue;
      }
      const stripped = arg.replace(/^-+/, "");
      if (stripped && stripped.split("").every((c) => PY_VALUELESS_SHORT_FLAGS.has(c))) {
        i += 1;
        continue;
      }
      i += 1;
      continue;
    }
    return basename(arg);
  }
  return null;
}

// ─────────────────────────────────────────────────────────────────────
// Signal display name
// ─────────────────────────────────────────────────────────────────────

/**
 * Convert a wire signal name to a human label.
 *
 * Wire names are dotted, lowercase, machine-friendly (e.g.
 * `gpu.0.core_temp_c`); display names are Title Case with the unit in
 * parens (e.g. "GPU 0 Core Temp (°C)"). Unknown signals fall back to a
 * best-effort prettifier so we never show literal `foo.bar.baz` to the
 * user — but please add a real entry here when you wire up a new signal.
 */
export function signalDisplayName(wire: string): string {
  const explicit = SIGNAL_NAMES[wire];
  if (explicit) return explicit;

  // Pattern-match common shapes: gpu.<n>.<metric> and system.<metric>.
  const gpuMatch = wire.match(/^gpu\.(\d+)\.(.+)$/);
  if (gpuMatch) {
    const idx = gpuMatch[1];
    const metric = gpuMatch[2];
    return `GPU ${idx} ${metricLabel(metric)}`;
  }
  const sysMatch = wire.match(/^system\.(.+)$/);
  if (sysMatch) {
    return `System ${metricLabel(sysMatch[1])}`;
  }
  return prettify(wire);
}

const SIGNAL_NAMES: Record<string, string> = {
  // Curated overrides where the auto-generator would produce something
  // awkward. Keep alphabetized.
  //
  // Naming convention:
  //   * "RAM used"          — physical memory (what Task Manager calls
  //                            "Memory" / "In use"). The most intuitive label.
  //   * "Committed memory"  — RAM + page file backed virtual commit. This
  //                            is what actually triggers OOM-class failures
  //                            on Windows; the OS calls this "Commit Charge"
  //                            and Task Manager labels it "Committed".
  //   * "Page file used"    — page file alone. Rarely the metric you want
  //                            in isolation; included for power users.
  "gpu.processes": "GPU process count",
  "system.commit_percent": "Committed memory (%)",
  "system.ram_used_percent": "RAM used (%)",
  "system.swap_used_percent": "Page file used (%)",
  "system.cpu_package_temp_c": "CPU temp (°C)",
  "system.cpu_used_percent": "CPU used (%)",
};

/** Signal-display filter: returns false for signals we don't want surfaced
    in the default UI. Currently hides every `*_bytes` signal because the
    `*_percent` companion already conveys the same intensity in a more
    intuitive unit. The bytes signals still exist on the wire (history,
    /signals API, audit) so power-user tooling can read them; this only
    keeps the dashboard from showing two cards per resource. */
export function isDefaultDisplaySignal(wire: string): boolean {
  if (wire.endsWith("_bytes")) return false;
  return true;
}

// ─────────────────────────────────────────────────────────────────────
// Signal priority ordering (shared by Signals grid + Rules list)
// ─────────────────────────────────────────────────────────────────────

/**
 * Default display order of the signal tiles, lowest rank first. This is the
 * order the OPERATOR LOOKS AT things (user, 2026-12-01: "CPU temp and GPU
 * utilization are what I look at most"), not a severity ranking:
 *
 *   0  CPU temperature                    -- the most-watched number
 *   1  GPU utilization (per card)         -- "is the GPU actually working?"
 *   2  GPU temperatures (core, memory junction / hot spot)
 *   3  any other temperature sensor
 *   4  system memory: RAM used, then committed memory
 *   5  GPU memory (VRAM used)
 *   6  CPU load
 *   7  power (GPU board power, CPU package power)
 *   8  the rest: process counts, fault rates, commit limit, unknowns
 *   9  page file, voltages (hidden by default)
 *
 * Inside a tier, GPU signals sort by CARD INDEX first (numerically, so
 * gpu.2 < gpu.10), then by the metric order below -- each card's readings
 * stay together (GPU 0 core, GPU 0 junction, GPU 1 core, GPU 1 junction).
 * Remaining ties break on the wire name.
 *
 * Shared by the Signals grid, the category tabs and the Rules list so every
 * screen agrees on what is at the top. Changing this changes the DEFAULT
 * only; a user's own drag order is kept (see signal-order.ts for the rule).
 */
export function signalPriorityRank(s: string): number {
  if (s === "system.cpu_package_temp_c" || (s.includes("cpu") && s.endsWith("_temp_c"))) return 0;
  if (/^gpu\.\d+\.util_percent$/.test(s)) return 1;
  if (/^gpu\.\d+\..*_temp_c$/.test(s)) return 2;
  if (s.endsWith("_temp_c")) return 3;
  if (s === "system.ram_used_percent" || s === "system.commit_percent") return 4;
  if (s.includes("vram_used")) return 5;
  if (s === "system.cpu_used_percent") return 6;
  if (s.endsWith("power_w")) return 7;
  if (s.includes("swap_used") || s.endsWith("_volts")) return 9;
  return 8;
}

/** Within-tier order of a signal's metric (smaller first). */
const METRIC_ORDER: readonly string[] = [
  "system.ram_used_percent", // RAM before commit
  "system.commit_percent",
  "core_temp_c", // GPU core before its memory junction / hot spot
  "mem_junction_temp_c",
  "hotspot_temp_c",
];
function metricOrder(s: string): number {
  for (let i = 0; i < METRIC_ORDER.length; i++) {
    const m = METRIC_ORDER[i];
    if (s === m || s.endsWith(`.${m}`)) return i;
  }
  return METRIC_ORDER.length;
}

function gpuIndex(s: string): number {
  const m = /^gpu\.(\d+)\./.exec(s);
  return m ? Number(m[1]) : -1; // system / fleet-wide signals ahead of per-card ones
}

/** Comparator form of {@link signalPriorityRank} (see there for the order). */
export function compareSignalPriority(a: string, b: string): number {
  return (
    signalPriorityRank(a) - signalPriorityRank(b) ||
    gpuIndex(a) - gpuIndex(b) ||
    metricOrder(a) - metricOrder(b) ||
    a.localeCompare(b)
  );
}

// ─────────────────────────────────────────────────────────────────────
// Signal categories (Signals-screen filter tabs)
// ─────────────────────────────────────────────────────────────────────

/**
 * Coarse "what part of the rig is this about?" bucket. Drives the
 * All/GPU/CPU/Memory tab filter on the Signals screen and any future
 * grouping UI.
 *
 *   "gpu"     -- everything on a GPU card: core/VRAM temps, util, power,
 *                VRAM bytes/percent, per-GPU process count. VRAM lives
 *                here (not "memory") because it's *the GPU's memory* --
 *                Task Manager, GPU-Z, and every hardware monitor group
 *                it the same way, and it makes the GPU tab a complete
 *                "everything about this card" view.
 *   "cpu"     -- system.cpu_* (package temp, used %, future per-core).
 *   "memory"  -- *system* memory pressure only: RAM %, commit %, page
 *                file %. Not GPU VRAM. The tab answers "is my box about
 *                to OOM / thrash the page file?".
 *   "other"   -- voltages, fan speeds, and anything we haven't bucketed.
 *                These only show under the "All" tab so the per-category
 *                views stay tightly scoped.
 */
export type SignalCategory = "gpu" | "cpu" | "memory" | "other";

export function signalCategory(wire: string): SignalCategory {
  if (/^gpu\./.test(wire)) return "gpu";
  if (/^system\.cpu_/.test(wire)) return "cpu";
  if (/^system\.(ram_|swap_|commit_|page)/.test(wire)) return "memory";
  return "other";
}

/**
 * Is this a temperature signal, wherever it lives?
 *
 * Deliberately NOT a `SignalCategory`. Those buckets are mutually exclusive
 * and answer "what device is this?"; temperature cuts ACROSS them -- a GPU
 * core temp is both GPU and temp. Modelling it as a predicate keeps
 * `signalCategory` total and single-valued (the counts and the per-device
 * tabs depend on that) while still letting the tab strip offer "every
 * temperature on this box, at a glance", which is the view you want when
 * you are asking "is anything cooking?" rather than "how is the GPU?".
 *
 * Matches on the unit suffix rather than a name list so a newly added
 * sensor -- a VRM, a drive, a second CPU package -- is included the day it
 * appears instead of the day someone remembers to update this file.
 */
export function isTemperatureSignal(wire: string): boolean {
  return /_temp_c$/.test(wire);
}

// ─────────────────────────────────────────────────────────────────────
// Signal → collector provenance (for disabled-rule remediation)
// ─────────────────────────────────────────────────────────────────────

export interface SensorSource {
  /** Human label of the collector that *would* provide this signal. */
  collector: string;
  /** One-line, plain-English "how do I get this sensor working?" hint. */
  fix: string;
}

// Metrics NVML reads straight from the NVIDIA driver.
const NVML_GPU_METRICS = new Set([
  "core_temp_c",
  "util_percent",
  "power_w",
  "vram_used_percent",
  "vram_used_bytes",
  "processes",
]);

// Metrics the always-available system collector provides (psutil + Win32).
const SYSTEM_CORE_METRICS = new Set([
  "ram_used_percent",
  "ram_used_bytes",
  "commit_percent",
  "commit_bytes",
  "swap_used_percent",
  "swap_used_bytes",
  "cpu_used_percent",
]);

/**
 * Map a wire signal to the collector that supplies it, so a disabled rule
 * can tell the operator exactly WHICH sensor to fix instead of just "some
 * collector is missing". Mirrors the provenance of the Python collectors:
 *   - NVML            → GPU core temp / util / power / VRAM use / proc count
 *   - System          → RAM / commit / pagefile (built-in, cross-platform)
 *   - LHM             → everything board-level: VRAM junction & hot-spot
 *                       temps, rail/core voltages, fan speeds, CPU pkg temp
 *
 * The last bucket is the catch-all because those are the signals that
 * actually go missing in practice (NVML and the system collector are
 * almost always present).
 */
export function sensorSourceForSignal(signal: string): SensorSource {
  const gpu = signal.match(/^gpu\.\d+\.(.+)$/);
  if (gpu && NVML_GPU_METRICS.has(gpu[1])) {
    return {
      collector: "NVIDIA driver (NVML)",
      fix: "Install an NVIDIA driver (≥ 535) plus nvidia-ml-py, then restart the service.",
    };
  }
  const sys = signal.match(/^system\.(.+)$/);
  if (sys && SYSTEM_CORE_METRICS.has(sys[1])) {
    return {
      collector: "System collector",
      fix: "This one is built in and should always be available -- the Status tab will show why it failed.",
    };
  }
  return {
    collector: "LibreHardwareMonitor (bundled sensor helper)",
    fix: "Board & VRAM sensors come from the bundled LibreHardwareMonitor library helper. Check the lhm collector on the Status tab; if it's down, the helper binary is missing or couldn't start.",
  };
}

function metricLabel(metric: string): string {
  // gpu.0.core_temp_c -> "Core temp (°C)"
  // gpu.0.power_w -> "Power (W)"
  // gpu.0.vram_used_percent -> "VRAM used (%)"
  // gpu.0.vram_used_bytes -> "VRAM used"
  // gpu.0.util_percent -> "Utilization (%)"
  // gpu.0.mem_junction_temp_c -> "VRAM temp (°C)"
  if (metric === "core_temp_c") return "Core temp (°C)";
  if (metric === "mem_junction_temp_c") return "VRAM temp (°C)";
  if (metric === "power_w") return "Power (W)";
  if (metric === "util_percent") return "Utilization (%)";
  if (metric === "vram_used_percent") return "VRAM used (%)";
  if (metric === "vram_used_bytes") return "VRAM used";

  // Trailing _c / _w / _percent / _bytes get peeled off into a unit suffix.
  const m = metric.match(/^(.+?)_(c|w|percent|bytes|count)$/);
  if (m) {
    const [, base, suffix] = m;
    const unit = { c: "(°C)", w: "(W)", percent: "(%)", bytes: "(B)", count: "" }[suffix];
    return `${prettify(base)}${unit ? " " + unit : ""}`;
  }
  return prettify(metric);
}

function prettify(s: string): string {
  return s
    .replace(/[._]/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())
    .trim();
}

// ─────────────────────────────────────────────────────────────────────
// Value formatting
// ─────────────────────────────────────────────────────────────────────

export function formatValue(v: number, unit: string): string {
  switch (unit) {
    case "celsius":
      return `${v.toFixed(0)}°C`;
    case "percent":
      return `${v.toFixed(1)}%`;
    case "watts":
      return `${v.toFixed(0)} W`;
    case "bytes":
      return formatBytes(v);
    case "count":
      return v.toFixed(0);
    default:
      return v.toString();
  }
}

export function formatBytes(v: number): string {
  if (v >= 1024 ** 3) return `${(v / 1024 ** 3).toFixed(2)} GB`;
  if (v >= 1024 ** 2) return `${(v / 1024 ** 2).toFixed(0)} MB`;
  if (v >= 1024) return `${(v / 1024).toFixed(0)} KB`;
  return `${v} B`;
}

export function formatTimeAgo(unixSeconds: number, nowSeconds: number = Date.now() / 1000): string {
  const ageS = Math.max(0, nowSeconds - unixSeconds);
  if (ageS < 60) return `${ageS.toFixed(0)}s ago`;
  if (ageS < 3600) return `${(ageS / 60).toFixed(0)}m ago`;
  if (ageS < 86400) return `${(ageS / 3600).toFixed(1)}h ago`;
  return `${(ageS / 86400).toFixed(1)}d ago`;
}

export function formatTimeOfDay(unixSeconds: number): string {
  return new Date(unixSeconds * 1000).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Hover label, e.g. "Dec 17 10:25:54 PM". The date matters because a 24 h
    window straddles midnight; the year is dropped because history never
    reaches back more than a day. */
export function formatDateTimeShort(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000);
  const date = d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `${date} ${formatTimeOfDay(unixSeconds)}`;
}

// ─────────────────────────────────────────────────────────────────────
// Brand color ramp
// ─────────────────────────────────────────────────────────────────────
//
// Designed to be brand-coherent rather than perceptually uniform:
//
//   t = 0.00   deep warm slate, ~recedes into the dark bg
//   t ↑        builds through dim taupe → faded amber
//   t = 0.85   brand orange (#ff6a13). Anchored to the threshold so
//              "the line is the brand color" means "you're at the trigger"
//   t = 0.95   vermillion (just over)
//   t = 1.00   deep red (way over -- something's wrong)
//
// We don't use a ScientificViz palette like plasma/viridis because:
//   * Their middle hues (pink, magenta, teal, green) compete with our
//     brand orange and turn the dashboard into a candy bowl.
//   * Their "danger" end (yellow) reads as "happy" on dark UI, not "hot".
//   * Brand color recognition matters: if the line turns orange, the user
//     should immediately associate "AT-Field is paying attention here".
//
// The ramp itself is theme-owned -- defined per Eva color scheme in
// lib/theme.ts. getActiveRamp() looks up the active scheme's ramp by
// reading data-theme on <html>, which setTheme() stamps. This commit
// replaced the previous module-level RAMP_BRAND constant; the Tokyo-3
// theme's ramp is byte-identical to RAMP_BRAND, so existing renders
// don't visually change unless the user picks a different theme.

import { getActiveRamp } from "./theme";

/**
 * Sample the active theme's ramp at t ∈ [0, 1] and return a CSS rgb() color.
 *
 * Anchor points (consistent across all themes by construction):
 *   t=0.00  → cool/recedes (theme's bg-adjacent tint)
 *   t=0.85  → "warning" anchor (theme's threshold-marker hue)
 *   t=1.00  → "danger" anchor (theme's over-threshold hue)
 *
 * The math here doesn't care which theme is active; it just walks the
 * 8-stop array. Switching themes via setTheme() makes every subsequent
 * call to rampColor() pick up the new ramp on the next React render.
 */
export function rampColor(t: number): string {
  const ramp = getActiveRamp();
  const clamped = Math.min(1, Math.max(0, t));
  const scaled = clamped * (ramp.length - 1);
  const lo = Math.floor(scaled);
  const hi = Math.min(ramp.length - 1, lo + 1);
  const frac = scaled - lo;
  const a = ramp[lo];
  const b = ramp[hi];
  const r = Math.round(a[0] + (b[0] - a[0]) * frac);
  const g = Math.round(a[1] + (b[1] - a[1]) * frac);
  const blue = Math.round(a[2] + (b[2] - a[2]) * frac);
  return `rgb(${r}, ${g}, ${blue})`;
}

/** Back-compat alias for the prior `plasmaColor` name -- keep callers
    working until we've finished sweeping all references. */
export const plasmaColor = rampColor;

/**
 * Map a single value to its ramp color, anchored at the threshold.
 *
 *   value = 0                    →  rampColor(0.0)   (cool / recessive)
 *   value = threshold * 0.5      →  rampColor(0.42)
 *   value = threshold            →  rampColor(0.85)  (BRAND orange)
 *   value = threshold * 1.30     →  rampColor(1.0)   (deep red)
 *
 * When no threshold is known we fall back to a "neutral informational"
 * tone (brand orange-ish) since we have no danger reference.
 */
export function rampForValue(value: number, threshold: number | null): string {
  return rampColor(rampT(value, threshold));
}

/** Back-compat alias. */
export const plasmaForValue = rampForValue;

/** The actual value→t function. Exposed for callers that want to drive
    the gradient stops (per-Y interpolation in chart components). */
export function rampT(value: number, threshold: number | null): number {
  if (threshold == null) return 0.71; // informational, brand-warm
  if (threshold <= 0) return 0.85;
  if (value <= 0) return 0.0;
  if (value >= threshold) {
    // Beyond the threshold: ramps from 0.85 (at threshold) to 1.0 (at
    // 1.3× threshold, i.e. 30 % over). Past that we clamp to 1.0.
    const u = (value - threshold) / (threshold * 0.30);
    return Math.min(1.0, 0.85 + u * 0.15);
  }
  // Below threshold: linear from 0 (at value=0) to 0.85 (at value=threshold).
  return (value / threshold) * 0.85;
}

// ─────────────────────────────────────────────────────────────────────
// Plasma gradient builder — for SVG <linearGradient> stops along a chart
// ─────────────────────────────────────────────────────────────────────

export interface GradientStop {
  /** "0%" through "100%". 0% is the TOP of the chart (highest value);
      100% is the bottom (lowest value). This matches SVG's default y1/y2
      convention where y1=0% is the top of the bounding box. */
  offset: string;
  color: string;
  /** SVG `stop-opacity` ∈ [0, 1]. Used to fade the bottom of each curve
      toward the background, encoding "intensity within this curve's
      current dynamic range" -- a flat-quiet curve is mostly translucent,
      a spike pops fully opaque at its tip. Independent of the
      threshold-anchored color encoding. */
  opacity: number;
}

/**
 * Build SVG gradient stops for the brand-ramp coloring of a line chart.
 *
 * Critically, color is mapped from value→t via {@link rampT}, NOT from
 * chart-Y position. That means a sparkline showing 24-26 % RAM (well
 * below the 85 % trigger) is mostly cool no matter how zoomed in. A
 * sparkline whose curve crosses the threshold gets brand orange RIGHT
 * at the crossing line. A spike well above threshold gets red at the
 * spike's tip even while the rest of the curve is cool.
 *
 * Conventions:
 *   - Top of chart (`offset: "0%"`) = highest value in visible range.
 *   - Bottom (`offset: "100%"`) = lowest value.
 *   - We sample N evenly along the chart-Y axis and compute color from
 *     the corresponding value.
 */
/** Opacity at the bottom of each curve's visible range (the "trough" or
    "quiet" end). The top of the range is always 1.0.
    
    Tuned empirically: 0.30 is the lowest we can go while still keeping
    the line clearly readable against the #1b141f background; below that
    the trough end starts disappearing into the bg. Linear interpolation
    looked too subtle (50%→100% on a thin line just reads as "the line
    is there, slightly dimmer"), so we use a quadratic curve via
    OPACITY_GAMMA: the TOP half of each curve stays near-opaque (peaks
    pop crisply), but the bottom 60% fades aggressively so it visibly
    recedes. */
const TROUGH_OPACITY = 0.30;
const OPACITY_GAMMA = 1.8;

export function rampGradientStops(
  lo: number,
  hi: number,
  threshold: number | null,
): GradientStop[] {
  if (hi - lo < 1e-6) {
    // No dynamic range -> no intensity signal -> use the upper opacity
    // bound so a perfectly-flat curve still reads cleanly.
    const c = rampForValue((lo + hi) / 2, threshold);
    return [
      { offset: "0%", color: c, opacity: 1 },
      { offset: "100%", color: c, opacity: 1 },
    ];
  }
  const N = 24;
  const stops: GradientStop[] = [];
  for (let i = 0; i <= N; i++) {
    const t = i / N;
    const offsetPct = t * 100;
    // SVG gradient: i=0 is the top (highest value in visible range), i=N
    // is the bottom (lowest). We map BOTH the color (via threshold-anchored
    // ramp) AND the opacity (via this-curve dynamic-range non-linear ramp).
    const value = hi - (hi - lo) * t;
    // Quadratic-ish fade: at t=0 (top) opacity=1, at t=1 (bottom)
    // opacity=TROUGH_OPACITY, with most of the fade happening in the
    // lower 60 % of the chart. A pure-linear ramp made the effect feel
    // invisible on curves whose data spends most time near one end.
    const fade = Math.pow(t, OPACITY_GAMMA);
    stops.push({
      offset: `${offsetPct.toFixed(1)}%`,
      color: rampColor(rampT(value, threshold)),
      opacity: 1.0 - (1.0 - TROUGH_OPACITY) * fade,
    });
  }
  return stops;
}

/** Back-compat alias. */
export const plasmaGradientStops = rampGradientStops;

// ─────────────────────────────────────────────────────────────────────
// Rule humanizer
// ─────────────────────────────────────────────────────────────────────

const ACTION_LABEL: Record<EffectiveRuleView["action"], string> = {
  log: "log only",
  throttle: "throttle",
  kill: "kill the offending process tree",
};

/**
 * Render a rule's gist as a single human sentence.
 *
 * Example:
 *   "GPU 0 Core temp ≥ 83°C for 20 of last 30s → kill the offending
 *    process tree"
 */
export function humanizeRule(r: EffectiveRuleView): string {
  const sig = signalDisplayName(r.signal);
  const thr = formatThresholdValue(r.signal, r.threshold);
  const sustain = Math.round(r.window_s * r.min_fraction_over);
  return `${sig} ≥ ${thr} for ${sustain}s of last ${r.window_s}s → ${ACTION_LABEL[r.action]}`;
}

/**
 * One-liner you can put under the rule title showing what it's CURRENTLY
 * seeing relative to its threshold.
 */
export function humanizeRuleStatus(r: EffectiveRuleView): string {
  if (r.verdict === "INSUFFICIENT") {
    return `not enough samples yet (need ${r.min_samples})`;
  }
  if (r.verdict === "TRIGGER") {
    return `triggering: ${(r.fraction_over * 100).toFixed(0)}% of window over threshold`;
  }
  if (r.fraction_over === 0) {
    return "fully below threshold";
  }
  return `${(r.fraction_over * 100).toFixed(0)}% of window over threshold (need ${(r.min_fraction_over * 100).toFixed(0)}%)`;
}

function formatThresholdValue(signal: string, threshold: number): string {
  // Infer unit from signal name suffix; the API doesn't carry it on rules.
  if (/_c$/.test(signal)) return `${threshold.toFixed(0)}°C`;
  if (/_percent$/.test(signal)) return `${threshold.toFixed(0)}%`;
  if (/_w$/.test(signal)) return `${threshold.toFixed(0)} W`;
  if (/_bytes$/.test(signal)) return formatBytes(threshold);
  return threshold.toString();
}

/**
 * Classify a threshold against tier bands. Mirrors the server's
 * `rule_profiles.classify` so the slider can show its tooltip without
 * waiting for the PATCH round-trip.
 *
 * - threshold ≤ aggressive_max → "aggressive" (kill earlier; protective)
 * - threshold ≥ relaxed_min    → "relaxed"    (more headroom; permissive)
 * - otherwise                  → "normal"
 */
export type ProfileTier = "aggressive" | "normal" | "relaxed";

export function classifyTier(
  threshold: number,
  bands: { aggressive_max: number; relaxed_min: number },
): ProfileTier {
  if (threshold <= bands.aggressive_max) return "aggressive";
  if (threshold >= bands.relaxed_min) return "relaxed";
  return "normal";
}

const TIER_COLOR: Record<ProfileTier, string> = {
  aggressive: "var(--color-accent)",
  normal: "var(--color-text-secondary)",
  relaxed: "var(--color-text-tertiary)",
};

export function tierColor(tier: ProfileTier): string {
  return TIER_COLOR[tier];
}

/**
 * One-line plain-English description of what a tier means. Used for the
 * slider tooltip and the profile-preset button hover hints.
 */
export function tierDescription(tier: ProfileTier): string {
  switch (tier) {
    case "aggressive":
      return "fires early; protective at the cost of false positives";
    case "normal":
      return "balanced default; matches PLANNING.md §3 conservative profile";
    case "relaxed":
      return "extra headroom; only fires on clear hardware distress";
  }
}

// ─────────────────────────────────────────────────────────────────────
// Rolling-average overlay (every time-series graph, user 2026-12-01)
// ─────────────────────────────────────────────────────────────────────

/** Target window of the rolling average (user 2026-12-01: 10 s, 30 s, then 1 min). */
export const ROLLING_WINDOW_S = 60;

export interface RollingPoint {
  ts: number;
  /** Time-weighted mean of the series over [ts - windowS/2, ts + windowS/2]
      (clipped to the data that exists). */
  value: number;
  /** The window actually used at this point (see rollingAverage). */
  windowS: number;
}

/**
 * CENTRED rolling average (~1 min), time-weighted (user 2026-12-01: centred,
 * not trailing, so the average lines up with the shape instead of lagging it
 * by half a window): at each sample t_i, the trapezoid integral of the
 * (linearly interpolated) series over [t_i - W_i/2, t_i + W_i/2], divided by
 * the time covered.
 *
 * COARSE DATA: W_i = max(baseS, 3 x the larger gap next to t_i). Where samples
 * are 1 s or 10 s apart that is the plain 1 min window; where the history API
 * has thinned old data to one per 60 s, the window widens to 3 sample gaps
 * (3 min) so it always spans samples on both sides instead of collapsing onto
 * the raw curve. Each point carries its own window.
 *
 * EDGES: the window is CLIPPED to the data that exists -- at the live right
 * edge it covers only the last W_i/2 (and at the left start only the first
 * W_i/2). Nothing is extrapolated; the edge points simply average less.
 * Non-finite samples are skipped. Timestamps must be
 * ascending (equal timestamps contribute nothing to the integral).
 */
export function rollingAverage(
  points: ReadonlyArray<readonly [number, number]>,
  baseS: number = ROLLING_WINDOW_S,
): RollingPoint[] {
  const pts = points.filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v));
  const n = pts.length;
  if (n === 0) return [];
  // cum[i] = integral from t_0 to t_i.
  const cum = new Float64Array(n);
  for (let i = 1; i < n; i++) {
    const dt = Math.max(0, pts[i][0] - pts[i - 1][0]);
    cum[i] = cum[i - 1] + ((pts[i][1] + pts[i - 1][1]) / 2) * dt;
  }
  // Integral from t_0 to an arbitrary time a (t_0 <= a <= t_last).
  const integralTo = (a: number): number => {
    let lo = 0;
    let hi = n - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (pts[mid][0] <= a) lo = mid;
      else hi = mid - 1;
    }
    const [t0, v0] = pts[lo];
    if (lo === n - 1 || a <= t0) return cum[lo];
    const [t1, v1] = pts[lo + 1];
    const va = t1 > t0 ? v0 + ((v1 - v0) * (a - t0)) / (t1 - t0) : v0;
    return cum[lo] + ((v0 + va) / 2) * (a - t0);
  };
  const out: RollingPoint[] = [];
  const tFirst = pts[0][0];
  const tLast = pts[n - 1][0];
  for (let i = 0; i < n; i++) {
    const [t, v] = pts[i];
    const gapBefore = i > 0 ? t - pts[i - 1][0] : 0;
    const gapAfter = i < n - 1 ? pts[i + 1][0] - t : 0;
    const w = Math.max(baseS, 3 * Math.max(gapBefore, gapAfter));
    const a = Math.max(tFirst, t - w / 2);
    const b = Math.min(tLast, t + w / 2);
    const span = b - a;
    out.push({ ts: t, value: span > 0 ? (integralTo(b) - integralTo(a)) / span : v, windowS: w });
  }
  return out;
}

/** "30 s avg", "1 min avg", "3 min avg" -- the tooltip label for a window. */
export function rollingLabel(windowS: number): string {
  if (windowS < 60) return `${Math.round(windowS)} s avg`;
  if (windowS < 5400) return `${Math.round(windowS / 60)} min avg`;
  return `${Math.round(windowS / 3600)} h avg`;
}

/** Rolling-average overlay styling shared by every chart: the series' own
    colour at 50 % opacity (user 2026-12-01, was 25 %), ~0.65x the series stroke width, with a soft glow (AVG_GLOW_STD). */
export const MEAN_LINE_OPACITY = 0.5;
export const MEAN_LINE_WIDTH_RATIO = 0.65;

/** The rolling average is the series' own colour nudged toward teal
    (user 2026-12-01): recognisably that series, but reads as "the average". */
export const AVG_TEAL = "#2dd4bf";
export const AVG_TEAL_MIX = 0.3;
/** Single-graph view: the RAW line is the faint teal one (user 2026-12-01:
    "REAL = teal"), blended far enough that it reads as teal, not dim green. */
export const DETAIL_RAW_TEAL_MIX = 0.75;
/** Single-graph view (user 2026-12-01): raw line opacity (50 % -> 20 % -> 15 %) and
    glow sizes in viewBox units (the chart is 1000 x 360). The average gets
    a tight + a wide blur halo; the raw line wide faint strokes (below). */
export const DETAIL_RAW_OPACITY = 0.15;
/** The raw line's haze: [stroke width (viewBox units), opacity relative to
    DETAIL_RAW_OPACITY, CSS blur px] of the wide strokes drawn under it (a
    CSS blur, not an SVG filter -- see SignalDetailScreen: the SVG blur on
    this line shimmered when the chart scrolled). */
export const DETAIL_RAW_HALOS: readonly (readonly [number, number, number])[] = [
  [6, 0.35, 3],
  [3, 0.6, 1.5],
];
export const DETAIL_AVG_GLOW_STD: readonly [number, number] = [2.5, 7];

/**
 * Blend `color` AVG_TEAL_MIX of the way toward AVG_TEAL. rgb()/rgba() and
 * #rrggbb / #rgb are blended exactly here (gradient stops are rgb() strings
 * from rampColor); anything else (a CSS var) becomes a CSS color-mix().
 */
export function tealShift(color: string, mix: number = AVG_TEAL_MIX): string {
  const teal = [0x2d, 0xd4, 0xbf];
  let rgb: number[] | null = null;
  const m = /^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/i.exec(color.trim());
  if (m) rgb = [Number(m[1]), Number(m[2]), Number(m[3])];
  const h = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color.trim());
  if (h) {
    const x = h[1].length === 3 ? h[1].split("").map((c) => c + c).join("") : h[1];
    rgb = [0, 2, 4].map((i) => parseInt(x.slice(i, i + 2), 16));
  }
  if (rgb == null) {
    return `color-mix(in srgb, ${color} ${Math.round((1 - mix) * 100)}%, ${AVG_TEAL})`;
  }
  const out = rgb.map((c, i) => Math.round(c + (teal[i] - c) * mix));
  return `rgb(${out[0]}, ${out[1]}, ${out[2]})`;
}

/** Glow on the rolling-average line: a small Gaussian halo of the line's own
    (teal-tinted) colour merged under it -- the same recipe as the data line's
    phosphor bloom, applied to that one line only. In viewBox units. */
export const AVG_GLOW_STD = 1.4;

// ─────────────────────────────────────────────────────────────────────
// Scrolling-chart stability (single-graph "shimmer", user 2026-12-01)
// ─────────────────────────────────────────────────────────────────────

/**
 * The visible time window of a scrolling chart, snapped so that it only
 * ever advances by WHOLE device pixels.
 *
 * Measured cause of the shimmer: the 1 h chart maps 3600 s onto ~900 px, so
 * each 1 Hz sample slid every point 0.25 px left; the anti-aliased lines
 * and their Gaussian glows were resampled at a new sub-pixel phase every
 * tick and ~12 % of the chart's pixels changed per frame although nothing
 * but the right edge was new. Here the right edge is rounded UP to a
 * multiple of q = rangeS / plotDevicePx seconds (one device pixel of time):
 * between crossings the window does not move at all, and at a crossing it
 * moves by exactly one pixel, so every existing point lands on the same
 * sub-pixel phase as before and rasterises identically.
 */
export function pixelSnappedWindow(
  tsHi: number,
  rangeS: number,
  plotDevicePx: number,
): { lo: number; hi: number; secPerPx: number } {
  const px = plotDevicePx > 0 ? plotDevicePx : 1;
  const q = rangeS / px;
  const hi = Math.ceil(tsHi / q - 1e-9) * q;
  return { lo: hi - rangeS, hi, secPerPx: q };
}

/**
 * Round a value range outward to "nice" steps (1 / 2 / 2.5 / 5 x 10^k, about
 * `divisions` of them), so a min or max that wiggles by a fraction does not
 * rescale -- and re-raster -- the whole chart every tick.
 */
export function niceBounds(lo: number, hi: number, divisions = 4): { lo: number; hi: number } {
  const span = hi - lo;
  if (!(span > 0) || !Number.isFinite(span)) return { lo, hi };
  const raw = span / divisions;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag;
  return { lo: Math.floor(lo / step) * step, hi: Math.ceil(hi / step) * step };
}
