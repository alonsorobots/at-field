import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SignalsScreen from "../src/screens/SignalsScreen";
import StatusHeader from "../src/components/StatusHeader";
import type { HealthSnapshot } from "../src/lib/api";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement | null = null;
let root: Root | null = null;
function render(node: React.ReactNode): HTMLDivElement {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  act(() => root!.render(node));
  return host;
}
const settle = () => act(() => new Promise((r) => setTimeout(r, 0)));

// What /signals returns: one signal, plus `hours` only if this service echoes it.
let echoHours = true;
const requested: string[] = [];
beforeEach(() => {
  window.localStorage.clear();
  requested.length = 0;
  echoHours = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    requested.push(url);
    const hours = new URL(url).searchParams.get("hours");
    const now = 1_797_570_000;
    const body = {
      latest: { "system.ram_used_percent": { value: 20, ts: now, source: "t", unit: "percent" } },
      history: { "system.ram_used_percent": [[now - 1, 19], [now, 20]] },
      ...(echoHours && hours != null ? { hours: Number(hours) } : {}),
    };
    return { ok: true, json: async () => body } as Response;
  }));
});
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  host = null;
  vi.unstubAllGlobals();
});

function rangeButton(el: HTMLElement, label: string): HTMLButtonElement {
  const strip = el.querySelector('[aria-label="Time range"]')!;
  return [...strip.querySelectorAll("button")].find((b) => b.textContent === label)!;
}

describe("Signals grid time range (user 2026-12-17)", () => {
  it("1h / 6h / 24h picker drives the window the grid asks for", async () => {
    const el = render(<SignalsScreen rules={null} />);
    await settle();
    expect(requested.at(-1)).toContain("hours=1");
    act(() => rangeButton(el, "24h").click());
    await settle();
    expect(requested.at(-1)).toContain("hours=24");
    expect(rangeButton(el, "24h").getAttribute("aria-selected")).toBe("true");
    expect(window.localStorage.getItem("atfield.signals_range")).toBe("24h");
    expect(el.textContent).not.toContain("service too old");
  });

  it("an older service that ignores ?hours= is called out, not drawn as 24 h", async () => {
    echoHours = false;
    const el = render(<SignalsScreen rules={null} />);
    await settle();
    expect(el.textContent).not.toContain("service too old"); // 1 h is all it ever sent
    act(() => rangeButton(el, "24h").click());
    await settle();
    expect(el.textContent).toContain("service too old for 24h, showing 1h");
  });
});

describe("header (user 2026-12-17: no version / ticks / heartbeat)", () => {
  const health = (mode: "armed" | "observe-only") =>
    ({ version: "9.9.9", mode, paused: false, tick_count: 618307, heartbeat_age_s: 0.5 }) as unknown as HealthSnapshot;

  it("armed: just the name and status", () => {
    const el = render(<StatusHeader status="healthy" health={health("armed")} onRefresh={() => {}} />);
    expect(el.textContent).not.toMatch(/9\.9\.9|618307|ticks|ago|armed/);
  });

  it("observe-only is still shown: nothing gets killed in that mode", () => {
    const el = render(<StatusHeader status="healthy" health={health("observe-only")} onRefresh={() => {}} />);
    expect(el.textContent).toContain("OBSERVE-ONLY");
  });
});
