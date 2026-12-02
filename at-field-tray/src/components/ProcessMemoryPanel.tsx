import { useEffect, useState } from "react";
import { api, type MemWatchProc } from "../lib/api";
import {
  MEAN_LINE_OPACITY,
  MEAN_LINE_WIDTH_RATIO,
  formatBytes,
  formatTimeOfDay,
  rollingAverage,
  rollingLabel,
  tealShift,
  AVG_GLOW_STD,
} from "../lib/format";

/**
 * Per-process memory trend, opened from a memory warning in the Events view.
 *
 * Data: GET /memwatch?pid=N -- the service's own bounded history of each
 * process a memory rule named (src/atfield/memwatch.py: one reading a
 * minute, <= 6 h, <= 16 processes). RSS (working set) and private bytes,
 * with the per-process cap as the trigger line when the rule was the
 * process-rss-cap (a RAM / commit rule's threshold is a percent of the
 * machine, not this process's bytes, so it is not drawn).
 *
 * An in-app overlay, never an OS window.
 */
export default function ProcessMemoryPanel({
  pid,
  name,
  onClose,
}: {
  pid: number;
  name: string | null;
  onClose: () => void;
}) {
  const [proc, setProc] = useState<MemWatchProc | null | undefined>(undefined);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api
        .memwatch(pid)
        .then((s) => {
          if (!alive) return;
          setProc(s.procs.find((p) => p.pid === pid) ?? null);
          setErr(null);
        })
        .catch((e: Error) => alive && setErr(e.message));
    load();
    const id = window.setInterval(load, 15_000);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => {
      alive = false;
      window.clearInterval(id);
      window.removeEventListener("keydown", onKey);
    };
  }, [pid, onClose]);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-6"
      onClick={onClose}
      data-testid="process-memory-panel"
    >
      <div
        className="w-full max-w-3xl rounded-lg border border-[var(--color-border-strong)] bg-[var(--color-surface-raised)] p-4"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-baseline gap-3 mb-2">
          <div className="text-sm font-semibold text-[var(--color-text-primary)]">
            {proc?.name ?? name ?? "process"} <span className="font-mono text-[var(--color-text-tertiary)]">pid {pid}</span>
          </div>
          {proc && (
            <div className="text-[11px] text-[var(--color-text-tertiary)]">
              {proc.rule ?? ""} {proc.watched ? "· sampled every minute" : "· no longer running / no longer watched"}
            </div>
          )}
          <div className="flex-1" />
          <button
            type="button"
            className="text-xs text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)]"
            onClick={onClose}
          >
            Close
          </button>
        </div>
        {err && <div className="text-xs text-[var(--color-danger)]">Could not read /memwatch: {err}</div>}
        {proc === undefined && !err && <div className="text-xs text-[var(--color-text-secondary)]">Loading…</div>}
        {proc === null && (
          <div className="text-xs text-[var(--color-text-secondary)] leading-relaxed">
            AT-Field has no memory history for pid {pid}. It records one from the moment a memory
            rule names the process (service 0.4.38+), keeps at most 6 h, and forgets it after the
            service restarts.
          </div>
        )}
        {proc && <ProcessMemoryChart proc={proc} />}
      </div>
    </div>
  );
}

const RSS_COLOR = "var(--color-detail)";
const PRIVATE_COLOR = "var(--color-accent)";

