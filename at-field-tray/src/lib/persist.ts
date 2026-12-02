/*
 * Durable preferences: localStorage as a fast synchronous cache, backed by a
 * JSON file the tray's Rust side owns (prefs.json in the app's local data
 * dir, written atomically: temp file + rename).
 *
 * WHY (2026-12-01, "EVA-01 won't save" on Demeter). WebView2 keeps
 * localStorage in a LevelDB write-ahead log that Chromium reopens and APPENDS
 * to ("Reusing old log"). Once that log holds a torn record -- an unclean
 * tray exit, a hard reset -- every startup logs
 *   "000003.log: dropping N bytes; Corruption: checksum mismatch"
 * and discards EVERYTHING after the bad record, including every write made
 * since. The theme picker wrote 'eva-01' six times and each one was thrown
 * away at the next start. Chronos's tray log had the same corruption; only
 * the theme made it visible. Nothing in the page can see or repair this, so
 * the page no longer trusts localStorage to survive a restart.
 *
 * Rules:
 *   - Every preference write goes through persistSet / persistRemove: it
 *     updates localStorage (synchronous readers keep working) and mirrors
 *     the change to disk.
 *   - At startup, hydratePrefs() makes the `atfield.*` keys of localStorage
 *     equal the disk copy (disk wins; keys missing on disk are removed, so a
 *     "Reset order" that the broken log forgot stays reset).
 *   - First start with this code (no prefs.json yet): the disk copy is
 *     SEEDED from whatever localStorage still holds, so nobody loses
 *     settings in the upgrade.
 *   - Outside Tauri (plain `npm run dev` in a browser) there is no disk:
 *     everything degrades to localStorage only.
 */

import { getTauri } from "./tauri";

export const PREF_PREFIX = "atfield.";

interface DiskPrefs {
  /** False when prefs.json does not exist yet (first start of this code). */
  exists: boolean;
  values: Record<string, string>;
}

function ls(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

function mirror(key: string, value: string | null): void {
  const t = getTauri();
  if (t == null) return;
  // Fire-and-forget: a failed disk write must never break the UI. The
  // localStorage copy still serves this session.
  t.invoke("prefs_set", { key, value }).catch(() => undefined);
}

export function persistSet(key: string, value: string): void {
  try {
    ls()?.setItem(key, value);
  } catch {
    // Quota / privacy mode -- the disk mirror below still records it.
  }
  mirror(key, value);
}

export function persistRemove(key: string): void {
  try {
    ls()?.removeItem(key);
  } catch {
    // Best-effort.
  }
  mirror(key, null);
}

function prefKeysInLocalStorage(store: Storage): string[] {
  const keys: string[] = [];
  for (let i = 0; i < store.length; i++) {
    const k = store.key(i);
    if (k != null && k.startsWith(PREF_PREFIX)) keys.push(k);
  }
  return keys;
}

/**
 * Reconcile localStorage with the on-disk prefs. Call once, BEFORE the first
 * render (main.tsx). Never rejects; gives up after `timeoutMs` so a wedged
 * bridge can't keep the dashboard from drawing.
 */
export async function hydratePrefs(timeoutMs = 2000): Promise<"disk" | "seeded" | "none"> {
  const t = getTauri();
  const store = ls();
  if (t == null || store == null) return "none";
  let disk: DiskPrefs;
  try {
    disk = await Promise.race([
      t.invoke<DiskPrefs>("prefs_load"),
      new Promise<never>((_, rej) => setTimeout(() => rej(new Error("prefs_load timeout")), timeoutMs)),
    ]);
  } catch {
    return "none";
  }
  if (!disk || typeof disk !== "object" || typeof disk.values !== "object" || disk.values == null) {
    return "none";
  }

  if (!disk.exists) {
    // Seed the disk from what localStorage still holds.
    for (const k of prefKeysInLocalStorage(store)) {
      const v = store.getItem(k);
      if (v != null) mirror(k, v);
    }
    return "seeded";
  }

  for (const k of prefKeysInLocalStorage(store)) {
    if (!(k in disk.values)) {
      try {
        store.removeItem(k);
      } catch {
        // ignore
      }
    }
  }
  for (const [k, v] of Object.entries(disk.values)) {
    if (!k.startsWith(PREF_PREFIX) || typeof v !== "string") continue;
    try {
      if (store.getItem(k) !== v) store.setItem(k, v);
    } catch {
      // ignore
    }
  }
  return "disk";
}
