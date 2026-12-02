import { useEffect, useId, useMemo, useRef, useState } from "react";
import { motion } from "framer-motion";
import { api } from "../lib/api";
import type { RulesSnapshot, SignalHistorySnapshot } from "../lib/api";
import { usePolling } from "../lib/hooks";
import {
  formatBytes,
  formatTimeOfDay,
  MEAN_LINE_WIDTH_RATIO,
  rollingAverage,
  DETAIL_RAW_TEAL_MIX,
  DETAIL_RAW_OPACITY,
  DETAIL_RAW_HALOS,
  DETAIL_AVG_GLOW_STD,
  niceBounds,
  pixelSnappedWindow,
  formatValue as fmtUnit,
  rampForValue,
  rampGradientStops,
  signalDisplayName,
  tealShift,
} from "../lib/format";

interface Props {
  signal: string;
  rules: RulesSnapshot | null;
  onBack: () => void;
  refreshGen?: number;
}

const RANGE_OPTIONS: Array<{ id: string; label: string; hours: number; pollMs: number }> = [
  { id: "1h", label: "1 hour", hours: 1, pollMs: 1000 },
  { id: "6h", label: "6 hours", hours: 6, pollMs: 5000 },
  { id: "24h", label: "24 hours", hours: 24, pollMs: 30000 },
];

/**
 * Per-signal drill-down. Polls /signals/history for the selected window
 * (1h / 6h / 24h) and renders a full-pane time-series chart with a
 * threshold reference line, hover tooltip, and summary stats.
 *
 * Mixed-resolution semantics (server-side): the most recent hour is
 * 1 Hz raw samples; 1-6h ago is 10-second means; 6-24h ago is 60-second
 * means. Each averaged tier represents the MEAN of its window, so a
 * 30-second spike from 4 hours ago shows up dampened (averaged into a
 * 10-s sample) but never disappears.
 */