export function ProcessMemoryChart({ proc }: { proc: MemWatchProc }) {
  const width = 900;
  const height = 300;
  const padL = 64;
  const padR = 16;
  const padT = 12;
  const padB = 26;
  const innerW = width - padL - padR;
  const innerH = height - padT - padB;

  const rss = proc.points.filter((p) => p[1] != null).map((p) => [p[0], p[1] as number] as const);
  const priv = proc.points.filter((p) => p[2] != null).map((p) => [p[0], p[2] as number] as const);
  if (rss.length === 0) {
    return <div className="text-xs text-[var(--color-text-secondary)]">No readings yet (one a minute).</div>;
  }
  const threshold = proc.signal === "process.rss_bytes" ? proc.threshold : null;

  const ts = proc.points.map((p) => p[0]);
  const tLo = Math.min(...ts);
  const tHi = Math.max(...ts);
  const tRange = Math.max(60, tHi - tLo);
  const vals = [...rss, ...priv].map(([, v]) => v);
  if (threshold != null) vals.push(threshold);
  let lo = 0; // memory: anchor at zero so growth reads honestly
  let hi = Math.max(...vals);
  if (hi - lo < 1) hi = lo + 1;
  hi *= 1.08;
  const xFor = (t: number) => padL + ((t - tLo) / tRange) * innerW;
  const yFor = (v: number) => padT + (1 - (v - lo) / (hi - lo)) * innerH;
  const poly = (s: ReadonlyArray<readonly [number, number]>) =>
    s.map(([t, v]) => `${xFor(t).toFixed(1)},${yFor(v).toFixed(1)}`).join(" ");
  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => lo + f * (hi - lo));
  const series = [
    { label: "RSS (working set)", pts: rss, color: RSS_COLOR },
    { label: "Private bytes", pts: priv, color: PRIVATE_COLOR },
  ].filter((s) => s.pts.length > 0);
  const strokeW = 1.6;
  const last = rss[rss.length - 1][1];

  return (
    <div>
      <div className="flex gap-4 text-[11px] mb-1 text-[var(--color-text-secondary)]">
        {series.map((s) => (
          <span key={s.label} className="flex items-center gap-1.5">
            <span style={{ background: s.color, width: 10, height: 2, display: "inline-block" }} />
            {s.label}: <span className="font-mono">{formatBytes(s.pts[s.pts.length - 1][1])}</span>
          </span>
        ))}
        {threshold != null && (
          <span style={{ color: "var(--color-danger)" }}>
            cap {formatBytes(threshold)} {last > threshold ? "· over" : ""}
          </span>
        )}
        <span className="text-[var(--color-text-tertiary)]" title="Readings are a minute apart, so the rolling window is 3 readings">
          faint = {rollingLabel(rollingAverage(rss)[rss.length - 1]?.windowS ?? 60)}
        </span>
      </div>
      <svg viewBox={`0 0 ${width} ${height}`} className="w-full" data-testid="process-memory-chart">
        <defs>
          <filter id="pm-avg-glow" x="-10%" y="-10%" width="120%" height="120%">
            <feGaussianBlur in="SourceGraphic" stdDeviation={AVG_GLOW_STD} result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>
        {yTicks.map((v, i) => (
          <g key={i}>
            <line x1={padL} x2={width - padR} y1={yFor(v)} y2={yFor(v)} stroke="var(--color-border)" strokeWidth={0.5} />
            <text x={padL - 6} y={yFor(v) + 3} textAnchor="end" fontSize="10" fill="var(--color-text-tertiary)">
              {formatBytes(v)}
            </text>
          </g>
        ))}
        {[0, 0.5, 1].map((f, i) => (
          <text
            key={i}
            x={padL + f * innerW}
            y={height - 8}
            textAnchor={i === 0 ? "start" : i === 2 ? "end" : "middle"}
            fontSize="10"
            fill="var(--color-text-tertiary)"
          >
            {formatTimeOfDay(tLo + f * tRange)}
          </text>
        ))}
        {threshold != null && (
          <line
            x1={padL}
            x2={width - padR}
            y1={yFor(threshold)}
            y2={yFor(threshold)}
            stroke="var(--color-danger)"
            strokeWidth={1}
            strokeDasharray="4 4"
            opacity={0.75}
          />
        )}
        {/* Data lines first, then every rolling average ON TOP of them. */}
        {series.map((s) =>
          s.pts.length > 1 ? (
            <polyline key={s.label} points={poly(s.pts)} fill="none" stroke={s.color} strokeWidth={strokeW} strokeLinejoin="round" />
          ) : (
            <circle key={s.label} cx={xFor(s.pts[0][0])} cy={yFor(s.pts[0][1])} r={3} fill={s.color} />
          ),
        )}
        {series.map((s) => {
          const roll = rollingAverage(s.pts);
          return roll.length > 1 ? (
            <polyline
              key={`avg-${s.label}`}
              data-testid="rolling-avg"
              points={roll.map((r) => `${xFor(r.ts).toFixed(1)},${yFor(r.value).toFixed(1)}`).join(" ")}
              fill="none"
              style={{ stroke: tealShift(s.color) }}
              strokeWidth={strokeW * MEAN_LINE_WIDTH_RATIO}
              strokeOpacity={MEAN_LINE_OPACITY}
              strokeLinejoin="round"
              filter="url(#pm-avg-glow)"
            />
          ) : null;
        })}
      </svg>
    </div>
  );
}
