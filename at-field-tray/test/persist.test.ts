import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { hydratePrefs, persistRemove, persistSet } from "../src/lib/persist";
import { getTheme, setTheme } from "../src/lib/theme";

// A fake of the Rust side (src-tauri/src/prefs_store.rs): a JSON file that
// survives "restarts", unlike WebView2's localStorage on Demeter.
let disk: Record<string, string> | null;
const calls: string[] = [];
function installBridge() {
  (window as unknown as { __TAURI__: unknown }).__TAURI__ = {
    core: {
      invoke: async (cmd: string, args?: { key: string; value: string | null }) => {
        calls.push(cmd);
        if (cmd === "prefs_load") return { exists: disk != null, values: { ...(disk ?? {}) } };
        if (cmd === "prefs_set") {
          disk = disk ?? {};
          if (args!.value == null) delete disk[args!.key];
          else disk[args!.key] = args!.value;
          return null;
        }
        throw new Error(cmd);
      },
    },
  };
}
const flush = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
  window.localStorage.clear();
  disk = null;
  calls.length = 0;
  installBridge();
});
afterEach(() => {
  delete (window as unknown as { __TAURI__?: unknown }).__TAURI__;
});

describe("theme survives a restart whose localStorage lost the write (Demeter 2026-12-01)", () => {
  it("picked theme is restored from disk after the WebView drops it", async () => {
    setTheme("eva-01");
    await flush();
    expect(disk).toEqual({ "atfield.theme": "eva-01" });
    // Restart: LevelDB recovery dropped every write after the torn record.
    window.localStorage.clear();
    window.localStorage.setItem("atfield.theme", "tokyo-3");
    expect(getTheme()).toBe("tokyo-3"); // what the user saw before the fix
    expect(await hydratePrefs()).toBe("disk");
    expect(getTheme()).toBe("eva-01");
  });

  it("first start with the store seeds the disk from localStorage (no settings lost)", async () => {
    window.localStorage.setItem("atfield.theme", "eva-02");
    window.localStorage.setItem("atfield.hidden_signals", "[\"x\"]");
    window.localStorage.setItem("other.app", "nope");
    expect(await hydratePrefs()).toBe("seeded");
    await flush();
    expect(disk).toEqual({ "atfield.theme": "eva-02", "atfield.hidden_signals": "[\"x\"]" });
  });

  it("a removal is durable too (Reset order stays reset)", async () => {
    persistSet("atfield.signal_order", "[\"a\"]");
    persistRemove("atfield.signal_order");
    await flush();
    window.localStorage.setItem("atfield.signal_order", "[\"a\"]"); // resurrected by the broken log
    await hydratePrefs();
    expect(window.localStorage.getItem("atfield.signal_order")).toBeNull();
  });

  it("nobody has picked a theme: EVA-01 (user 2026-12-17)", () => {
    expect(getTheme()).toBe("eva-01");
    window.localStorage.setItem("atfield.theme", "tokyo-3");
    expect(getTheme()).toBe("tokyo-3"); // an explicit pick still wins
  });

  it("without Tauri it is plain localStorage and never throws", async () => {
    delete (window as unknown as { __TAURI__?: unknown }).__TAURI__;
    setTheme("eva-03");
    expect(getTheme()).toBe("eva-03");
    expect(await hydratePrefs()).toBe("none");
  });

  it("a bridge that never answers cannot block the first render", async () => {
    (window as unknown as { __TAURI__: unknown }).__TAURI__ = {
      core: { invoke: () => new Promise(() => undefined) },
    };
    expect(await hydratePrefs(50)).toBe("none");
  });
});
