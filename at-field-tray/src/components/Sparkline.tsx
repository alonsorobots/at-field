import { useId, useRef, useState } from "react";
import {
  MEAN_LINE_OPACITY,
  MEAN_LINE_WIDTH_RATIO,
  rampForValue,
  rampGradientStops,
  rollingAverage,
  tealShift,
  AVG_GLOW_STD,
  formatDateTimeShort,
} from "../lib/format";

interface Point {
  /** unix seconds */
  ts: number;
  value: number;
}

interface Props {
  /**
   * Either a flat values array (legacy / minimal usage) or an array of
   * {ts, value} points. The latter unlocks the hover tooltip's
   * "X seconds ago" labelling.
   */
  values: number[] | Point[];
  width?: number;
  height?: number;
  threshold?: number | null;
  /**
   * Stroke override. By default the line is colored with a vertical
   * plasma gradient so each Y position maps to its own color (cool
   * purple for low values at the bottom of the chart, hot orange/yellow
   * for high values at the top). Set to a string to force a flat color.
   */
  color?: string;
  thresholdColor?: string;
  /** Optional per-point label formatter for the hover tooltip. */
  formatValue?: (v: number) => string;
  /**
   * Optional click handler. When provided, the SVG renders as a
   * cursor-pointer element so the user knows it's interactive (used by
   * SignalsScreen to drill into the per-signal detail view).
   */
  onClick?: () => void;
}

/**
 * SVG sparkline with optional hover tooltip and click-to-drill.
 *
 * Hand-rolled rather than using a chart library because each tile shows
 * ≤ 3600 points at 1 Hz refresh and we want zero JS overhead per redraw.
 * The path is normalized into a 0..1 coordinate space then scaled to the
 * SVG viewBox so re-renders never need to recompute pixel coords.
 *
 * Hover behavior: on mousemove we map the pointer's X to a time and
 * binary-search the nearest sample, then show a vertical
 * crosshair plus a value tooltip. We use SVG-native `<title>` as a
 * simple fallback for accessibility and let the React tooltip layer
 * handle the rich version.
 */
/**
 * Tile data-line width in SCREEN pixels (user 2026-12-01: thinner). The
 * viewBox is stretched non-uniformly into the tile (240x36 -> ~436x32 px,
 * x 1.8 / y 0.9), so a plain stroke-width came out ~2 px on steep segments
 * and ~1 px on flat ones; non-scaling-stroke makes it one even width. The
 * breach overlay is 1.4x and the rolling average MEAN_LINE_WIDTH_RATIO of it.
 */
export const TILE_STROKE_PX = 1.1;

