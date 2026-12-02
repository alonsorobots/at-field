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
 *   2. Saved by a tray older than 0.4.10 (no `atfield.signal_order_v`
 *      marker)                       -> dropped; the NEW default applies.
 *      Why not keep it as a customisation: those trays never SHOWED a saved
 *      order. The grid started from an empty list on every mount and the
 *      first poll re-sorted everything by the default, so a drag lasted only
 *      until the screen was next opened. What the user has actually been
 *      looking at is the default; reviving a months-old drag (Chronos had
 *      one, with CPU temp pushed below VRAM) would show them an order they
 *      have not seen and that contradicts what they just asked for.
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
/** Written with every save from 0.4.10 on: marks a list the user has
    actually seen applied (rule 3). */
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
 * Pure core of the rule above: the display order for `live` signals given a
 * saved list (possibly empty) and the default comparator.
 */
export function orderSignals(
  live: readonly string[],
  saved: readonly string[],
  defaultOrder: (a: string, b: string) => number,
): string[] {
  const liveSet = new Set(live);
  if (saved.length === 0) return [...new Set(live)].sort(defaultOrder);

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
 * preference (read from storage). A pre-0.4.10 list (rule 2) is deleted from
 * storage here, so the migration happens once.
 */
export function resolveOrder(liveSignals: string[], defaultOrder: (a: string, b: string) => number): string[] {
  const saved = loadSignalOrder();
  if (saved.length > 0 && !savedUnderNewDefault()) {
    clearSignalOrder();
    return orderSignals(liveSignals, [], defaultOrder);
  }
  return orderSignals(liveSignals, saved, defaultOrder);
}
