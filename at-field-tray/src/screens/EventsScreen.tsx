import { useCallback, useEffect, useRef, useState } from "react";
import ProcessMemoryPanel from "../components/ProcessMemoryPanel";
import { api } from "../lib/api";
import type { AuditEvent, MemWatchSnapshot } from "../lib/api";
import { extractScriptName, formatTimeAgo, formatTimeOfDay, signalDisplayName } from "../lib/format";
import { usePolling } from "../lib/hooks";
import { getPollIntervalMs } from "../lib/preferences";

interface Props {
  /** Bumped by the global refresh button so the screen re-fetches. */
  refreshGen?: number;
}

/**
 * Recent events stream from the audit log, designed for triage.
 *
 * The scan order is: severity first (a kill jumps out in red), then
 * "what + which process" (the bold headline), then "when" (relative time
 * up front, wall-clock under it). Everything else is demoted to a muted
 * info row so the eye skips it. Click any row to expand the raw JSON --
 * the goal is "answer 'did something get killed, when, and what?' at a
 * glance, drill in only when you want the gory detail".
 */
export default function EventsScreen({ refreshGen }: Props) {
  // Events refresh at half the dashboard's general poll rate (audit lines
  // append on the order of seconds, not milliseconds, so polling them as
  // fast as live signals is wasteful). Floor at 1 s so users who picked
  // 250 ms for sparkline freshness don't hammer this endpoint too hard.
  const baseMs = getPollIntervalMs();
  const eventsPollMs = Math.max(1000, baseMs * 2);
  const { data, reachable, refresh } = usePolling(() => api.events({ limit: 200 }), eventsPollMs);
  // Names + sizes for warn-only memory reports (the audit line carries only the
  // pid): one /memwatch call, refreshed slowly. Missing -> the row names the pid.
  const { data: mem } = usePolling(() => api.memwatch(), 60_000);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  // Right-click copies an event (see copyEvent); this is the little
  // confirmation that pops up for it.
  const [copied, setCopied] = useState<{ text: string; ok: boolean } | null>(null);
  const copiedTimer = useRef<number | null>(null);
  const [memProc, setMemProc] = useState<{ pid: number; name: string | null } | null>(null);
  const closeMem = useCallback(() => setMemProc(null), []);
  const onCopy = async (g: EventGroup) => {
    const ok = await copyText(eventClipboardText(g.event, mem, g));
    const { tag } = triage(g.event, mem, g);
    setCopied({ ok, text: ok ? `Copied to clipboard (${tag})` : "Copy failed" });
    if (copiedTimer.current != null) window.clearTimeout(copiedTimer.current);
    copiedTimer.current = window.setTimeout(() => setCopied(null), 1600);
  };

  useEffect(() => {
    if (refreshGen != null && refreshGen > 0) refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshGen]);

  if (!reachable || !data) {
    return <div className="p-6 text-sm text-[var(--color-text-secondary)]">Loading events…</div>;
  }
  if (data.events.length === 0) {
    return (
      <div className="p-6 text-sm text-[var(--color-text-secondary)]">
        No events yet. The audit log starts populating as soon as the service ticks.
      </div>
    );
  }

  // Newest first (the file is append-only so we reverse the tail); repeats of
  // one warn-only report (same rule + pid) collapse into one row.
  const groups = groupEvents([...data.events].reverse());
  const now = Date.now() / 1000;

  return (
    <div className="overflow-y-auto h-full p-3 space-y-1">
      {copied && (
        <div
          role="status"
          data-testid="copy-toast"
          className="fixed bottom-4 right-4 z-50 px-3 py-1.5 rounded-md text-xs border shadow
                     bg-[var(--color-surface-raised)] border-[var(--color-border-strong)]"
          style={{ color: copied.ok ? "var(--color-text-primary)" : "var(--color-danger)" }}
        >
          {copied.text}
        </div>
      )}
      {memProc && <ProcessMemoryPanel pid={memProc.pid} name={memProc.name} onClose={closeMem} />}
      {groups.map((g, idx) => (
        <EventRow
          key={`${g.event.ts}-${idx}`}
          event={g.event}
          triaged={triage(g.event, mem, g)}
          now={now}
          onCopy={() => onCopy(g)}
          onShowMemory={memoryOffender(g.event) ? () => setMemProc(memoryOffender(g.event)) : undefined}
          expanded={expanded.has(idx)}
          onToggle={() =>
            setExpanded((cur) => {
              const next = new Set(cur);
              if (next.has(idx)) next.delete(idx);
              else next.add(idx);
              return next;
            })
          }
        />
      ))}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────
// Severity triage
// ─────────────────────────────────────────────────────────────────────

/** "muted": a warning nobody is being told about (every owner snoozed / muted). */
type Severity = "critical" | "warning" | "info" | "muted";

const SEVERITY_COLOR: Record<Severity, string> = {
  critical: "var(--color-danger)",
  warning: "var(--color-warning)",
  info: "var(--color-text-tertiary)",
  muted: "var(--color-text-tertiary)",
};

interface Triage {
  severity: Severity;
  /** Short fixed-width category tag shown at the left of every row. */
  tag: string;
  /** Bold one-liner: what happened + (for kills) which process. */
  headline: string;
  /** Muted second line: the "why" / supporting detail. Empty = no line. */
  detail: string;
}

function EventRow({
  event,
  triaged,
  now,
  expanded,
  onToggle,
  onCopy,
  onShowMemory,
}: {
  event: AuditEvent;
  triaged: Triage;
  now: number;
  expanded: boolean;
  onToggle: () => void;
  onCopy: () => void;
  onShowMemory?: () => void;
}) {
  const { severity, tag, headline, detail } = triaged;
  const color = SEVERITY_COLOR[severity];
  const muted = severity === "muted";
  const ts = event.ts as number;

  return (
    <div
      className="rounded-md border border-[var(--color-border)] hover:border-[var(--color-border-strong)]
                 transition cursor-pointer overflow-hidden"
      style={{
        borderLeft: `3px solid ${color}`,
        // Critical events get a faint danger wash so a kill is unmistakable
        // while scrolling; everything else stays on the plain surface.
        background:
          severity === "critical"
            ? "color-mix(in srgb, var(--color-danger) 8%, transparent)"
            : undefined,
        opacity: muted ? 0.6 : undefined,
      }}
      onClick={onToggle}
      // Right-click = copy the whole event (no context menu), any kind.
      onContextMenu={(ev) => {
        ev.preventDefault();
        onCopy();
      }}
      title="Click to expand · right-click to copy"
      data-testid="event-row"
    >
      <div className="flex items-start gap-3 px-3 py-2">
        <span
          className="font-mono text-[10px] font-semibold uppercase tracking-wider w-12 flex-shrink-0 pt-0.5"
          style={{ color }}
        >
          {tag}
        </span>
        <div className="flex-1 min-w-0">
          <div
            className={`text-xs truncate ${severity === "critical" ? "font-semibold" : "font-medium"}`}
            style={{
              color:
                severity === "critical"
                  ? color
                  : muted
                    ? "var(--color-text-secondary)"
                    : "var(--color-text-primary)",
            }}
          >
            {headline}
          </div>
          {detail && (
            <div className="text-[11px] text-[var(--color-text-secondary)] truncate mt-0.5 leading-relaxed">
              {detail}
            </div>
          )}
        </div>
        {onShowMemory && (
          <button
            type="button"
            className="flex-shrink-0 self-center text-[10px] px-2 py-0.5 rounded border
                       border-[var(--color-border-strong)] text-[var(--color-text-secondary)]
                       hover:text-[var(--color-text-primary)] hover:border-[var(--color-accent)]"
            onClick={(ev) => {
              ev.stopPropagation();
              onShowMemory();
            }}
            title="This process's memory over time"
            data-testid="memory-trend-button"
          >
            Memory trend
          </button>
        )}
        <div className="text-right flex-shrink-0 leading-tight">
          <div className="text-[11px] text-[var(--color-text-secondary)]">{formatTimeAgo(ts, now)}</div>
          <div className="text-[10px] text-[var(--color-text-tertiary)] font-mono">{formatTimeOfDay(ts)}</div>
        </div>
      </div>
      {expanded && (
        <pre
          className="px-3 pb-2 pt-1 text-[10px] font-mono text-[var(--color-text-secondary)] whitespace-pre-wrap overflow-x-auto border-t border-[var(--color-border)] mt-1"
          onClick={(e) => e.stopPropagation()}
        >
          {JSON.stringify(event, null, 2)}
        </pre>
      )}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────
// Event → triage mapping
// ─────────────────────────────────────────────────────────────────────

export function triage(e: AuditEvent, mem?: MemWatchSnapshot | null, group?: EventGroup): Triage {
  switch (e.type) {
    case "kill_report":
      return nothingKilledByDesign(e) ? triageWarnOnly(e, mem ?? null, group) : triageKill(e);
    case "action":
      return triageAction(e);
    case "collector_health": {
      const state = String(e.state ?? "");
      const healthy = state === "HEALTHY";
      return {
        severity: healthy ? "info" : "warning",
        tag: healthy ? "INFO" : "WARN",
        headline: `Collector ${e.collector} → ${state.toLowerCase() || "changed"}`,
        detail: e.reason ? String(e.reason) : "",
      };
    }
    case "startup": {
      const sigs = (e.available_signals as string[] | undefined)?.length ?? 0;
      const dis = (e.disabled_rules as unknown[] | undefined)?.length ?? 0;
      return {
        severity: "info",
        tag: "UP",
        headline: `Service started${e.version ? ` (v${e.version})` : ""}`,
        detail: `${sigs} signals active · ${dis} rule${dis === 1 ? "" : "s"} disabled`,
      };
    }
    case "shutdown":
      return {
        severity: "info",
        tag: "DOWN",
        headline: "Service stopped",
        detail: e.reason ? String(e.reason) : "",
      };
    case "pause":
      return e.until
        ? { severity: "info", tag: "PAUSE", headline: `Paused until ${e.until}`, detail: "kill actions suspended" }
        : { severity: "info", tag: "RESUME", headline: "Resumed", detail: "kill actions re-armed" };
    default:
      return { severity: "info", tag: "INFO", headline: e.type, detail: JSON.stringify(e).slice(0, 120) };
  }
}

function triageKill(e: AuditEvent): Triage {
  const killed = (e.killed as Array<{ pid: number; name: string; cmdline?: string[] }> | undefined) ?? [];
  const root = e.kill_root as
    | { pid: number; name: string; script?: string | null; cmdline?: string[] }
    | null
    | undefined;

  if (e.skipped_reason) {
    return {
      severity: "warning",
      tag: "KILL?",
      headline: "Kill skipped",
      detail: String(e.skipped_reason),
    };
  }

  // Prefer the server-provided `script` (canonical, computed at kill time
  // when cmdline is freshest); fall back to client extraction so old log
  // lines still get a friendly headline.
  const script =
    (e.script as string | null | undefined) ?? root?.script ?? extractScriptName(root?.cmdline);
  const what = script ?? root?.name ?? "process";
  const extra = killed.length > 1 ? ` +${killed.length - 1} more` : "";

  const detailBits: string[] = [];
  if (root) detailBits.push(`${root.name} · pid ${root.pid}`);
  detailBits.push(`${killed.length} process${killed.length === 1 ? "" : "es"} terminated`);

  return {
    severity: "critical",
    tag: "KILL",
    headline: `Killed ${what}${extra}`,
    detail: detailBits.join(" · "),
  };
}

// ─────────────────────────────────────────────────────────────────────
// Warn-only reports: a rule that TELLS, never kills
// ─────────────────────────────────────────────────────────────────────
//
// The service writes a kill_report for every firing, including rules that by
// config never kill: process-rss-cap in warn mode ('warn only (...action =
// "warn")') and log-kind rules ("action.kind == 'log'"). killed=[] and
// succeeded=false there are not a failure -- nothing was MEANT to die -- so they
// read as warnings, never as "Kill skipped".

const WARN_ONLY = /^warn only\b/;
const LOG_ONLY = /^action\.kind == 'log'$/;

function nothingKilledByDesign(e: AuditEvent): boolean {
  const killed = e.killed as unknown[] | undefined;
  if (killed && killed.length > 0) return false;
  const why = String(e.skipped_reason ?? "");
  return WARN_ONLY.test(why) || LOG_ONLY.test(why);
}

/** How a (warn-only) event was silenced when it was written: every owner that
    could be told (not the "unattributed" share) carries `suppressed` still in
    force at the event's ts. null = somebody was told / could have been. */
export function silencedBy(e: AuditEvent): { by: string; until: number | null } | null {
  const owners = ((e.owners as Array<Record<string, unknown>> | undefined) ?? []).filter(
    (o) => o && o.kind !== "unattributed",
  );
  if (owners.length === 0) return null;
  let first: { by: string; until: number | null } | null = null;
  for (const o of owners) {
    const s = o.suppressed as { by?: unknown; until?: unknown } | null | undefined;
    if (!s || typeof s !== "object") return null;
    const until = typeof s.until === "number" ? s.until : null;
    if (until != null && typeof e.ts === "number" && until <= e.ts) return null;
    first ??= { by: String(s.by ?? "silenced"), until };
  }
  return first;
}

/** One row of the list: an event, or a run of repeats of one warn-only report. */
export interface EventGroup {
  /** The newest event of the run (what the row shows and right-click copies). */
  event: AuditEvent;
  count: number;
  firstTs: number;
  lastTs: number;
}

/** Collapse repeats of a warn-only report -- same rule, same pid, same
    silenced/loud state -- into one row placed at its newest event. Input and
    output are newest first. Real kills, failures and everything else stay one
    row each. */
export function groupEvents(newestFirst: AuditEvent[]): EventGroup[] {
  const out: EventGroup[] = [];
  const byKey = new Map<string, EventGroup>();
  for (const e of newestFirst) {
    const ts = typeof e.ts === "number" ? e.ts : 0;
    const key =
      e.type === "kill_report" && nothingKilledByDesign(e) && typeof e.offender_pid === "number"
        ? `${e.rule}|${e.offender_pid}|${silencedBy(e)?.by ?? "told"}`
        : null;
    const g = key != null ? byKey.get(key) : undefined;
    if (g) {
      g.count += 1;
      g.firstTs = Math.min(g.firstTs, ts);
      continue;
    }
    const row = { event: e, count: 1, firstTs: ts, lastTs: ts };
    out.push(row);
    if (key != null) byKey.set(key, row);
  }
  return out;
}

const SILENCE_WORD: Record<string, string> = { snooze: "snoozed", mute: "muted" };

function hhmm(t: number): string {
  return new Date(t * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

/** hh:mm, prefixed with the date when `t` is not on the same day as `ref`. */
function since(t: number, ref: number): string {
  const d = new Date(t * 1000);
  return d.toDateString() === new Date(ref * 1000).toDateString()
    ? hhmm(t)
    : `${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })} ${hhmm(t)}`;
}

/** A reading: always one decimal ("32.2 GB"). */
function gb(v: number): string {
  return `${(v / 1024 ** 3).toFixed(1)} GB`;
}

/** A configured line: whole GB stay whole ("32 GB"). */
function gbLine(v: number): string {
  const g = v / 1024 ** 3;
  return Number.isInteger(g) ? `${g} GB` : `${g.toFixed(1)} GB`;
}

/** The offender's name / RSS / cap at the event's time: the event's own fields
    when a service records them, else the peak /memwatch reading within 90 s. */
function memReading(e: AuditEvent, mem: MemWatchSnapshot | null) {
  const pid = e.offender_pid as number | undefined;
  const proc = mem?.procs.find((p) => p.pid === pid);
  let rss: number | null = typeof e.latest_value === "number" ? e.latest_value : null;
  const exact = rss != null;
  if (rss == null && proc && typeof e.ts === "number") {
    // The rule reads RSS at its own moment; /memwatch samples once a minute and
    // RSS hovers around the line, so take the PEAK sample within 90 s (on Chronos
    // 2026-12-02 the nearest sample was under the line for 9 of 15 warnings; the
    // peak within 90 s was over it for all 15).
    for (const [t, v] of proc.points) {
      if (Math.abs(t - e.ts) <= 90 && typeof v === "number" && (rss == null || v > rss)) rss = v;
    }
  }
  const cap = (typeof e.threshold === "number" ? e.threshold : null) ?? proc?.threshold ?? null;
  // The rule saw it OVER the line; a once-a-minute sample under it is just stale
  // ("31.9 GB, over the 32 GB line" reads wrong), so say no number rather than that.
  if (rss != null && cap != null && rss < cap) rss = null;
  return {
    name: (typeof e.offender_name === "string" ? e.offender_name : null) ?? proc?.name ?? null,
    rss,
    /** false: rss is a /memwatch sample near the event, not the rule's own reading. */
    exact,
    cap,
  };
}

function triageWarnOnly(e: AuditEvent, mem: MemWatchSnapshot | null, group?: EventGroup): Triage {
  const silenced = silencedBy(e);
  const pid = e.offender_pid as number | null | undefined;
  let tag = "WARN";
  let headline: string;
  if (e.signal === "process.rss_bytes") {
    tag = "MEM";
    const { name, rss, exact, cap } = memReading(e, mem);
    const who = name ?? (typeof pid === "number" ? `pid ${pid}` : "a process");
    const at = rss != null ? ` at ${exact ? "" : "~"}${gb(rss)},` : "";
    headline =
      cap != null
        ? `Memory warning: ${who}${at} over the ${gbLine(cap)} per-process line — nothing killed`
        : `Memory warning: ${who}${at} over the per-process memory line — nothing killed`;
  } else {
    const sig = e.signal ? signalDisplayName(String(e.signal)) : String(e.rule ?? "rule");
    headline = `${sig} warning — nothing killed (log-only rule)`;
  }
  const bits: string[] = [];
  if (group && group.count > 1) bits.push(`×${group.count} since ${since(group.firstTs, group.lastTs)}`);
  if (silenced) {
    const word = SILENCE_WORD[silenced.by] ?? `silenced (${silenced.by})`;
    bits.push(silenced.until != null ? `${word} until ${hhmm(silenced.until)}` : word);
  }
  if (typeof pid === "number") bits.push(`pid ${pid}`);
  if (e.rule) bits.push(`rule ${e.rule}`);
  return { severity: silenced ? "muted" : "warning", tag, headline, detail: bits.join(" · ") };
}

function triageAction(e: AuditEvent): Triage {
  const kind = String(e.kind ?? "action");
  const kindVerb: Record<string, string> = {
    kill: "kill triggered",
    throttle: "throttled",
    log: "logged",
  };
  const sigLabel = e.signal ? signalDisplayName(String(e.signal)) : (e.rule ? String(e.rule) : "rule");
  const value = e.latest_value as number | undefined;
  const threshold = e.threshold as number | undefined;
  const pct = ((e.fraction_over as number | undefined) ?? 0) * 100;

  const detailBits: string[] = [];
  if (value != null && threshold != null) {
    detailBits.push(`${fmtSignalValue(String(e.signal ?? ""), value)} ≥ ${fmtSignalValue(String(e.signal ?? ""), threshold)}`);
  }
  detailBits.push(`${pct.toFixed(0)}% of window over`);
  if (e.rule) detailBits.push(`rule ${e.rule}`);

  return {
    // A "kill" action verdict is the moment a rule decided to pull the
    // trigger -- it precedes the kill_report and is worth flagging hot.
    severity: kind === "kill" ? "critical" : "warning",
    tag: kind === "kill" ? "TRIP" : "ALERT",
    headline: `${sigLabel} — ${kindVerb[kind] ?? kind}`,
    detail: detailBits.join(" · "),
  };
}

/** Infer a unit from the signal-name suffix and format the value. The
    audit `action` event carries raw numbers without a unit, mirroring
    format.ts's formatThresholdValue (which isn't exported). */
function fmtSignalValue(signal: string, v: number): string {
  if (/_c$/.test(signal)) return `${v.toFixed(0)}°C`;
  if (/_percent$/.test(signal)) return `${v.toFixed(0)}%`;
  if (/_w$/.test(signal)) return `${v.toFixed(0)} W`;
  if (/_volts$/.test(signal)) return `${v.toFixed(2)} V`;
  return v.toFixed(0);
}

// ─────────────────────────────────────────────────────────────────────
// Copy (right-click) and memory-warning helpers
// ─────────────────────────────────────────────────────────────────────

/** What right-click puts on the clipboard: the readable summary, then the
    full raw event, so a paste into a chat or an issue carries everything. */
export function eventClipboardText(e: AuditEvent, mem?: MemWatchSnapshot | null, group?: EventGroup): string {
  const { tag, headline, detail } = triage(e, mem, group);
  const ts = typeof e.ts === "number" ? new Date(e.ts * 1000).toISOString() : "";
  return [`[${tag}] ${headline}`, detail, ts, "", JSON.stringify(e, null, 2)]
    .filter((line, i) => i >= 3 || line !== "")
    .join("\n");
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

/** Same rule as the service's memwatch.is_memory_signal. */
function isMemorySignal(signal: unknown): boolean {
  const s = String(signal ?? "");
  return !s.includes("vram") && ["process.rss", "ram_", "commit", "swap", "pagefile"].some((m) => s.includes(m));
}

/** {pid, name} when this event is a memory rule naming a process (0.4.37+
    puts offender_pid on every kill_report, warn-only ones included). */
export function memoryOffender(e: AuditEvent): { pid: number; name: string | null } | null {
  if (e.type !== "kill_report" || !isMemorySignal(e.signal)) return null;
  const pid = e.offender_pid;
  if (typeof pid !== "number") return null;
  const root = e.kill_root as { pid?: number; name?: string } | null | undefined;
  const name =
    (typeof e.offender_name === "string" ? e.offender_name : null) ??
    (root && root.pid === pid ? root.name ?? null : null);
  return { pid, name };
}
