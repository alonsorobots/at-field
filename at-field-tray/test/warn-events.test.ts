import { describe, expect, it } from "vitest";
import type { AuditEvent, MemWatchSnapshot } from "../src/lib/api";
import { eventClipboardText, groupEvents, silencedBy, triage } from "../src/screens/EventsScreen";

// Shapes copied from Chronos's events.jsonl (2026-12-02, service 0.4.38).
const GB = 1024 ** 3;
const T0 = 1796246717.9592988;
const snooze = {
  by: "snooze", until: 1796366650.3381534, set_by: "session febb72cc",
  set_at: 1796222650.3381534, rule: "process-rss-cap",
};
const rssWarn = (over: Partial<AuditEvent> = {}): AuditEvent => ({
  type: "kill_report", rule: "process-rss-cap", signal: "process.rss_bytes", script: null,
  offender_pid: 40128, kill_root: null, killed: [], succeeded: false,
  skipped_reason: 'warn only (kill.max_process_rss_action = "warn")',
  ancestors: [[21180, "python.exe"]],
  owners: [{ kind: "claude_session", id: "febb72cc", share: null, pids: 1, notified: true }],
  ts: T0, ts_iso: "2026-12-02T13:25:17-0800",
  ...over,
});
const snoozedWarn = (ts = T0) =>
  rssWarn({ ts, owners: [{ kind: "claude_session", id: "febb72cc", pids: 1, notified: false, suppressed: snooze }] });