export default function SignalDetailScreen({ signal, rules, onBack, refreshGen }: Props) {
  const [rangeIdx, setRangeIdx] = useState(0);
  const range = RANGE_OPTIONS[rangeIdx];

  const { data, reachable, refresh } = usePolling<SignalHistorySnapshot>(
    () => api.signalHistory(signal, range.hours),
    range.pollMs,
  );

  useEffect(() => {
    if (refreshGen != null && refreshGen > 0) refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshGen]);

  // Refetch immediately when range changes so the chart doesn't lag a
  // poll cycle behind the click.
  useEffect(() => {
    refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rangeIdx]);

  // Threshold for this signal -- pick the lowest-threshold rule (it's
  // the one that fires first).
  const threshold = useMemo(() => {
    let lowest: number | null = null;
    for (const r of rules?.effective ?? []) {
      if (r.signal === signal && (lowest == null || r.threshold < lowest)) {
        lowest = r.threshold;
      }
    }
    return lowest;
  }, [rules, signal]);

  const stats = useMemo(() => {
    if (!data || data.samples.length === 0) return null;
    let lo = Infinity;
    let hi = -Infinity;
    let sum = 0;
    let timeOver = 0;
    let prev: [number, number] | null = null;
    for (const [ts, v] of data.samples) {
      if (v < lo) lo = v;
      if (v > hi) hi = v;
      sum += v;
      if (threshold != null && prev) {
        const [pTs, pV] = prev;
        const dt = ts - pTs;
        if (pV > threshold) timeOver += dt;
      }
      prev = [ts, v];
    }
    return {
      min: lo,
      max: hi,
      mean: sum / data.samples.length,
      latest: data.samples[data.samples.length - 1][1],
      timeOverS: timeOver,
      sampleCount: data.samples.length,
      windowS: range.hours * 3600,
    };
  }, [data, threshold, range.hours]);

  const fmt = (v: number) => (data ? fmtUnit(v, data.unit) : v.toFixed(2));

  return (
    <div className="flex flex-col h-full">
      {/* Header bar with Back, signal name, range picker */}
      <div className="px-4 py-3 border-b border-[var(--color-border)] flex items-center gap-3">
        <button
          onClick={onBack}
          className="px-2 py-1 rounded text-xs border border-[var(--color-border-strong)]
                     bg-[var(--color-surface-raised)] hover:bg-[var(--color-surface-hover)] transition"
          title="Back to signal grid (Esc)"
        >
          ← Back
        </button>
        <div className="flex-1 min-w-0">
          <div className="text-sm font-semibold truncate">{signalDisplayName(signal)}</div>
          <div className="text-[10px] font-mono text-[var(--color-text-tertiary)] truncate">
            {signal}
            {data?.source && <> · source: {data.source}</>}
          </div>
        </div>
        <div className="flex gap-1">
          {RANGE_OPTIONS.map((r, i) => (
            <button
              key={r.id}
              onClick={() => setRangeIdx(i)}
              className="px-2.5 py-1 text-xs rounded border transition"
              style={{
                borderColor:
                  i === rangeIdx ? "var(--color-accent)" : "var(--color-border-strong)",
                background:
                  i === rangeIdx
                    ? "var(--color-surface-hover)"
                    : "var(--color-surface-raised)",
                color: i === rangeIdx ? "var(--color-text-primary)" : "var(--color-text-secondary)",
              }}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>

      {/* Stats strip */}
      {stats && (
        <div className="px-4 py-2 border-b border-[var(--color-border)] flex flex-wrap gap-x-6 gap-y-1 text-xs">
          <Stat label="Now" value={fmt(stats.latest)} live highlight={threshold != null && stats.latest > threshold} />
          <Stat label="Min" value={fmt(stats.min)} />
          <Stat label="Mean" value={fmt(stats.mean)} />
          <Stat label="Max" value={fmt(stats.max)} highlight={threshold != null && stats.max > threshold} />
          {threshold != null && (
            <>
              <Stat label="Trigger" value={fmt(threshold)} muted />
              <Stat
                label="Time over trigger"
                value={formatDuration(stats.timeOverS)}
                highlight={stats.timeOverS > 0}
              />
            </>
          )}
          <Stat label="Samples" value={`${stats.sampleCount}`} muted />
        </div>
      )}

      {/* Main chart pane */}
      <div className="flex-1 min-h-0 p-4">
        {!reachable && (
          <div className="text-sm text-[var(--color-text-secondary)]">Service unreachable.</div>
        )}
        {reachable && !data && (
          <div className="text-sm text-[var(--color-text-secondary)]">Loading…</div>
        )}
        {data && data.samples.length === 0 && (
          <div className="text-sm text-[var(--color-text-secondary)]">
            No samples in the last {range.label} for this signal.
          </div>
        )}
        {data && data.samples.length > 0 && (
          <DetailChart data={data} threshold={threshold} fmt={fmt} />
        )}
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────
// Chart: SVG, hand-rolled, with hover crosshair + axis labels
// ─────────────────────────────────────────────────────────────────────

/** Data-line width of the single-graph view (user 2026-12-01: thinner; was
    1.25). The rolling average is MEAN_LINE_WIDTH_RATIO of it. */
const DETAIL_STROKE = 0.8;

export function DetailChart({
  data,
  threshold,
  fmt,
}: {
  data: SignalHistorySnapshot;
  threshold: number | null;
  fmt: (v: number) => string;
}) {
  const uid = useId().replace(/:/g, "");
  const gradientId = `detail-chart-grad-${uid}`;
  const rawGradientId = `detail-chart-raw-grad-${uid}`;
  const bloomId = `detail-chart-bloom-${uid}`;
  const width = 1000;
  const height = 360;
  const padL = 56;
  const padR = 16;
  const padT = 12;
  const padB = 28;
  const innerW = width - padL - padR;
  const innerH = height - padT - padB;

  // Rendered width in DEVICE pixels (the SVG stretches to its box), so the
  // time axis can scroll by whole device pixels -- see pixelSnappedWindow.
  const boxRef = useRef<HTMLDivElement | null>(null);
  const [devW, setDevW] = useState(0);
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const measure = () => setDevW(el.clientWidth * (window.devicePixelRatio || 1));
    measure();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    return () => ro?.disconnect();
  }, []);

  const samples = data.samples;
  const tsHiData = samples[samples.length - 1][0];
  // Fixed span (the range asked for, not the span the samples happen to
  // cover) and an origin that advances in whole device pixels: a new sample
  // no longer slides every point by a fraction of a pixel (the shimmer).
  const tRange = Math.max(1, (data.hours || 0) * 3600 || tsHiData - samples[0][0]);
  const plotDevPx = devW > 0 ? (devW * innerW) / width : innerW;
  const { lo: tsLo } = pixelSnappedWindow(tsHiData, tRange, plotDevPx);
  const plotClipId = `detail-chart-clip-${uid}`;

  let lo = Infinity;
  let hi = -Infinity;
  for (const [, v] of samples) {
    if (v < lo) lo = v;
    if (v > hi) hi = v;
  }
  if (threshold != null) {
    lo = Math.min(lo, threshold);
    hi = Math.max(hi, threshold);
  }
  if (hi - lo < 1e-6) {
    hi += 1;
    lo -= 1;
  }
  // Pad y-range slightly so the line never touches the top/bottom border,
  // then round outward to nice steps so small min/max changes don't
  // rescale the whole chart from one tick to the next.
  const yPad = (hi - lo) * 0.08;
  ({ lo, hi } = niceBounds(lo - yPad, hi + yPad));
  const yRange = hi - lo;

  const xFor = (ts: number) => padL + ((ts - tsLo) / tRange) * innerW;
  const yFor = (v: number) => padT + (1 - (v - lo) / yRange) * innerH;

  const polyPoints = samples
    .map(([ts, v]) => `${xFor(ts).toFixed(3)},${yFor(v).toFixed(3)}`)
    .join(" ");

  const thresholdY = threshold != null ? yFor(threshold) : null;
  // Centred rolling average (time-weighted ~1 min, wider where the history
  // is thinned to 60 s samples; see rollingAverage).
  const roll = useMemo(() => rollingAverage(samples), [samples]);
  const rollPoints = roll.map((r) => `${xFor(r.ts).toFixed(3)},${yFor(r.value).toFixed(3)}`).join(" ");
  const rollAt = (ts: number) => roll.find((r) => r.ts === ts);

  // Y-axis ticks: 4 evenly spaced.
  const yTicks = [0, 0.33, 0.66, 1].map((t) => lo + t * yRange);
  // X-axis ticks: ~5 evenly spaced across the visible range.
  const xTicks = Array.from({ length: 5 }, (_, i) => tsLo + (i / 4) * tRange);

  // Hover state
  const [hover, setHover] = useState<{ idx: number; clientX: number } | null>(null);
  const handleMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const svg = e.currentTarget;
    const rect = svg.getBoundingClientRect();
    const xRatio = (e.clientX - rect.left) / rect.width;
    const xVB = xRatio * width;
    if (xVB < padL || xVB > width - padR) {
      setHover(null);
      return;
    }
    const ts = tsLo + ((xVB - padL) / innerW) * tRange;
    // Binary search for nearest sample.
    let l = 0;
    let r = samples.length - 1;
    while (l < r) {
      const mid = (l + r) >> 1;
      if (samples[mid][0] < ts) l = mid + 1;
      else r = mid;
    }
    const cands = [Math.max(0, l - 1), l, Math.min(samples.length - 1, l + 1)];
    let best = cands[0];
    let bestDt = Math.abs(samples[best][0] - ts);
    for (const c of cands) {
      const dt = Math.abs(samples[c][0] - ts);
      if (dt < bestDt) {
        best = c;
        bestDt = dt;
      }
    }
    setHover({ idx: best, clientX: e.clientX });
  };

  const hoverSample = hover != null ? samples[hover.idx] : null;
  // The line is colored with a vertical plasma gradient: hot colors at
  // the top of the chart (high values), cool at the bottom. So a spike
  // up to the threshold reads as orange even after the curve drops back.
  const stops = rampGradientStops(lo, hi, threshold);
  const stroke = `url(#${gradientId})`;
  // Color the hover dot to match the curve underneath -- ramp is value-
  // anchored, so the dot color is independent of the visible Y range.
  const hoverDotColor = hoverSample
    ? rampForValue(hoverSample[1], threshold)
    : "var(--color-accent)";

  return (
    <div className="relative h-full w-full" ref={boxRef}>
      <motion.svg
        viewBox={`0 0 ${width} ${height}`}
        className="w-full h-full"
        preserveAspectRatio="none"
        onMouseMove={handleMove}
        onMouseLeave={() => setHover(null)}
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.2 }}
      >
        {/* Brand-ramp gradient stroke. Color is anchored to threshold
            (cool below, brand orange at, red above); opacity fades the
            curve toward the bg at the trough of its current dynamic
            range so peaks pop and quiet stretches recede. Anchored to
            the SVG viewBox via userSpaceOnUse so the opacity range is
            stable regardless of where data is clustered. */}
        <defs>
          <linearGradient id={gradientId} gradientUnits="userSpaceOnUse"
            x1={0} y1={0} x2={0} y2={height}>
            {stops.map((s, i) => (
              <stop key={i} offset={s.offset} stopColor={s.color} stopOpacity={s.opacity} />
            ))}
          </linearGradient>
          {/* Teal-nudged copy of the gradient: the faint RAW line in this view. */}
          <linearGradient id={rawGradientId} gradientUnits="userSpaceOnUse"
            x1={0} y1={0} x2={0} y2={height}>
            {stops.map((s, i) => (
              <stop key={i} offset={s.offset} stopColor={tealShift(s.color, DETAIL_RAW_TEAL_MIX)} stopOpacity={s.opacity} />
            ))}
          </linearGradient>
          {/* CRT phosphor bloom (Magi terminal aesthetic). Slightly
              larger stdDeviation than the tile sparkline because this
              chart has more vertical real estate and a thicker stroke. */}
          {/* The plot area: points just left of the snapped window edge are
              clipped instead of drawn over the axis labels. */}
          <clipPath id={plotClipId}>
            <rect x={padL} y={0} width={innerW} height={height} />
          </clipPath>
          {/* Single-graph glows (user 2026-12-01: "way more glow" on both
              lines). The average: a tight halo plus a wide one, each merged
              twice so the glow is clearly visible. (The raw line's haze is
              drawn with wide strokes, see below.) */}
          <filter id={bloomId} data-testid="avg-glow" filterUnits="userSpaceOnUse" x={0} y={0} width={width} height={height}>
            <feGaussianBlur in="SourceGraphic" stdDeviation={DETAIL_AVG_GLOW_STD[0]} result="tight" />
            <feGaussianBlur in="SourceGraphic" stdDeviation={DETAIL_AVG_GLOW_STD[1]} result="wide" />
            <feMerge>
              <feMergeNode in="wide" />
              <feMergeNode in="wide" />
              <feMergeNode in="tight" />
              <feMergeNode in="tight" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* Y-axis grid + labels */}
        {yTicks.map((v, i) => {
          const y = yFor(v);
          return (
            <g key={`y${i}`}>
              <line
                x1={padL}
                x2={width - padR}
                y1={y}
                y2={y}
                stroke="var(--color-border)"
                strokeWidth={0.5}
                strokeDasharray={i === 0 || i === yTicks.length - 1 ? "" : "2 4"}
              />
              <text
                x={padL - 6}
                y={y + 3}
                textAnchor="end"
                fontSize="10"
                fill="var(--color-text-tertiary)"
              >
                {fmt(v)}
              </text>
            </g>
          );
        })}

        {/* X-axis labels */}
        {xTicks.map((ts, i) => (
          <text
            key={`x${i}`}
            x={xFor(ts)}
            y={height - padB + 14}
            textAnchor={i === 0 ? "start" : i === xTicks.length - 1 ? "end" : "middle"}
            fontSize="10"
            fill="var(--color-text-tertiary)"
          >
            {formatTimeOfDay(ts)}
          </text>
        ))}

        {/* Threshold line. Red because crossing it is the action that the
            user cares about; making it warning-yellow undersells the
            severity. */}
        {thresholdY != null && (
          <>
            <line
              x1={padL}
              x2={width - padR}
              y1={thresholdY}
              y2={thresholdY}
              stroke="var(--color-danger)"
              strokeWidth={1}
              strokeDasharray="4 4"
              opacity={0.75}
            />
            <text
              x={width - padR - 4}
              y={thresholdY - 5}
              textAnchor="end"
              fontFamily="var(--font-display)"
              fontSize={12}
              fontWeight={700}
              letterSpacing="0.08em"
              fill="var(--color-danger)"
              style={{
                filter:
                  "drop-shadow(0 0 2px var(--color-danger)) drop-shadow(0 0 6px color-mix(in srgb, var(--color-danger) 50%, transparent))",
              }}
            >
              TRIGGER {fmt(threshold!)}
            </text>
          </>
        )}

        {/* SINGLE-GRAPH VIEW: the AVERAGE is the prominent line (user
            2026-12-01). The raw data is the faint one -- the series'
            gradient nudged toward teal, 15 % opacity, a soft haze, thinner --
            and the average is drawn on top of it in the series' normal
            gradient at full opacity with the phosphor bloom. The raw line is
            blended DETAIL_RAW_TEAL_MIX toward teal so it reads as teal, not
            as a dim copy of the series colour. Widths are
            swapped with the roles (average DETAIL_STROKE, raw 0.65x of it)
            so the prominent line is also the heavier one. */}
        <g clipPath={`url(#${plotClipId})`}>
        {/* The raw line's glow: wide faint copies of the same path softened
            by a CSS blur, NOT an SVG feGaussianBlur. Measured 2026-12-02
            (frame diffs of the live-scrolling chart): an SVG blur over this
            dense 1 Hz line, and plain wide strokes too, changed ~2 % of the
            chart on every 1 px scroll; a CSS blur is applied in device space
            and shifts cleanly (0.1 %, same as no glow at all). */}
        {DETAIL_RAW_HALOS.map(([w, a, blurPx], i) => (
          <polyline
            key={`halo${i}`}
            data-testid="raw-glow"
            points={polyPoints}
            fill="none"
            style={{ stroke: `url(#${rawGradientId})`, filter: `blur(${blurPx}px)` }}
            strokeWidth={w}
            strokeOpacity={DETAIL_RAW_OPACITY * a}
            strokeLinejoin="round"
            strokeLinecap="round"
          />
        ))}
        <polyline
          data-testid="raw-line"
          points={polyPoints}
          fill="none"
          style={{ stroke: `url(#${rawGradientId})` }}
          strokeWidth={DETAIL_STROKE * MEAN_LINE_WIDTH_RATIO}
          strokeOpacity={DETAIL_RAW_OPACITY}
          strokeLinejoin="round"
          strokeLinecap="round"
        />
        {roll.length > 1 && (
          <polyline
            data-testid="rolling-avg"
            points={rollPoints}
            fill="none"
            stroke={stroke}
            strokeWidth={DETAIL_STROKE}
            strokeLinejoin="round"
            strokeLinecap="round"
            filter={`url(#${bloomId})`}
          />
        )}
        </g>

        {/* Hover crosshair */}
        {hover != null && hoverSample && (
          <>
            <line
              x1={xFor(hoverSample[0])}
              x2={xFor(hoverSample[0])}
              y1={padT}
              y2={height - padB}
              stroke="var(--color-text-tertiary)"
              strokeWidth={0.5}
              opacity={0.6}
            />
            <circle
              cx={xFor(hoverSample[0])}
              cy={yFor(hoverSample[1])}
              r={3.5}
              fill={hoverDotColor}
              stroke="var(--color-bg)"
              strokeWidth={1.5}
            />
          </>
        )}
      </motion.svg>
      {hover != null && hoverSample && (
        <DetailHoverTooltip
          ts={hoverSample[0]}
          value={hoverSample[1]}
          fmt={fmt}
          avg={rollAt(hoverSample[0])}
          xFrac={
            (xFor(hoverSample[0]) - padL) / innerW > 0.5
              ? null
              : (xFor(hoverSample[0]) - padL) / innerW
          }
          xFracRight={
            (xFor(hoverSample[0]) - padL) / innerW > 0.5
              ? 1 - (xFor(hoverSample[0]) - padL) / innerW
              : null
          }
        />
      )}
    </div>
  );
}

