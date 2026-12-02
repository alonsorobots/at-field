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
    expect(t.startsWith("[MEM] Memory warning: pid 4242 over the per-process memory line")).toBe(true);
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

describe("rolling average overlay (~1 min CENTRED, time-weighted)", () => {
  const at = (r: ReturnType<typeof rollingAverage>, t: number) => r.find((p) => p.ts === t)!;
  // 1 Hz step: 0 for t=0..100, 100 from t=101 on, to t=200.
  const step: [number, number][] = [];
  for (let t = 0; t <= 200; t++) step.push([t, t <= 100 ? 0 : 100]);

  it("a step's average crosses the halfway mark AT the step (no half-window lag)", () => {
    const r = rollingAverage(step);
    expect(r).toHaveLength(step.length);
    expect(at(r, 150).windowS).toBe(60);
    expect(rollingLabel(60)).toBe("1 min avg");
    // t=100, window [70,130]: 30 s at 0, ramp 0->100 over [100,101] (50), 29 s at 100 -> 2950 / 60
    expect(at(r, 100).value).toBeCloseTo(2950 / 60, 9);
    // t=101, window [71,131]: ramp (50) + 30 s at 100 -> 3050 / 60
    expect(at(r, 101).value).toBeCloseTo(3050 / 60, 9);
    expect(at(r, 100).value).toBeLessThan(50);
    expect(at(r, 101).value).toBeGreaterThan(50);
    // symmetric about the step; already moving 29 s BEFORE it (a trailing average would still read 0)
    expect(at(r, 100).value + at(r, 101).value).toBeCloseTo(100, 9);
    expect(at(r, 70).value).toBe(0); // window [40,100]
    expect(at(r, 71).value).toBeCloseTo(50 / 60, 9); // window [41,101] just reaches the ramp
    expect(at(r, 130).value).toBeCloseTo(5950 / 60, 9); // [100,160]: ramp 50 + 59 s at 100
    expect(at(r, 131).value).toBe(100);
  });

  it("a spike's average peaks ON the spike and is symmetric about it", () => {
    const spike: [number, number][] = [];
    for (let t = 0; t <= 200; t++) spike.push([t, t === 100 ? 60 : 0]);
    const r = rollingAverage(spike);
    // A 60 s box over a 2 s spike is a plateau: every window that contains
    // the whole spike [99,101] reads 60/60. Its CENTRE must be the spike.
    const max = Math.max(...r.map((p) => p.value));
    expect(max).toBeCloseTo(1, 9);
    const top = r.filter((p) => p.value > max - 1e-9).map((p) => p.ts);
    expect((top[0] + top[top.length - 1]) / 2).toBe(100); // a trailing average centres at ~130
    expect(top[0]).toBe(71);
    expect(top[top.length - 1]).toBe(129);
    for (let d = 1; d < 40; d++) expect(at(r, 100 - d).value).toBeCloseTo(at(r, 100 + d).value, 9);
  });

  it("edges: the window is clipped to the data that exists, never extrapolated", () => {
    const r = rollingAverage(step);
    // live right edge t=200: window [170,200] only
    expect(at(r, 200).value).toBe(100);
    // left start t=0: window [0,30] only
    expect(at(r, 0).value).toBe(0);
    // a ramp's right edge: average of what exists (no forward projection)
    const ramp: [number, number][] = [];
    for (let t = 0; t <= 100; t++) ramp.push([t, t]);
    const rr = rollingAverage(ramp);
    expect(at(rr, 100).value).toBeCloseTo(85, 9); // mean of t over [70,100]
    expect(at(rr, 50).value).toBeCloseTo(50, 9); // interior: centred = the value itself
    expect(at(rr, 0).value).toBeCloseTo(15, 9); // mean over [0,30]
  });

  it("start of a short series averages over what exists", () => {
    const r = rollingAverage([[0, 2], [1, 4]]);
    expect(r[0].value).toBe(3);
    expect(r[1].value).toBe(3);
  });

  it("coarse (minute) data widens the window to 3 gaps, still centred", () => {
    const sparse: [number, number][] = [[0, 0], [60, 0], [120, 0], [180, 60], [240, 60], [300, 60], [360, 60]];
    const r = rollingAverage(sparse);
    expect(r[3].windowS).toBe(180);
    expect(rollingLabel(180)).toBe("3 min avg");
    // t=180, window [90,270]: 30 s at 0, ramp 0->60 over [120,180] (1800), 90 s at 60 (5400) -> 7200 / 180
    expect(r[3].value).toBeCloseTo(40, 9);
    // a plain 60 s window would have spanned [150,210] = 1/4 ramp ... -> not 40
    expect(rollingAverage(sparse, 60).length).toBe(7);
  });

  it("mixed resolution: each point's window comes from its own neighbourhood", () => {
    const mixed: [number, number][] = [[0, 1], [60, 1], [120, 1], [130, 1], [131, 1]];
    const r = rollingAverage(mixed);
    expect(r.map((p) => p.windowS)).toEqual([180, 180, 180, 60, 60]);
    expect(r.every((p) => p.value === 1)).toBe(true);
  });

  it("degenerate input", () => {
    expect(rollingAverage([])).toEqual([]);
    expect(rollingAverage([[5, 7]])[0].value).toBe(7);
    expect(rollingAverage([[0, 1], [1, NaN], [2, 1]]).map((p) => p.value)).toEqual([1, 1]);
  });
});