export default function Sparkline({
  values,
  width = 240,
  height = 36,
  threshold = null,
  color,
  thresholdColor = "var(--color-danger)",
  formatValue,
  onClick,
}: Props) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const uid = useId().replace(/:/g, "");
  const gradientId = `sparkline-grad-${uid}`;
  const avgGradientId = `sparkline-avg-grad-${uid}`;
  const bloomId = `sparkline-bloom-${uid}`;
  const avgGlowId = `sparkline-avg-glow-${uid}`;
  const breachClipId = `sparkline-breach-${uid}`;

  // Normalize input to Point[] internally.
  const points: Point[] =
    values.length === 0
      ? []
      : typeof values[0] === "number"
      ? (values as number[]).map((v, i) => ({ ts: i, value: v }))
      : (values as Point[]);

  if (points.length < 2) {
    return (
      <svg viewBox={`0 0 ${width} ${height}`} className="sparkline" preserveAspectRatio="none">
        <text
          x={width / 2}
          y={height / 2 + 4}
          textAnchor="middle"
          fontSize="10"
          fill="var(--color-text-tertiary)"
        >
          {points.length === 0 ? "no data" : "warming up…"}
        </text>
      </svg>
    );
  }

  // ── Y domain ────────────────────────────────────────────────────────
  // Fit to the DATA (so the signal's own shape is always legible) with
  // padding, then treat the threshold as a *ceiling*. We only pull the
  // threshold into the plotted range once the signal has climbed close
  // enough that its exact position matters; when the limit sits far above
  // a calm signal we park a faint dashed line at the top edge instead of
  // squishing the signal into a flat line at the floor.
  //
  // This is the deliberate answer to "locked vs dynamic range": neither.
  // A locked range buries low signals; a purely dynamic range hides the
  // limit and makes idle jitter look alarming. Data-fit + a threshold that
  // eases into frame keeps every tile reading the same way and stops a
  // low, flat signal from being upstaged by (or mistaken for) the trigger.
  let dataLo = Infinity;
  let dataHi = -Infinity;
  for (const p of points) {
    if (p.value < dataLo) dataLo = p.value;
    if (p.value > dataHi) dataHi = p.value;
  }
  const dataSpan = dataHi - dataLo;
  // Amplitude floor so a dead-flat signal still shows a waveform with some
  // height rather than collapsing to a 1px line glued to the baseline.
  const floor = Math.max(Math.abs(dataHi) * 0.04, 0.5);
  const pad = Math.max(dataSpan * 0.2, floor);
  let lo = dataLo - pad;
  let hi = dataHi + pad;

  // Should the threshold be drawn at its true position, or parked at top?
  let thresholdInFrame = false;
  if (threshold != null) {
    if (threshold <= hi) {
      // Already inside the data-fit window (signal at/near/over the limit):
      // keep it where it truly is, and make sure it isn't clipped.
      thresholdInFrame = true;
      lo = Math.min(lo, threshold - pad * 0.25);
    } else {
      const headroom = threshold - dataHi;
      const domainSpan = hi - lo;
      if (headroom <= domainSpan * 1.5) {
        // Close enough that the gap to the limit is on the same scale as
        // the signal's own movement — show the real line position.
        hi = threshold + pad * 0.4;
        thresholdInFrame = true;
      }
      // else: limit is far above; leave the domain on the data and park
      // the dashed line at the top edge as a "ceiling is above" cue.
    }
  }
  if (hi - lo < 1e-6) {
    hi += 1;
    lo -= 1;
  }
  const range = hi - lo;
  // X is time, not index. The 6 h / 24 h windows splice three density tiers
  // (1 s, 10 s, 60 s), so spacing by index would hand the newest hour more
  // than half the tile. Flat-values callers get ts = index, i.e. even spacing.
  const ts0 = points[0].ts;
  const tSpan = Math.max(1e-9, points[points.length - 1].ts - ts0);
  const xAt = (i: number) => ((points[i].ts - ts0) / tSpan) * width;
  const yFor = (v: number) => height - ((v - lo) / range) * height;

  const polyPoints = points
    .map((p, i) => `${xAt(i).toFixed(1)},${yFor(p.value).toFixed(1)}`)
    .join(" ");

  // Close the line down to the baseline to fill the area underneath. The
  // filled mass is the single biggest readability fix: a low signal reads
  // as "the data sits down here" and is unmistakable from the thin, dashed,
  // floating trigger line.
  const lastX = xAt(points.length - 1);

  // Centred rolling average (time-weighted, ~1 min; see rollingAverage).
  // Same length/order as `points` when every value is finite, so it shares
  // the curve's x positions.
  const roll = rollingAverage(points.map((p) => [p.ts, p.value] as const));
  const rollPoints =
    roll.length === points.length
      ? roll.map((r, i) => `${xAt(i).toFixed(1)},${yFor(r.value).toFixed(1)}`).join(" ")
      : null;
  const areaPoints = `${polyPoints} ${lastX.toFixed(1)},${height} 0,${height}`;

  // Threshold line: true position when in-frame, otherwise parked just
  // inside the top edge and drawn fainter so it reads as "limit above".
  const thresholdParked = threshold != null && !thresholdInFrame;
  const thresholdY = threshold == null ? null : thresholdInFrame ? yFor(threshold) : 1.5;

  const handleMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const svg = svgRef.current;
    if (!svg) return;
    const rect = svg.getBoundingClientRect();
    // Pointer -> time, then snap to the nearest sample by binary search.
    const xVB = ((e.clientX - rect.left) / rect.width) * width;
    const target = ts0 + (xVB / width) * tSpan;
    let l = 0;
    let r = points.length - 1;
    while (l < r) {
      const mid = (l + r) >> 1;
      if (points[mid].ts < target) l = mid + 1;
      else r = mid;
    }
    if (l > 0 && target - points[l - 1].ts < points[l].ts - target) l -= 1;
    setHoverIdx(l);
  };

  const handleLeave = () => setHoverIdx(null);

  // `?? null`: the index can outlive a shorter series (range switched under the cursor).
  const hover = hoverIdx != null ? points[hoverIdx] ?? null : null;
  const hoverX = hover != null ? xAt(hoverIdx!) : null;
  const hoverY = hover != null ? yFor(hover.value) : null;

  // Use a vertical plasma gradient as the stroke unless the caller
  // forced a flat color. The gradient maps Y → plasma so high values
  // (top of chart) get hot colors and low values (bottom) get cool ones.
  const useGradient = color == null;
  const stops = useGradient ? rampGradientStops(lo, hi, threshold) : [];
  const strokeColor = useGradient ? `url(#${gradientId})` : color!;
  // The rolling average: the same colour, nudged toward teal (tealShift).
  const avgStroke = useGradient ? `url(#${avgGradientId})` : tealShift(color!);
  const dotColor = useGradient && hover != null
    ? rampForValue(hover.value, threshold)
    : (color ?? "var(--color-accent)");

  return (
    <div className="relative" style={{ width: "100%" }}>
      <svg
        ref={svgRef}
        viewBox={`0 0 ${width} ${height}`}
        className="sparkline"
        preserveAspectRatio="none"
        onMouseMove={handleMove}
        onMouseLeave={handleLeave}
        onClick={onClick}
        style={{ cursor: onClick ? "pointer" : "default" }}
      >
        <defs>
          {useGradient && (
            /* userSpaceOnUse: gradient is anchored to the SVG viewBox (0..height)
               rather than the polyline's bounding box. The bbox version can
               quietly shrink to whatever Y range the data actually covers,
               which collapses the opacity range to invisibility when most
               samples sit at one end. Anchoring to the viewBox keeps the
               top of the chart at full opacity and the bottom at TROUGH
               opacity REGARDLESS of the line's extent. */
            <linearGradient id={gradientId} gradientUnits="userSpaceOnUse"
              x1={0} y1={0} x2={0} y2={height}>
              {stops.map((s, i) => (
                <stop key={i} offset={s.offset} stopColor={s.color} stopOpacity={s.opacity} />
              ))}
            </linearGradient>
          )}
          {useGradient && (
            <linearGradient id={avgGradientId} gradientUnits="userSpaceOnUse"
              x1={0} y1={0} x2={0} y2={height}>
              {stops.map((s, i) => (
                <stop key={i} offset={s.offset} stopColor={tealShift(s.color)} stopOpacity={s.opacity} />
              ))}
            </linearGradient>
          )}
          {/* CRT phosphor bloom: blur a copy of the curve and merge it
              UNDER the original. The blurred copy inherits the polyline's
              stroke color (gradient included) so the halo is automatically
              theme-aware. stdDeviation tuned small (1.6) so the line itself
              still reads sharply at 1.1px stroke width. */}
          {/* Everything ABOVE the trigger line. Re-drawing the area and the
              curve through this clip is what paints a breach red: the area
              polygon runs from the curve down to the baseline, so clipping it
              to this band leaves exactly the region BETWEEN the curve and the
              dotted line, and only where the signal actually exceeded it. No
              per-segment geometry, no interpolating crossing points -- the
              clip does it, so it stays correct for any shape of curve. */}
          <clipPath id={breachClipId}>
            <rect x={0} y={0} width={width} height={Math.max(0, thresholdY ?? 0)} />
          </clipPath>
          {/* Soft glow for the rolling average only (its own colour). */}
          <filter id={avgGlowId} x="-15%" y="-15%" width="130%" height="130%">
            <feGaussianBlur in="SourceGraphic" stdDeviation={AVG_GLOW_STD} result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
          <filter id={bloomId} x="-15%" y="-15%" width="130%" height="130%">
            <feGaussianBlur in="SourceGraphic" stdDeviation="1.6" result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>
        {/* Area fill under the signal — gives the curve visual mass so it
            can't be confused with the trigger line, and stays legible even
            when the values sit low in the frame. */}
        <polygon
          points={areaPoints}
          fill={useGradient ? `url(#${gradientId})` : color!}
          fillOpacity={0.16}
          stroke="none"
        />
        {/* Breach fill: the area between the curve and the trigger line,
            wherever the signal is over it. Deliberately much stronger than
            the 0.16 base fill -- the whole point is that a breach is visible
            at a glance from across the room, without reading an axis. Only
            drawn when the line is at its true position; when it is parked at
            the top of the frame it is not a real comparison to shade. */}
        {thresholdY != null && !thresholdParked && (
          <polygon
            points={areaPoints}
            fill={thresholdColor}
            fillOpacity={0.38}
            stroke="none"
            clipPath={`url(#${breachClipId})`}
          />
        )}
        {thresholdY != null && (
          <line
            x1={0}
            x2={width}
            y1={thresholdY}
            y2={thresholdY}
            stroke={thresholdColor}
            strokeWidth={1}
            strokeDasharray="3 3"
            opacity={thresholdParked ? 0.3 : 0.6}
          />
        )}
        <polyline
          points={polyPoints}
          fill="none"
          stroke={strokeColor}
          strokeWidth={TILE_STROKE_PX}
          vectorEffect="non-scaling-stroke"
          strokeLinejoin="round"
          strokeLinecap="round"
          filter={`url(#${bloomId})`}
        />
        {/* The same curve again, red, clipped to the over-threshold band, so
            the breaching SEGMENTS change colour rather than the whole line.
            Slightly heavier than the base stroke so it reads through the
            bloom halo underneath it. */}
        {thresholdY != null && !thresholdParked && (
          <polyline
            points={polyPoints}
            fill="none"
            stroke={thresholdColor}
            strokeWidth={TILE_STROKE_PX * 1.4}
            vectorEffect="non-scaling-stroke"
            strokeLinejoin="round"
            strokeLinecap="round"
            clipPath={`url(#${breachClipId})`}
          />
        )}
        {/* Rolling average, drawn LAST (on top of the curve and the breach
            overlay): follows the curve in the series' colour nudged toward
            teal (its own gradient, so it still colours by height), faint
            and a little thinner than the curve. */}
        {rollPoints != null && (
          <polyline
            data-testid="rolling-avg"
            points={rollPoints}
            fill="none"
            style={{ stroke: avgStroke }}
            strokeWidth={TILE_STROKE_PX * MEAN_LINE_WIDTH_RATIO}
            vectorEffect="non-scaling-stroke"
            strokeOpacity={MEAN_LINE_OPACITY}
            strokeLinejoin="round"
            filter={`url(#${avgGlowId})`}
          />
        )}
        {hoverX != null && (
          <>
            <line
              x1={hoverX}
              x2={hoverX}
              y1={0}
              y2={height}
              stroke="var(--color-text-tertiary)"
              strokeWidth={0.5}
              opacity={0.6}
            />
            <circle
              cx={hoverX}
              cy={hoverY!}
              r={2.5}
              fill={dotColor}
              stroke="var(--color-bg)"
              strokeWidth={1}
            />
          </>
        )}
      </svg>
      {hover != null && (
        <SparklineTooltip
          x={hoverX! / width}
          real={hover.value}
          avg={roll.length === points.length ? roll[hoverIdx!].value : undefined}
          ts={hover.ts}
          formatValue={formatValue}
        />
      )}
    </div>
  );
}

