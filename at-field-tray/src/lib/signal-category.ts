/*
 * Active Signals-tab category filter, persisted to localStorage.
 *
 * The Signals screen has an "All / Temp / GPU / CPU / Memory" tab bar above
 * the existing reorder/hide UI. The selection survives reloads via the
 * `atfield.signal_category` key. Unknown / malformed values fall back
 * to "all" -- never throws.
 *
 * "All" stays the default because anyone who hasn't explicitly narrowed
 * their view expects to see everything (it's the conservative choice
 * for a watchdog dashboard).
 */

import { persistSet } from "./persist";

import type { SignalCategory } from "./format";

/** "All" is the union of every other tab; we model it as its own value
    rather than `undefined` so the filter logic and tab UI can treat it
    uniformly. */
/** The tab strip also offers "temp", a cross-cutting view that is not a
    `SignalCategory` (see `isTemperatureSignal`) -- hence the union rather
    than reusing SignalCategory alone. */
export type ActiveCategory = "all" | "temp" | SignalCategory;

const KEY = "atfield.signal_category";
const VALID: readonly ActiveCategory[] = ["all", "temp", "gpu", "cpu", "memory", "other"];

export function loadActiveCategory(): ActiveCategory {
  if (typeof window === "undefined") return "all";
  try {
    const raw = window.localStorage.getItem(KEY);
    if (raw && (VALID as readonly string[]).includes(raw)) {
      return raw as ActiveCategory;
    }
  } catch {
    // Quota / privacy mode -- fall through to default.
  }
  return "all";
}

export function saveActiveCategory(c: ActiveCategory): void {
  if (typeof window === "undefined") return;
  try {
    persistSet(KEY, c);
  } catch {
    // Best-effort: storage failures shouldn't break the UI.
  }
}

/**
 * The category tabs, in the same most-looked-at order as the tiles
 * (compareSignalPriority): each tab sits where its best-ranked signal does.
 *   Temp    CPU temperature (rank 0) -- and every other temperature
 *   CPU     CPU temperature (rank 0), CPU load, CPU power
 *   GPU     GPU utilization (rank 1), GPU temps, VRAM, power
 *   Memory  RAM / committed memory (rank 4)
 *   Other   the rest (only shown when something is in it)
 * Temp precedes CPU on the tie: "is anything cooking?" is the question the
 * dashboard gets asked first, and it spans devices. Inside every tab the
 * tiles keep the grid's order, so the priority order holds there too.
 * test/signal-order.test.ts pins this against the rank function.
 */
export const CATEGORY_TABS: readonly { id: ActiveCategory; label: string }[] = [
  { id: "all", label: "All" },
  { id: "temp", label: "Temp" },
  { id: "cpu", label: "CPU" },
  { id: "gpu", label: "GPU" },
  { id: "memory", label: "Memory" },
  { id: "other", label: "Other" },
];
