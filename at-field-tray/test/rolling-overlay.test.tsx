import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import Sparkline from "../src/components/Sparkline";
import { ProcessMemoryChart } from "../src/components/ProcessMemoryPanel";
import { DetailChart } from "../src/screens/SignalDetailScreen";
import { DETAIL_RAW_TEAL_MIX, formatDateTimeShort, tealShift } from "../src/lib/format";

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
    // user 2026-12-01: in this view the AVERAGE is the prominent line (series
    // colour, full opacity, bloom) and the RAW line is the faint teal one.
    const avg = el.querySelector('[data-testid="rolling-avg"]') as SVGElement;
    const raw = el.querySelector('[data-testid="raw-line"]') as SVGElement;
    expect(avg.getAttribute("stroke")).toMatch(/^url\(#detail-chart-grad/);
    expect(avg.getAttribute("stroke-opacity")).toBeNull();
    const bloom = /url\(#([^)]+)\)/.exec(avg.getAttribute("filter")!)![1];
    expect(el.querySelector(`filter[id="${bloom}"] feGaussianBlur`)).not.toBeNull();
    // user 2026-12-01: raw 15 % with its own soft haze; the average's glow much
    // stronger (two halos, each merged twice).
    expect(raw.getAttribute("stroke-opacity")).toBe("0.15");
    // the raw haze is wide faint strokes with a CSS blur (an SVG blur filter on it shimmered when scrolling)
    expect(raw.getAttribute("filter")).toBeNull();
    const halos = [...el.querySelectorAll('[data-testid="raw-glow"]')];
    expect(halos.length).toBe(2);
    for (const h of halos) {
      expect(h.getAttribute("filter")).toBeNull();
      expect((h as SVGElement).style.filter).toMatch(/^blur\(/);
      expect(h.getAttribute("points")).toBe(raw.getAttribute("points"));
      expect(Number(h.getAttribute("stroke-width"))).toBeGreaterThan(Number(raw.getAttribute("stroke-width")));
      expect(Number(h.getAttribute("stroke-opacity"))).toBeLessThan(0.15);
    }
    const avgGlow = el.querySelector(`filter[id="${bloom}"]`)!;
    const stds = [...avgGlow.querySelectorAll("feGaussianBlur")].map((b) => Number(b.getAttribute("stdDeviation")));
    expect(stds.length).toBe(2);
    expect(Math.max(...stds)).toBeGreaterThanOrEqual(6); // was a single 2.2 halo
    expect(avgGlow.querySelectorAll("feMergeNode").length).toBeGreaterThanOrEqual(5);
    expect(Number(raw.getAttribute("stroke-width"))).toBeLessThan(Number(avg.getAttribute("stroke-width")));
    const rawGrad = el.querySelector(`linearGradient[id="${/url\(#([^)]+)\)/.exec(raw.style.stroke)![1]}"]`)!;
    const dataGrad = el.querySelector(`linearGradient[id="${/url\(#([^)]+)\)/.exec(avg.getAttribute("stroke")!)![1]}"]`)!;
    const rs = [...rawGrad.querySelectorAll("stop")].map((x) => x.getAttribute("stop-color"));
    const ds = [...dataGrad.querySelectorAll("stop")].map((x) => x.getAttribute("stop-color"));
    expect(rs).toEqual(ds.map((c) => tealShift(c!, DETAIL_RAW_TEAL_MIX)));
    expect(DETAIL_RAW_TEAL_MIX).toBeGreaterThanOrEqual(0.6); // reads as teal, not dim green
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

describe("average styling + hover (user 2026-12-01: 50 %, glow, hover = real vs avg)", () => {
  function glowOf(root: HTMLElement): void {
    for (const avg of root.querySelectorAll('[data-testid="rolling-avg"]')) {
      expect(avg.getAttribute("stroke-opacity")).toBe("0.5");
      const id = /url\(#([^)]+)\)/.exec(avg.getAttribute("filter") ?? "")?.[1];
      expect(id, "average has a glow filter").toBeTruthy();
      const f = root.querySelector(`filter[id="${id}"]`)!;
      expect(f.querySelector("feGaussianBlur")).not.toBeNull();
      expect(f.querySelectorAll("feMergeNode")).toHaveLength(2); // halo + the line itself
    }
  }

  it("tiles and memory graph: 50 % average with a glow, on top (detail: see the swap test)", () => {
    const tile = render(<Sparkline values={series} threshold={55} />);
    glowOf(tile);
    assertAverageOnTop(tile);
    host?.remove();
    const det = render(
      <DetailChart
        data={{ signal: "x", hours: 1, now: 2000, unit: "", source: "t", count: series.length,
          samples: series.map((p) => [p.ts, p.value] as [number, number]) }}
        threshold={80}
        fmt={(v) => v.toFixed(1)}
      />,
    );
    assertAverageOnTop(det); // (detail styling is asserted in its own test)
    host?.remove();
    const GB = 1024 ** 3;
    const mem = render(
      <ProcessMemoryChart
        proc={{ pid: 1, name: "p", rule: "process-rss-cap", signal: "process.rss_bytes", threshold: 40 * GB,
          watched: true, points: Array.from({ length: 30 }, (_, i) => [i * 60, (30 + i) * GB, 10 * GB] as [number, number, number]) }}
      />,
    );
    glowOf(mem);
  });

  it("tiles still draw the raw line AND the average (grid unchanged)", () => {
    const el = render(<Sparkline values={series} />);
    const lines = [...el.querySelectorAll("polyline")];
    expect(lines.filter((l) => l.getAttribute("data-testid") === "rolling-avg")).toHaveLength(1);
    expect(lines.filter((l) => l.getAttribute("data-testid") !== "rolling-avg").length).toBeGreaterThanOrEqual(1);
  });

  function hoverAt(svg: SVGSVGElement, frac: number) {
    svg.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 100, right: 1000, bottom: 100, x: 0, y: 0, toJSON() {} }) as DOMRect;
    act(() => {
      svg.dispatchEvent(new MouseEvent("mousemove", { bubbles: true, clientX: frac * 1000, clientY: 50 }));
    });
  }

  it("tile hover shows only 'real' and 'avg'", () => {
    const el = render(<Sparkline values={series} formatValue={(v) => v.toFixed(1)} threshold={55} />);
    hoverAt(el.querySelector("svg")!, 0.5);
    const tip = el.querySelector('[data-testid="hover-tooltip"]') as HTMLElement;
    const rows = [...tip.children].map((c) => c.textContent);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatch(/^real \d+\.\d$/);
    expect(rows[1]).toMatch(/^avg \d+\.\d$/);
    expect(tip.textContent).not.toMatch(/threshold|ago|min avg|s avg/);
  });

  it("tile hover adds a tiny date + time when the samples carry real timestamps", () => {
    const t0 = 1_797_570_000; // 2026-12-17
    const real = series.map((p, i) => ({ ts: t0 + i, value: p.value }));
    const el = render(<Sparkline values={real} formatValue={(v) => v.toFixed(1)} />);
    hoverAt(el.querySelector("svg")!, 0.5);
    const tip = el.querySelector('[data-testid="hover-tooltip"]') as HTMLElement;
    const rows = [...tip.children];
    expect(rows).toHaveLength(3);
    expect(rows[2].textContent).toBe(formatDateTimeShort(t0 + 60));
    expect(rows[2].className).toContain("text-[9px]");
  });

  it("tile x is time, not index: a spliced 24 h series gives the last hour its share", () => {
    // 23 h of 60 s means, then the newest hour at 1 Hz -- the /signals?hours=24 shape.
    const t0 = 1_797_570_000;
    const pts: { ts: number; value: number }[] = [];
    for (let t = t0; t < t0 + 23 * 3600; t += 60) pts.push({ ts: t, value: 50 });
    const hourStart = pts.length;
    for (let t = t0 + 23 * 3600; t <= t0 + 24 * 3600; t++) pts.push({ ts: t, value: 60 });
    const el = render(<Sparkline values={pts} width={240} />);
    const raw = [...el.querySelectorAll("polyline")].find((l) => !l.getAttribute("data-testid"))!;
    const xs = raw.getAttribute("points")!.split(" ").map((p) => Number(p.split(",")[0]));
    // 23/24 of the way across, not hourStart/length (~0.21) of the way.
    expect(xs[hourStart] / 240).toBeCloseTo(23 / 24, 2);
    hoverAt(el.querySelector("svg")!, 0.5);
    const tip = el.querySelector('[data-testid="hover-tooltip"]') as HTMLElement;
    expect(tip.children[2].textContent).toBe(formatDateTimeShort(t0 + 12 * 3600));
  });

  it("detail hover shows 'real', 'avg' and only a tiny time", () => {
    const el = render(
      <DetailChart
        data={{ signal: "x", hours: 1, now: 2000, unit: "", source: "t", count: series.length,
          samples: series.map((p) => [p.ts, p.value] as [number, number]) }}
        threshold={80}
        fmt={(v) => v.toFixed(1)}
      />,
    );
    hoverAt(el.querySelector("svg")!, 0.5);
    const tip = el.querySelector('[data-testid="hover-tooltip"]') as HTMLElement;
    const rows = [...tip.children];
    expect(rows.map((r) => r.textContent?.split(" ")[0])).toEqual(["real", "avg", rows[2].textContent?.split(" ")[0]]);
    expect(rows[2].className).toContain("text-[9px]");
    expect(tip.textContent).not.toMatch(/trigger|ago|⚠|min avg/);
  });
});

describe("single-graph chart scrolls by whole pixels (shimmer fix, 2026-12-02)", () => {
  function xOf(el: HTMLElement, idx: number): number {
    const pts = (el.querySelector('[data-testid="raw-line"]') as SVGElement).getAttribute("points")!.split(" ");
    return Number(pts[idx].split(",")[0]);
  }
  it("a fixed sample moves by 0 or a whole pixel when one new 1 Hz sample arrives", () => {
    const mk = (T: number) => {
      const samples: [number, number][] = [];
      for (let t = T - 3600; t <= T; t++) samples.push([t, 70 + ((t * 7919) % 13)]);
      return { signal: "x", hours: 1, now: T, unit: "", source: "t", count: samples.length, samples };
    };
    const shifts: number[] = [];
    for (let T = 1_796_000_000; T < 1_796_000_012; T++) {
      const a = render(<DetailChart data={mk(T)} threshold={null} fmt={(v) => v.toFixed(1)} />);
      const xa = xOf(a, 3000); // sample at T - 600
      host?.remove();
      const b = render(<DetailChart data={mk(T + 1)} threshold={null} fmt={(v) => v.toFixed(1)} />);
      const xb = xOf(b, 2999); // the same timestamp, one index earlier
      host?.remove();
      shifts.push(xa - xb);
    }
    // jsdom has no layout, so one "pixel" is one viewBox unit here; the
    // unsnapped chart moved 928/3600 = 0.26 of one on every tick.
    for (const s of shifts) expect(Math.abs(s - Math.round(s))).toBeLessThan(0.002);
    expect(shifts.some((s) => Math.round(s) === 0)).toBe(true);
    expect(shifts.some((s) => Math.round(s) === 1)).toBe(true);
  });
});