/** Hover: the raw value and the rolling average there (user 2026-12-01),
    plus the time of day in small print (the 6 h / 24 h views need it). */
function DetailHoverTooltip({
  ts,
  value,
  fmt,
  xFrac,
  xFracRight,
  avg,
}: {
  ts: number;
  value: number;
  fmt: (v: number) => string;
  xFrac: number | null;
  xFracRight: number | null;
  avg?: { value: number; windowS: number };
}) {
  return (
    <div
      data-testid="hover-tooltip"
      className="absolute pointer-events-none text-xs px-3 py-1.5 rounded tabular-nums
                 border border-[var(--color-border-strong)] bg-[var(--color-surface-raised)]
                 shadow z-10"
      style={{
        // x offset is in the inner chart space; we approximate by using
        // CSS percentages relative to the parent <div> which is 100%.
        left: xFrac != null ? `calc(${(xFrac * 100).toFixed(1)}% + 56px)` : undefined,
        right: xFracRight != null ? `calc(${(xFracRight * 100).toFixed(1)}% + 16px)` : undefined,
        top: 16,
      }}
    >
      <div>real <span className="font-semibold">{fmt(value)}</span></div>
      {avg && (
        <div className="text-[var(--color-text-secondary)]">avg <span className="font-semibold">{fmt(avg.value)}</span></div>
      )}
      <div className="text-[9px] text-[var(--color-text-tertiary)]">{formatTimeOfDay(ts)}</div>
    </div>
  );
}

