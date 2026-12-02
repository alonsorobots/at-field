import { describe, expect, it } from "vitest";
import { timeWeightedMean } from "../src/lib/format";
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

describe("mean line value", () => {
  it("is time-weighted, not per-sample", () => {
    // 10 dense samples at 100 over 9 s, then one long 91 s stretch at 0.
    const pts: [number, number][] = [];
    for (let i = 0; i < 10; i++) pts.push([i, 100]);
    pts.push([10, 0], [100, 0]);
    const m = timeWeightedMean(pts)!;
    expect(m).toBeCloseTo((9 * 100 + 0.5 * 100 * 1) / 100, 6); // 9.5
    // the plain mean would be ~83 -- the dense burst would dominate
  });
  it("handles degenerate series", () => {
    expect(timeWeightedMean([])).toBeNull();
    expect(timeWeightedMean([[5, 7]])).toBe(7);
    expect(timeWeightedMean([[5, 2], [5, 4]])).toBe(3);
    expect(timeWeightedMean([[0, 1], [1, NaN], [2, 1]])).toBe(1);
  });
});
