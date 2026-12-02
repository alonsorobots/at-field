import { describe, expect, it } from "vitest";
import { niceBounds, pixelSnappedWindow } from "../src/lib/format";

describe("single-graph scroll moves by whole device pixels (the shimmer fix)", () => {
  const RANGE = 3600;
  const PX = 913.4; // ~ the 1 h plot width measured in the tray at DPR 1

  it("each new 1 Hz sample moves the window by 0 or a whole number of pixels, never a fraction", () => {
    const x = (ts: number, lo: number) => ((ts - lo) / RANGE) * PX; // a fixed sample's pixel position
    let prev = pixelSnappedWindow(1_796_000_000, RANGE, PX);
    let moves = 0;
    for (let t = 1_796_000_001; t < 1_796_000_120; t++) {
      const w = pixelSnappedWindow(t, RANGE, PX);
      const shift = x(1_795_999_000, prev.lo) - x(1_795_999_000, w.lo);
      expect(Math.abs(shift - Math.round(shift))).toBeLessThan(1e-6);
      expect(t).toBeLessThanOrEqual(w.hi); // the newest sample is always inside
      if (Math.round(shift) !== 0) moves++;
      prev = w;
    }
    // 120 s at ~0.25 px/s -> ~30 one-pixel moves, the other ticks don't move at all
    expect(moves).toBeGreaterThan(25);
    expect(moves).toBeLessThan(35);
  });

  it("the unsnapped mapping would slide by a fraction every tick (the measured bug)", () => {
    const shift = (1 / RANGE) * PX;
    expect(shift % 1).toBeGreaterThan(0.2);
  });
});

describe("niceBounds keeps the y scale still under small min/max wiggles", () => {
  it("rounds outward to 1/2/2.5/5 steps", () => {
    expect(niceBounds(70.3, 85.6)).toEqual({ lo: 70, hi: 90 });
    expect(niceBounds(70.31, 85.71)).toEqual(niceBounds(70.3, 85.6)); // same scale -> no re-raster
    expect(niceBounds(0, 1)).toEqual({ lo: 0, hi: 1 });
    expect(niceBounds(5, 5)).toEqual({ lo: 5, hi: 5 });
  });
});
