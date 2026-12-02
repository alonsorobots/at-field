/*
 * Signal-tile ordering, persisted (localStorage + disk mirror, see persist.ts).
 *
 * The user can drag-reorder the signals grid; the order is saved under
 * `atfield.signal_order` as a JSON string array, e.g.
 *   ["system.cpu_package_temp_c", "gpu.0.util_percent", ...]
 * Anything not JSON-decodable is treated as "no saved order". We never throw
 * on bad stored data.
 *
 * THE RULE FOR A SAVED ORDER vs A NEW DEFAULT (2026-12-01, when the default
 * changed to "CPU temp, GPU utilization first" -- see compareSignalPriority):
 *
 *   1. Nothing saved                  -> the default order.
 *   2. Saved, but it is exactly what the PREVIOUS default would have produced
 *      for those signals (the user never really customised it; e.g. dragged
 *      a tile away and back) -> it is dropped and the NEW default applies.
 *      `legacyCompareSignalPriority` below is a frozen copy of the old
 *      default, kept only for this test.
 *   3. Saved and customised           -> the user's order wins, as saved.
 *      A signal the saved list does not mention (a new sensor, a second
 *      card) is slotted in by the NEW default priority: placed just before
 *      the first saved signal that the default ranks after it. It is not
 *      dumped at the bottom.
 *
 * "Reset order" clears the saved list, i.e. back to case 1.
 */

import { persistRemove, persistSet } from "./persist";

const KEY = "atfield.signal_order";
/** Written with every save from this code on: a list saved by a user who
    has already seen the new default is never mistaken for the old default
    (rule 2), even if they deliberately drag it back into that order. */
const KEY_VERSION = "atfield.signal_order_v";
const ORDER_VERSION = "2";

function savedUnderNewDefault(): boolean {
  try {
    return window.localStorage.getItem(KEY_VERSION) === ORDER_VERSION;
  } catch {
    return false;
  }
}

export function loadSignalOrder(): string[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((s): s is string => typeof s === "string");
  } catch {
    return [];
  }
}

export function saveSignalOrder(order: string[]): void {
  if (typeof window === "undefined") return;
  persistSet(KEY, JSON.stringify(order));
  persistSet(KEY_VERSION, ORDER_VERSION);
}

/** Forget any saved drag order so the grid falls back to the default
    priority ranking. Used by the "Reset order" action. */
export function clearSignalOrder(): void {
  if (typeof window === "undefined") return;
  persistRemove(KEY);
  persistRemove(KEY_VERSION);
}

/**
 * The default order used before 2026-12-01 (severity-first: VRAM junction,
 * GPU core, CPU package, ...). FROZEN: it exists only so rule 2 above can
 * recognise a saved list that is merely the old default. Do not "update" it.
 */
function legacyRank(s: string): number {
  if (s.includes("mem_junction_temp_c")) return 0;
  if (s.includes("core_temp_c")) return 1;
  if (s.includes("cpu") && s.includes("package_temp_c")) return 2;
  if (s.includes("temp_c")) return 3;
  if (s.includes("vram_used")) return 4;
  if (s.includes("ram_used")) return 5;
  if (s.includes("commit")) return 6;
  if (s === "system.cpu_used_percent") return 6.5;
  if (s.includes("power_w")) return 7;
  if (s.includes("util_percent")) return 8;
  if (s.endsWith(".processes") || s === "gpu.processes") return 9;
  if (s.includes("swap_used")) return 10;
  if (s.endsWith("_volts")) return 11;
  return 9.5;
}
export function legacyCompareSignalPriority(a: string, b: string): number {
  return legacyRank(a) - legacyRank(b) || a.localeCompare(b);
}

/** True when `saved` is in exactly the order the old default sorts it. */
export function isLegacyDefaultOrder(saved: readonly string[]): boolean {
  for (let i = 1; i < saved.length; i++) {
    if (legacyCompareSignalPriority(saved[i - 1], saved[i]) > 0) return false;
  }
  return true;
}

/**
 * Pure core of the rule above: the display order for `live` signals given a
 * saved list (possibly empty) and the default comparator.
 */
export function orderSignals(
  live: readonly string[],
  saved: readonly string[],
  defaultOrder: (a: string, b: string) => number,
  savedUnderNew = false,
): string[] {
  const liveSet = new Set(live);
  const custom = saved.length > 0 && (savedUnderNew || !isLegacyDefaultOrder(saved));
  if (!custom) return [...new Set(live)].sort(defaultOrder);

  const out: string[] = [];
  const seen = new Set<string>();
  for (const s of saved) {
    if (liveSet.has(s) && !seen.has(s)) {
      out.push(s);
      seen.add(s);
    }
  }
  const newcomers = live.filter((s) => !seen.has(s)).sort(defaultOrder);
  for (const n of newcomers) {
    if (seen.has(n)) continue;
    seen.add(n);
    const at = out.findIndex((s) => defaultOrder(n, s) < 0);
    if (at < 0) out.push(n);
    else out.splice(at, 0, n);
  }
  return out;
}

/**
 * Resolve the display order for the live signals against the saved
 * preference (read from storage). A saved list that rule 2 identifies as the
 * old default is deleted from storage here, so the migration happens once.
 */
export function resolveOrder(liveSignals: string[], defaultOrder: (a: string, b: string) => number): string[] {
  const saved = loadSignalOrder();
  const underNew = savedUnderNewDefault();
  if (saved.length > 0 && !underNew && isLegacyDefaultOrder(saved)) {
    clearSignalOrder();
    return orderSignals(liveSignals, [], defaultOrder);
  }
  return orderSignals(liveSignals, saved, defaultOrder, underNew);
}