// /memwatch for that pid: one reading a minute; 32.17 GB at the event.
const mem: MemWatchSnapshot = {
  sample_every_s: 60,
  procs: [{
    pid: 40128, name: "python.exe", rule: "process-rss-cap", signal: "process.rss_bytes",
    threshold: 32 * GB, watched: true,
    points: [[T0 - 59.5, 30 * GB, null], [T0 + 0.04, 34538381312, 34158997504], [T0 + 60, 31 * GB, null]],
  }],
};
const realKill: AuditEvent = {
  type: "kill_report", rule: "cpu-pkg-hot", signal: "system.cpu_package_temp_c", script: "train.py",
  offender_pid: 5, kill_root: { pid: 5, name: "python.exe", script: "train.py", cmdline: [] },
  killed: [{ pid: 5, name: "python.exe", cmdline: [] }], succeeded: true, skipped_reason: null,
  ts: T0 + 10, ts_iso: "",
};
const realFailure: AuditEvent = {
  type: "kill_report", rule: "ram-high", signal: "system.ram_used_percent", offender_pid: 9,
  kill_root: null, killed: [], succeeded: false,
  skipped_reason: "all candidates filtered by never_kill_names", ts: T0 + 20, ts_iso: "",
};
const hhmm = (t: number) =>
  new Date(t * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
// "since" carries the date when the run began on an earlier day than its newest event
const sinceText = (t: number, ref: number) =>
  new Date(t * 1000).toDateString() === new Date(ref * 1000).toDateString()
    ? hhmm(t)
    : `${new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" })} ${hhmm(t)}`;

describe("warn-only memory report is a WARNING, not a kill", () => {
  it("names the process, its size and the line, and says nothing was killed", () => {
    const t = triage(rssWarn(), mem);
    expect(t.severity).toBe("warning");
    expect(t.headline).toBe(
      "Memory warning: python.exe at ~32.2 GB, over the 32 GB per-process line — nothing killed",
    );
    expect(`${t.tag} ${t.headline} ${t.detail}`).not.toMatch(/kill\?|kill skipped/i);
    expect(t.tag).not.toMatch(/kill/i);
  });
  it("without memwatch it still reads as a warning, naming the pid", () => {
    const t = triage(rssWarn(), null);
    expect(t.severity).toBe("warning");
    expect(t.headline).toBe("Memory warning: pid 40128 over the per-process memory line — nothing killed");
  });
  it("prefers the event's own reading when a newer service records one", () => {
    const t = triage(rssWarn({ offender_name: "train.exe", latest_value: 40 * GB, threshold: 32 * GB }), null);
    expect(t.headline).toBe("Memory warning: train.exe at 40.0 GB, over the 32 GB per-process line — nothing killed");
  });
  it("a reading far from the event's time is not used", () => {
    const far: MemWatchSnapshot = { ...mem, procs: [{ ...mem.procs[0], points: [[T0 - 3600, 50 * GB, null]] }] };
    expect(triage(rssWarn(), far).headline).toBe(
      "Memory warning: python.exe over the 32 GB per-process line — nothing killed",
    );
  });
  it("a stale reading under the line is not shown (the rule saw it over the line)", () => {
    const under: MemWatchSnapshot = { ...mem, procs: [{ ...mem.procs[0], points: [[T0 - 11, 31.9 * GB, null]] }] };
    expect(triage(rssWarn(), under).headline).toBe(
      "Memory warning: python.exe over the 32 GB per-process line — nothing killed",
    );
  });
  it("uses the peak reading within 90 s, not just the nearest (RSS hovers around the line)", () => {
    const hover: MemWatchSnapshot = { ...mem, procs: [{ ...mem.procs[0],
      points: [[T0 - 49, 32.3 * GB, null], [T0 + 11, 31.9 * GB, null], [T0 + 200, 40 * GB, null]] }] };
    expect(triage(rssWarn(), hover).headline).toBe(
      "Memory warning: python.exe at ~32.3 GB, over the 32 GB per-process line — nothing killed",
    );
  });
  it("a log-only rule's report is a warning too, not a skipped kill", () => {
    const t = triage({ ...realFailure, offender_pid: null, skipped_reason: "action.kind == 'log'" }, null);
    expect(t.severity).toBe("warning");
    expect(`${t.tag} ${t.headline}`).not.toMatch(/kill\?|kill skipped/i);
    expect(t.headline).toMatch(/nothing killed/);
  });
});

describe("snoozed: every owner silenced at the event's time", () => {
  it("is detected, with who/until", () => {
    expect(silencedBy(snoozedWarn())).toEqual({ by: "snooze", until: snooze.until });
  });
  it("is not when the snooze had expired by then, or one owner was still told", () => {
    expect(silencedBy(snoozedWarn(snooze.until + 5))).toBeNull();
    expect(silencedBy(rssWarn())).toBeNull();
    const mixed = snoozedWarn();
    (mixed.owners as unknown[]).push({ kind: "claude_session", id: "other", notified: true });
    expect(silencedBy(mixed)).toBeNull();
    expect(silencedBy(rssWarn({ owners: [] }))).toBeNull();
  });
  it("an unattributed share (nobody to tell) does not keep it loud", () => {
    const e = snoozedWarn();
    (e.owners as unknown[]).push({ kind: "unattributed", id: "-", notified: false });
    expect(silencedBy(e)?.by).toBe("snooze");
  });
  it("a mute with no end counts", () => {
    const e = rssWarn({ owners: [{ kind: "job", id: "j", notified: false, suppressed: { by: "mute", until: null } }] });
    expect(silencedBy(e)).toEqual({ by: "mute", until: null });
  });
  it("renders muted and says snoozed", () => {
    const t = triage(snoozedWarn(), mem);
    expect(t.severity).toBe("muted");
    expect(t.detail).toContain(`snoozed until ${hhmm(snooze.until)}`);
  });
});

describe("repeats collapse into one row", () => {
  // newest first, as the screen shows them: 51 snoozed warnings 25 min apart for
  // pid 40128, interleaved with a real kill, a failure and another pid's warnings.
  const warns = Array.from({ length: 51 }, (_, i) => snoozedWarn(T0 - i * 1500));
  const other = [rssWarn({ offender_pid: 28716, ts: T0 - 700 }), rssWarn({ offender_pid: 28716, ts: T0 - 2200 })];
  const live = rssWarn({ ts: T0 - 51 * 1500 }); // before the snooze: same pid, NOT snoozed
  const list = [realFailure, realKill, ...warns.slice(0, 1), other[0], ...warns.slice(1, 2), other[1], ...warns.slice(2), live];

  const groups = groupEvents(list);
  it("one row per (rule, pid, silenced), placed at its newest event", () => {
    expect(groups.map((g) => [g.event.offender_pid, g.count])).toEqual([
      [9, 1], [5, 1], [40128, 51], [28716, 2], [40128, 1],
    ]);
    const g = groups[2];
    expect(g.event.ts).toBe(T0);
    expect(g.firstTs).toBe(T0 - 50 * 1500);
    expect(g.lastTs).toBe(T0);
  });
  it("a collapsed row says how many, since when, and that it is snoozed", () => {
    const t = triage(groups[2].event, mem, groups[2]);
    expect(t.severity).toBe("muted");
    expect(t.detail.startsWith(`×51 since ${sinceText(T0 - 50 * 1500, T0)} · snoozed`)).toBe(true);
  });
  it("a run that started on an earlier day says which day", () => {
    const g = groupEvents([snoozedWarn(T0), snoozedWarn(T0 - 86400)])[0];
    const day = new Date((T0 - 86400) * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
    expect(triage(g.event, mem, g).detail.startsWith(`×2 since ${day} ${hhmm(T0 - 86400)}`)).toBe(true);
  });
  it("real kills and failures are never collapsed and keep their prominence", () => {
    const kills = groupEvents([realKill, { ...realKill, ts: T0 }, realFailure, { ...realFailure, ts: T0 }]);
    expect(kills).toHaveLength(4);
    expect(triage(realKill, null)).toMatchObject({ severity: "critical", tag: "KILL", headline: "Killed train.py" });
    expect(triage(realFailure, null)).toMatchObject({ severity: "warning", tag: "KILL?", headline: "Kill skipped" });
  });
});

describe("right-click copy", () => {
  it("copies the readable summary and the FULL raw event", () => {
    const e = snoozedWarn();
    const t = eventClipboardText(e, mem);
    expect(t.startsWith("[MEM] Memory warning: python.exe at ~32.2 GB")).toBe(true);
    expect(t).toContain(JSON.stringify(e, null, 2));
  });
  it("a collapsed row's copy carries the count and its newest event", () => {
    const g = groupEvents([snoozedWarn(T0), snoozedWarn(T0 - 1500)])[0];
    const t = eventClipboardText(g.event, mem, g);
    expect(t).toContain("×2 since");
    expect(t).toContain(JSON.stringify(g.event, null, 2));
  });
});
