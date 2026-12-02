import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import Sparkline from "../src/components/Sparkline";
import { ProcessMemoryChart } from "../src/components/ProcessMemoryPanel";
import { DetailChart } from "../src/screens/SignalDetailScreen";
import { tealShift } from "../src/lib/format";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement | null = null;
function render(node: React.ReactNode): HTMLDivElement {
  host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  act(() => root.render(node));
  return host;
}
afterEach(() => {
  host?.remove();
  host = null;
});

const series = Array.from({ length: 120 }, (_, i) => ({ ts: 1_000 + i, value: 50 + 10 * Math.sin(i / 9) }));

/** The rolling-average polyline must come AFTER every data polyline (SVG paints in document order). */
function assertAverageOnTop(root: HTMLElement) {
  const lines = [...root.querySelectorAll("polyline")];
  const avg = lines.map((l, i) => (l.getAttribute("data-testid") === "rolling-avg" ? i : -1)).filter((i) => i >= 0);
  const data = lines.map((l, i) => (l.getAttribute("data-testid") === "rolling-avg" ? -1 : i)).filter((i) => i >= 0);
  expect(avg.length).toBeGreaterThan(0);
  expect(data.length).toBeGreaterThan(0);
  expect(Math.min(...avg)).toBeGreaterThan(Math.max(...data));
}

describe("tealShift (the average's colour)", () => {
  it("blends 30 % toward #2dd4bf, keeping the series' own hue recognisable", () => {
    expect(tealShift("rgb(255, 0, 0)")).toBe("rgb(192, 64, 57)");
    expect(tealShift("#000000")).toBe("rgb(14, 64, 57)");
    expect(tealShift("#2dd4bf")).toBe("rgb(45, 212, 191)"); // teal stays teal
    expect(tealShift("var(--color-detail)")).toBe("color-mix(in srgb, var(--color-detail) 70%, #2dd4bf)");
  });
});

describe("rolling average is drawn on top, in its teal-shifted colour", () => {
  it("tile sparkline", () => {
    const el = render(<Sparkline values={series} threshold={55} />);
    assertAverageOnTop(el);
    const avg = el.querySelector('[data-testid="rolling-avg"]') as SVGElement;
    const ref = /url\(#([^)]+)\)/.exec(avg.style.stroke)![1];
    const grads = [...el.querySelectorAll("linearGradient")];
    const avgGrad = grads.find((g) => g.id === ref)!;
    const dataGrad = grads.find((g) => g.id !== ref)!;
    const a = [...avgGrad.querySelectorAll("stop")].map((s) => s.getAttribute("stop-color"));
    const d = [...dataGrad.querySelectorAll("stop")].map((s) => s.getAttribute("stop-color"));
    expect(a).toEqual(d.map((c) => tealShift(c!)));
  });

  it("tile sparkline with a flat colour", () => {
    const el = render(<Sparkline values={series} color="#ff0000" />);
    assertAverageOnTop(el);
    const avg = el.querySelector('[data-testid="rolling-avg"]') as SVGElement;
    expect(avg.style.stroke).toBe("rgb(192, 64, 57)");
  });

  it("single-graph detail chart", () => {
    const el = render(
      <DetailChart
        data={{ signal: "x", hours: 1, now: 2000, unit: "°C", source: "t", count: series.length,
          samples: series.map((p) => [p.ts, p.value] as [number, number]) }}
        threshold={80}
        fmt={(v) => v.toFixed(0)}
      />,
    );
    assertAverageOnTop(el);
    expect((el.querySelector('[data-testid="rolling-avg"]') as SVGElement).style.stroke).toMatch(/^url\(#detail-chart-avg-grad/);
  });

  it("process memory chart (two series, both averages above both lines)", () => {
    const GB = 1024 ** 3;
    const el = render(
      <ProcessMemoryChart
        proc={{ pid: 1, name: "p", rule: "process-rss-cap", signal: "process.rss_bytes", threshold: 40 * GB,
          watched: true, points: Array.from({ length: 30 }, (_, i) => [i * 60, (30 + i) * GB, 10 * GB] as [number, number, number]) }}
      />,
    );
    assertAverageOnTop(el);
    const avgs = [...el.querySelectorAll('[data-testid="rolling-avg"]')] as SVGElement[];
    expect(avgs).toHaveLength(2);
    expect(avgs[0].getAttribute("style")).toContain("color-mix(in srgb, var(--color-detail) 70%, #2dd4bf)");
  });
});

describe("tile line widths (user 2026-12-01: thinner in the grid)", () => {
  it("data line is an even ~1.1 px on screen; average 0.65x of it, on top", () => {
    const el = render(<Sparkline values={series} />);
    const lines = [...el.querySelectorAll("polyline")];
    const data = lines.find((l) => l.getAttribute("data-testid") !== "rolling-avg")!;
    const avg = lines.find((l) => l.getAttribute("data-testid") === "rolling-avg")!;
    expect(data.getAttribute("vector-effect")).toBe("non-scaling-stroke");
    expect(Number(data.getAttribute("stroke-width"))).toBeLessThanOrEqual(1.2);
    expect(Number(avg.getAttribute("stroke-width")) / Number(data.getAttribute("stroke-width"))).toBeCloseTo(0.65, 6);
    expect(avg.getAttribute("vector-effect")).toBe("non-scaling-stroke");
    assertAverageOnTop(el);
  });
});
