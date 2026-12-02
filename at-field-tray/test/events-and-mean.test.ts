import { describe, expect, it } from "vitest";
import { rollingAverage, rollingLabel } from "../src/lib/format";
import { eventClipboardText, memoryOffender } from "../src/screens/EventsScreen";

const warn = {
  type: "kill_report",
  ts: 1796185000,
  rule: "process-rss-cap",
  signal: "process.rss_bytes",
  offender_pid: 4242,
  kill_root: null,
  killed: [],
  skipped_reason: 'warn only (kill.max_process_rss_action = "warn")',
};

describe("right-click copy", () => {
  it("carries the summary AND the full raw event, for any kind", () => {
    const t = eventClipboardText(warn);
    expect(t.startsWith("[KILL?] Kill skipped\nwarn only")).toBe(true);
    expect(t).toContain('"offender_pid": 4242');
    const odd = eventClipboardText({ type: "something_new", ts: 1, foo: "bar" });
    expect(odd).toContain('"foo": "bar"');
  });
});

describe("memory warning -> process memory graph", () => {
  it("a memory rule's report with a pid opens the graph", () => {
    expect(memoryOffender(warn)).toEqual({ pid: 4242, name: null });
    expect(memoryOffender({ ...warn, signal: "system.ram_used_percent", kill_root: { pid: 4242, name: "python.exe" } }))
      .toEqual({ pid: 4242, name: "python.exe" });
  });
  it("heat kills, VRAM and pid-less reports do not", () => {
    expect(memoryOffender({ ...warn, signal: "gpu.0.core_temp_c" })).toBeNull();
    expect(memoryOffender({ ...warn, signal: "gpu.0.vram_used_percent" })).toBeNull();
    expect(memoryOffender({ ...warn, offender_pid: null })).toBeNull();
    expect(memoryOffender({ ...warn, type: "action" })).toBeNull();
  });
});

describe("rolling average overlay (~1 min trailing, time-weighted)", () => {
  // 1 Hz step: 0 for t=0..20, 100 from t=21 on.
  const step: [number, number][] = [];
  for (let t = 0; t <= 150; t++) step.push([t, t <= 20 ? 0 : 100]);
  const at = (r: ReturnType<typeof rollingAverage>, t: number) => r.find((p) => p.ts === t)!;

  it("default window is 1 min (user 2026-12-01)", () => {
    const r = rollingAverage(step);
    expect(r).toHaveLength(step.length);
    expect(at(r, 100).windowS).toBe(60);
    expect(rollingLabel(60)).toBe("1 min avg");
    expect(rollingLabel(30)).toBe("30 s avg");
    // window [40,100]: all 100
    expect(at(r, 100).value).toBe(100);
    // window [20,80]: ramp 0->100 over [20,21] (50) + 59 s at 100 (5900) = 5950 / 60
    expect(at(r, 80).value).toBeCloseTo(5950 / 60, 9);
    // window [-39,21] clipped to [0,21]: only the ramp's 50 over 21 s
    expect(at(r, 21).value).toBeCloseTo(50 / 21, 9);
  });

  it("known answer on a step (10 s window)", () => {
    const r = rollingAverage(step, 10);
    expect(at(r, 20).value).toBe(0); // window [10,20] all zero
    // window [11,21]: zero until 20, then a 0->100 ramp over [20,21] = 50 / 10 s
    expect(at(r, 21).value).toBeCloseTo(5, 9);
    expect(at(r, 35).value).toBe(100);
    // window [20,30]: ramp (50) + 9 s at 100 (900) = 950 / 10
    expect(at(r, 30).value).toBeCloseTo(95, 9);
    // monotone rise in between, i.e. it FOLLOWS the curve with a lag
    for (let t = 21; t < 31; t++) expect(at(r, t + 1).value).toBeGreaterThan(at(r, t).value);
  });

  it("start of series averages over what exists", () => {
    const r = rollingAverage([[0, 2], [1, 4]]);
    expect(r[0].value).toBe(2);
    expect(r[1].value).toBe(3);
  });

  it("sparse data widens the window to 3 sample gaps (always >= 2 samples)", () => {
    // minute-resolution history (the 6-24 h tier): 0 then a step to 60
    const sparse: [number, number][] = [[0, 0], [60, 0], [120, 0], [180, 60], [240, 60], [300, 60]];
    const r = rollingAverage(sparse);
    expect(r[5].windowS).toBe(180);
    expect(rollingLabel(180)).toBe("3 min avg");
    // window [120,300]: ramp 0->60 over [120,180] = 1800, then 120 s at 60 = 7200 -> 9000/180
    expect(r[5].value).toBeCloseTo(50, 9);
    // a plain 10 s window would have read 60 (the raw curve) -- not an average at all
    expect(r[5].value).not.toBeCloseTo(60, 3);
  });

  it("mixed resolution: 1 Hz and 10 s data keep the 1 min window, minute data widens to 3 min", () => {
    const mixed: [number, number][] = [[0, 1], [60, 1], [120, 1], [130, 1], [131, 1]];
    const r = rollingAverage(mixed);
    expect(r.map((p) => p.windowS)).toEqual([60, 180, 180, 60, 60]);
    expect(r.every((p) => p.value === 1)).toBe(true);
  });

  it("degenerate input", () => {
    expect(rollingAverage([])).toEqual([]);
    expect(rollingAverage([[5, 7]])[0].value).toBe(7);
    expect(rollingAverage([[0, 1], [1, NaN], [2, 1]]).map((p) => p.value)).toEqual([1, 1]);
  });
});