function Stat({
  label,
  value,
  highlight,
  muted,
  live,
}: {
  label: string;
  value: string;
  highlight?: boolean;
  muted?: boolean;
  /** The live "Now" value -- painted in the theme's data color so it
      reads as the signature 3rd color, matching the Signals tiles. */
  live?: boolean;
}) {
  const color = highlight
    ? "var(--color-danger)"
    : muted
    ? "var(--color-text-tertiary)"
    : live
    ? "var(--color-detail)"
    : "var(--color-text-primary)";
  return (
    <div>
      <div className="hud hud-dim text-[10px] uppercase tracking-wider text-[var(--color-text-tertiary)]">
        {label}
      </div>
      <div
        className={`text-sm tabular-nums font-medium${highlight || (!muted && !highlight) ? " hud-glow" : ""}`}
        style={{ color }}
      >
        {value}
      </div>
    </div>
  );
}

function formatDuration(s: number): string {
  if (s <= 0) return "0s";
  if (s < 60) return `${s.toFixed(0)}s`;
  if (s < 3600) return `${(s / 60).toFixed(1)}m`;
  return `${(s / 3600).toFixed(1)}h`;
}

// Touch the import so eslint doesn't complain about formatBytes being unused
// (kept exported from format.ts for other screens).
void formatBytes;