/** Hover: the raw value and the rolling average there (user 2026-12-01),
    plus the sample's date and time in small print (user 2026-12-17). */
function SparklineTooltip({
  x,
  real,
  avg,
  ts,
  formatValue,
}: {
  x: number; // 0..1 fraction across the sparkline
  real: number;
  avg?: number;
  ts: number;
  formatValue?: (v: number) => string;
}) {
  // Anchor toward whichever side of the sparkline the cursor's NOT on so
  // the tooltip never extends off-screen.
  const onLeftHalf = x < 0.5;
  const fmt = formatValue ?? ((v) => v.toFixed(2));
  return (
    <div
      data-testid="hover-tooltip"
      className="absolute -top-1 pointer-events-none text-[11px] leading-tight px-2 py-1 rounded
                 border border-[var(--color-border-strong)] bg-[var(--color-surface-raised)]
                 text-[var(--color-text-primary)] whitespace-nowrap shadow tabular-nums"
      style={{
        left: onLeftHalf ? `${x * 100}%` : undefined,
        right: onLeftHalf ? undefined : `${(1 - x) * 100}%`,
        transform: "translateY(-100%)",
        zIndex: 5,
      }}
    >
      <div>real <span className="font-semibold">{fmt(real)}</span></div>
      {avg != null && (
        <div className="text-[var(--color-text-secondary)]">avg <span className="font-semibold">{fmt(avg)}</span></div>
      )}
      {/* Flat-values callers index by position; 3 is not "Jan 1 1970". */}
      {ts > 1e9 && (
        <div className="text-[9px] text-[var(--color-text-tertiary)]">{formatDateTimeShort(ts)}</div>
      )}
    </div>
  );
}
