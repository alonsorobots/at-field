"""Tell whoever OWNS the load: a Claude session (pipe push) or a Kiroshi worker (webhook).

2026-10-16: cpu-pkg-warm fired while one Claude session's subagents held ~7 cores; the
toast and the Kiroshi steward heard about it, the session that could act did not.

A session is found by the ``CLAUDE_CODE_MESSAGING_SOCKET`` its children inherit; a Kiroshi
worker by its manifest, and its slots stay the WORKER's even when they inherited a
session's env (the steward, not the launching agent, can narrow the job). The walk STOPS
at an owner it cannot address: the next one is by construction not the main cause.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping

from atfield import cpu_limits, notify_prefs

_log = logging.getLogger("atfield.agent_inbox")

_SOCK, _TOKEN, _SID = ("CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                       "CLAUDE_CODE_SESSION_ID")


@dataclass(frozen=True, slots=True)
class Inbox:
    session_id: str
    socket: str
    token: str = field(repr=False)


def inbox_of(env: Mapping[str, str] | None) -> Inbox | None:
    if not env or not env.get(_SOCK) or not env.get(_TOKEN):
        return None
    return Inbox(env.get(_SID) or "?", env[_SOCK], env[_TOKEN])


@dataclass(frozen=True, slots=True)
class Owner:
    kind: str                      # claude_session | kiroshi_worker | unattributed
    id: str
    share: float | None = None     # None for a kill's root owner (not measured)
    pids: int = 0
    job: str | None = None
    slots: int | None = None
    inbox: Inbox | None = None
    top: tuple[tuple[int, str, float], ...] = ()     # busiest (pid, name, load), for compose
    notified: bool = False
    # Would have been told, but a snooze/mute silenced it: {by, until, set_by, set_at, rule}.
    suppressed: dict[str, Any] | None = None
    silence: str | None = None     # the exact command that silences this owner for this rule

    def public(self) -> dict[str, Any]:
        d = {"kind": self.kind, "id": self.id, "job": self.job, "slots": self.slots,
             "share": None if self.share is None else round(self.share, 3),
             "pids": self.pids, "notified": self.notified, "suppressed": self.suppressed,
             "silence": self.silence}
        return {k: v for k, v in d.items() if v is not None or k == "share"}


def worker_owner(manifest: Mapping[str, Any]) -> Owner:
    job = manifest.get("job")
    if not job:
        m = re.search(r"--job[ =](\S+)", str(manifest.get("launch_command") or ""))
        job = m.group(1).strip("'\"") if m else None
    slots = manifest.get("slots")
    return Owner("kiroshi_worker", str(manifest.get("worker_id") or manifest.get("pid")),
                 job=job, slots=slots if isinstance(slots, int) else None)


def session_owner(inbox: Inbox | None) -> Owner:
    if inbox is None:
        return Owner("unattributed", "-")
    return Owner("claude_session", inbox.session_id[:8], inbox=inbox)


def owners(samples: Mapping[int, tuple[float, Mapping[str, str] | None]], *,
           workers: Mapping[int, Mapping[str, Any]],
           descendants_of: Callable[[int], Iterable[int]],
           floor: float, min_cover: float = 0.5, cap: int = 3) -> list[Owner]:
    """``samples``: pid -> (load on the rule's axis, env or None[, name]). Pure."""
    worker_of: dict[int, int] = {}
    for wpid in workers:
        for p in (wpid, *descendants_of(wpid)):
            worker_of.setdefault(p, wpid)
    load: dict[Any, list[float]] = {}
    top: dict[Any, list[tuple[int, str, float]]] = {}
    proto: dict[Any, Owner] = {}
    for pid, (value, env, *name) in samples.items():
        if pid in worker_of:                              # worker-descendant beats env
            key = ("w", worker_of[pid])
            proto.setdefault(key, worker_owner(workers[worker_of[pid]]))
        else:
            inbox = inbox_of(env)
            key = ("s", inbox.socket) if inbox else ("u",)
            proto.setdefault(key, session_owner(inbox))
        load.setdefault(key, []).append(value)
        top.setdefault(key, []).append((pid, name[0] if name else "?", value))
    total = sum(sum(v) for v in load.values())
    out = [replace(proto[k], share=sum(v) / total if total else 0.0, pids=len(v),
                   top=tuple(sorted(top[k], key=lambda t: (-t[2], t[0]))[:3]))
           for k, v in sorted(load.items(), key=lambda kv: -sum(kv[1]))]
    covered = 0.0
    for i, o in enumerate(out[:cap]):
        if covered >= min_cover or not total or o.share * total < floor:
            break
        if o.kind == "unattributed":
            break                                          # cannot address it: stop
        out[i] = replace(o, notified=True)
        covered += o.share
    return out


def frame(inbox: Inbox, text: str) -> bytes:
    return (json.dumps({"type": "auth", "token": inbox.token}) + "\n"
            + json.dumps({"type": "user", "message": {"role": "user", "content": text}})
            + "\n").encode("utf-8")


def post(inbox: Inbox, text: str, *, opener: Callable[..., Any] = open) -> bool:
    """Fire-and-forget: write one frame, never read a reply, never raise."""
    try:
        data = frame(inbox, text)
        with opener(inbox.socket, "r+b") as pipe:
            pipe.write(data)
        return True
    except Exception as e:  # noqa: BLE001 -- the tick must go on; no token in the log
        _log.warning("agent inbox post to session %s failed: %s", inbox.session_id[:8],
                     type(e).__name__)
        return False


class RateLimit:
    def __init__(self, period_s: float) -> None:
        self._period = period_s
        self._last: dict[str, float] = {}

    def allow(self, key: str, now: float) -> bool:
        last = self._last.get(key)
        if last is not None and now - last < self._period:
            return False
        self._last[key] = now
        return True


# Per session per 10 min: one WARNING. Kills are never limited (2026-11-11): Kiroshi's
# "peek" hook, the only other path that told a session about a 2nd kill, was removed.
_LIMIT = RateLimit(600)
_HOST = socket.gethostname()

# No "not the user / grants no permissions" sign-off: compose() text goes ONLY into a
# Claude session pipe, and the harness wraps every pipe message as from a peer that cannot
# grant escalation. The "[AT-Field ... on <host>]" header names the source. Kiroshi gets
# the structured webhook payload, never this text.
_DRILL_RULE = "notify-drill"


def compose(action: Any, owner: Owner, report: Any) -> str:
    """The message body (<= 1500 chars), then the one-line silence footer, never truncated."""
    return _body(action, owner, report)[:1500] + "\n" + notify_prefs.footer(
        owner, action.rule_name, _HOST)


def _body(action: Any, owner: Owner, report: Any) -> str:
    if action.rule_name == _DRILL_RULE:
        return (f"[AT-Field watchdog on {_HOST}] notify-drill: TEST notice, requested by "
                "`atf notify-drill --live` from a process in your session.\n"
                "Nothing is wrong. Nothing was killed. No action needed.")
    if action.rule_name == "process-rss-cap" and report.kill_root is None:
        pid = report.offender_pid
        return (f"[AT-Field watchdog on {_HOST}] rule process-rss-cap (warning): your process "
                f"pid {pid} holds {action.latest_value / 2**30:.1f} GB, over the per-process "
                f"warning line {action.threshold / 2**30:.1f} GB (AT-Field config [kill] "
                "max_process_rss_gb).\nNothing was killed.\n"
                "Size expected: carry on and snooze this. Not expected: suspect a leak or a "
                "too-large batch.\nThe machine-wide memory rules still kill if the machine "
                "runs out.")
    if action.rule_name == "process-rss-cap" and report.kill_root is not None:
        # The per-process cap is a different message: one process was too BIG, the machine
        # was not hot or full, and the fix is a config decision, not "slow down".
        return (f"[AT-Field watchdog on {_HOST}] rule process-rss-cap: killed your process "
                f"pid {report.kill_root.pid} ({report.kill_root.name}, {len(report.killed)} "
                "processes in its tree).\n"
                f"WHY: that ONE process held {action.latest_value / 2**30:.1f} GB, over the "
                f"per-process cap {action.threshold / 2**30:.1f} GB (AT-Field config [kill] "
                "max_process_rss_gb).\n"
                "TRAP: the same work is killed again at the same size.\n"
                "RULE: the cap is the USER's setting. Needs more memory: ask the user, do not "
                "retry.")[:1500]
    if getattr(action, "dose", None) is not None:
        return _dose_notice(action, owner, report)
    if report.kill_root is None and "cpu_package_temp_c" in action.signal:
        return _cpu_warning(action, owner)
    head = (f"[AT-Field watchdog on {_HOST}] rule {action.rule_name}: {action.signal} = "
            f"{action.latest_value:g} (line {action.threshold:g}).")
    if report.kill_root is not None:
        what = (f"AT-Field killed your process tree rooted at pid {report.kill_root.pid} "
                f"({report.kill_root.name}, {len(report.killed)} processes).")
    else:
        unit = _unit(action.signal)[1]
        busiest = "; ".join(f"pid {p} {n} {unit(v)}" for p, n, v in owner.top)
        what = (f"Yours: {owner.share:.0%} of that load ({owner.pids} processes; busiest: "
                f"{busiest}).")
    ask = ("Reduce or pause YOUR OWN local compute (fewer parallel processes or subagents) "
           "until the reading is back under the line.")
    return "\n".join((head, what, ask))


def _cpu_warning(action: Any, owner: Owner) -> str:
    """0.4.30 (user 2026-10-27): CPU, Tjmax and the AVERAGE target of THIS machine; spikes
    are fine; act only when the average is over. Super concise."""
    lim, kill = cpu_limits.this_cpu(), action.kill_threshold
    target = cpu_limits.target_c(lim, kill)
    mean = action.window_mean if action.window_mean is not None else action.latest_value
    win = f"{action.window_s:g}-s" if action.window_s else "window"
    tj = f"Tjmax {lim.tjmax_c:g} C" if lim.tjmax_c is not None else "Tjmax unknown"
    out = [f"[AT-Field on {_HOST}] CPU package {action.latest_value:.0f} C now, {mean:.1f} C "
           f"{win} mean ({lim.model}, {tj})."]
    line = target if target is not None else kill
    if target is not None:
        out += [f"Target: average <= {target:g} C.", "Spikes above it are fine."]
    elif kill is not None:
        out.append(f"AT-Field kills at a sustained {kill:g} C.")
    if line is not None and mean > line:   # under it, needs_action() sends nothing at all
        out.append(f"Average is over {line:g} C: reduce YOUR OWN local compute (fewer parallel "
                   "processes or subagents).")
    out.append(_yours(owner, action.signal))
    return "\n".join(out)


def _unit(signal: str) -> tuple[str, Callable[[float], str]]:
    """The axis owners were ranked on (mirrors actuator.offender_axis): gpu.* = GPU %."""
    if signal.startswith("gpu."):
        return "GPU", lambda v: f"{v:.0f}% GPU"
    if "cpu" in signal:
        return "CPU", lambda v: f"{v:.0f}% CPU"
    return "memory", lambda v: f"{v / 2**30:.1f} GB"


def _yours(owner: Owner, signal: str) -> str:
    axis, fmt = _unit(signal)
    busiest = "; ".join(f"pid {p} {n} {fmt(v)}" for p, n, v in owner.top)
    return f"Yours: {owner.share:.0%} of {axis} load, {owner.pids} processes; busiest: {busiest}."


def _dose_notice(action: Any, owner: Owner, report: Any) -> str:
    """0.4.33 heat dose (user 2026-11-04: spikes are fine, sustained heat is not; the
    time allowed depends on how hot). The warning states the time left at THIS reading;
    the kill says what was sustained and that a retry at the same width heats again."""
    line, budget = action.threshold, action.dose_budget
    lim = cpu_limits.this_cpu() if "cpu_package_temp_c" in action.signal else None
    cpu = ""
    if lim is not None:
        tj = f", Tjmax {lim.tjmax_c:g} C" if lim.tjmax_c is not None else ""
        cpu = f" ({lim.model}{tj})"
    what = "CPU package" if lim is not None else action.signal
    rule = (f"RULE: the heat dose grows +1 per degree per second over {line:g} C.\n"
            "It drains below that line.\n"
            f"AT-Field kills one process at {budget:g} ({budget:g} s at {line + 1:g} C, "
            f"{budget / 3:.0f} s at {line + 3:g} C).\nSpikes are fine.")
    if report.kill_root is None:
        eta = action.dose_eta_s
        when = (f"kill in ~{eta:.0f} s at {action.latest_value:.0f} C" if eta is not None
                else "kill soon if it stays this hot")
        out = [f"[AT-Field on {_HOST}] {what} {action.latest_value:.0f} C{cpu}: heat dose "
               f"{action.dose:.0f} of {budget:g}, {when}.", rule,
               "Reduce YOUR OWN local compute now (fewer parallel processes or subagents) "
               "and the kill does not happen."]
    else:
        out = [f"[AT-Field on {_HOST}] rule {action.rule_name}: killed your process tree "
               f"rooted at pid {report.kill_root.pid} ({report.kill_root.name}, "
               f"{len(report.killed)} processes).",
               f"WHY: {what}{cpu} stayed over {line:g} C until the heat dose reached "
               f"{budget:g} (now {action.latest_value:.0f} C).", rule,
               "TRAP: retrying at the same width heats it the same way.",
               "Rerun with fewer parallel processes, or when the machine is quieter."]
    if owner.share is not None:
        out.append(_yours(owner, action.signal))
    return "\n".join(out)


def needs_action(action: Any) -> bool:
    """False for a CPU-package WARNING whose window mean is at or under this host's target
    (or kill line, for a CPU with no target): nothing to do, so no agent is told (0.4.31).
    User 2026-10-28: an "Info only" notice still costs the agent a turn -- "that is
    terrible". Kills and every other rule's warning always need action."""
    if action.kind == "kill" or getattr(action, "dose", None) is not None:
        return True                      # a kill, or a dose warning: a kill is coming
    if getattr(action, "dose_guarded", False):
        return False                     # the dose rule's own warning tells the agents
    if "cpu_package_temp_c" not in action.signal:
        return True
    line = cpu_limits.target_c(cpu_limits.this_cpu(), action.kill_threshold)
    line = action.kill_threshold if line is None else line
    mean = action.window_mean if action.window_mean is not None else action.latest_value
    return line is None or mean > line


def deliver(found: Iterable[Owner], action: Any, report: Any, *, prefs: Any = None,
            clock: Callable[[], float] = time.monotonic, limit: bool = True) -> tuple[Owner, ...]:
    """Tell each owner marked to be told. A CPU warning under the target (needs_action)
    and a snooze/mute silence the TELLING only: the
    owner comes back notified=False with ``suppressed`` saying why, and the caller still
    records the event. Prefs are checked before the rate limit (a silenced notice spends
    no budget). Only warnings are limited; every kill is posted (a warning swallowed the
    kill notice after it on 2026-10-17); `notified` says what was SENT."""
    out = []
    for o in found:
        if not o.notified:
            out.append(o)
            continue
        o = replace(o, silence=notify_prefs.footer(o, action.rule_name, _HOST))
        pref = prefs.match(o, action.rule_name) if prefs is not None else None
        if not needs_action(action):
            o = replace(o, notified=False, suppressed={
                "by": "dose_rule_warns" if getattr(action, "dose_guarded", False)
                else "below_target", "until": None, "set_by": "atfield", "set_at": None,
                "rule": action.rule_name})
        elif pref is not None:
            o = replace(o, notified=False, suppressed={
                "by": pref["kind"], "until": pref["until"], "set_by": pref["set_by"],
                "set_at": pref["set_at"], "rule": pref["rule"]})
        elif o.inbox:
            o = replace(o, notified=bool(
                (not limit or action.kind == "kill" or _LIMIT.allow(o.inbox.socket, clock()))
                and post(o.inbox, compose(action, o, report))))
        out.append(o)
    return tuple(out)


def notify(actuator: Any, action: Any, report: Any, *, clock: Callable[[], float] = time.monotonic,
           gpu_use: Mapping[int, float] | None = None, prefs: Any = None) -> Any:
    """Attribute a firing (a kill, a notify=true warning, a cap warning), post to the owning
    session(s), and return ``report`` carrying ``owners``. Never raises."""
    if action.kind != "kill" and not getattr(action, "notify", False):
        return report
    if action.kind == "kill" and report.kill_root is None:
        return report                          # a skipped kill accuses nobody (review F2)
    try:
        if report.kill_root is not None or report.owner is not None:
            o = report.owner                   # exact: the process's owner, captured pre-kill
            found = [replace(o, notified=o.kind != "unattributed")] if o else []
        else:
            found = actuator.load_owners(action.signal, gpu_use)
        # A cap WARNING has its own per-process limit (one per 30 min, actuator); it must not
        # queue behind a thermal warning's session budget (review F1, 2026-10-25).
        cap_warning = action.rule_name == "process-rss-cap" and action.kind != "kill"
        return replace(report, owners=deliver(found, action, report, prefs=prefs, clock=clock,
                                              limit=not cap_warning))
    except Exception as e:  # noqa: BLE001 -- never block the tick; no token in the log
        _log.error("owner notification failed for rule %s: %s", action.rule_name,
                   type(e).__name__)
        return report
