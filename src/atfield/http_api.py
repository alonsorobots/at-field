"""Localhost HTTP API the tray/UI reads.

Design summary
--------------
The watchdog service is a long-lived sync loop. The tray app is a separate
user-mode process (Tauri, eventually) that needs to poll for status, signal
history, rule verdicts, and recent events, and to push pause/unpause/reload
commands. This module is the bridge.

Choices
-------
* **Stdlib only.** ``http.server.ThreadingHTTPServer`` + ``json``. No
  FastAPI/uvicorn. The 7-endpoint surface is tiny and the service main loop
  is sync; an async stack would only add complexity and install size.
* **127.0.0.1 by default.** No auth, but we bind loopback only. Operators
  who want remote access have to opt in via ``[api] bind`` and accept
  responsibility for fronting it with a reverse proxy.
* **Browsers are not trusted clients.** Loopback keeps other machines out,
  but a web page open on THIS machine can reach 127.0.0.1 too (a text/plain
  POST needs no CORS preflight). So a request carrying an ``Origin`` other
  than the tray's is refused before it does anything, and a ``Host`` that
  names a DNS domain (DNS rebinding) is refused too. Non-browser clients
  (atf CLI, Kiroshi, curl) send no Origin and are unaffected.
* **A single :class:`ServiceState` object is the contract.** The tick loop
  in :mod:`atfield.service` calls ``state.update_*`` methods after each
  tick; the HTTP handlers read snapshots under a lock. The state object
  has zero behavior beyond holding data.
* **Events are tailed from disk.** ``/events`` reads the last N lines of
  ``events.jsonl`` rather than maintaining a parallel in-memory queue, so
  the source of truth stays the file the operator can grep.

The wire format is JSON for everything. Timestamps are unix seconds (float)
to be cross-process safe; the policy engine uses ``monotonic_ns`` internally
but the tick loop converts to wall clock when pushing samples into state.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from atfield.config_writer import (
    MUTABLE_RULE_FIELDS,
    ConfigWriteError,
    update_rule_field,
    update_rule_threshold,
)
from atfield.policy import Action, EffectiveRule, PolicyEngine
from atfield.prometheus_exporter import (
    PROMETHEUS_CONTENT_TYPE,
    render_metrics,
)
from atfield.rule_profiles import (
    PROFILE_PRESETS,
    RULE_PROFILES,
    classify,
)
from atfield.signal_class import classify_signal

# Window over which /headroom/detail computes each signal's mean/spike.
# Matches the tuner's fast mid-batch brake cadence (PHASE3.5 §3b) -- long
# enough to smooth 1 Hz sampling noise, short enough to reflect "just now".
_DETAIL_WINDOW_S = 60.0


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile of an already-sorted list.

    Deliberately hand-rolled instead of ``statistics.quantiles`` so it
    degrades gracefully for tiny windows (a single-sample window, common
    right after a signal first appears, just returns that sample) rather
    than raising on ``n < 2``.
    """
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = idx - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac

def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


__all__ = [
    "DEFAULT_API_HOST",
    "DEFAULT_API_PORT",
    "ApiServer",
    "ServiceState",
    "make_handler",
]


_log = logging.getLogger("atfield.http_api")


DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 8765

# /events default page size. Tray dashboard is interested in "what
# happened recently"; full history is on disk.
_EVENTS_DEFAULT_LIMIT = 200
_EVENTS_MAX_LIMIT = 5000

# Per-signal multi-resolution history. The watchdog ticks at 1 Hz, so we
# tier-downsample to keep both the recent ("what just happened?") and the
# historical ("did this happen overnight?") views cheap to compute and
# cheap to serialize.
#
#   tier 0: 1 sample/s, last  60 min  →  3600 raw samples
#   tier 1: 1 sample / 10 s, last  6 h →   2160 averaged samples
#   tier 2: 1 sample / 60 s, last 24 h →   1440 averaged samples
#
# Each downsampled tier stores the MEAN of its window (not last-value), so
# 24-hour-back history isn't subject to whichever value happened to be
# sampled at the minute boundary. Total per signal: ~7200 (ts, value)
# tuples ≈ 115 KB; with ~20 signals on a 2-GPU box that's ~2.3 MB.
_TIER0_INTERVAL_S = 1
_TIER0_CAPACITY = 3600   # 60 min
_TIER1_AGGREGATE = 10    # combine 10 tier-0 samples → one tier-1
_TIER1_CAPACITY = 2160   # 6 hours of 10-second averages
_TIER2_AGGREGATE = 6     # combine 6 tier-1 samples → one tier-2
_TIER2_CAPACITY = 1440   # 24 hours of 1-minute averages


# ---------------------------------------------------------------------------
# State container the service writes and the API reads
# ---------------------------------------------------------------------------


def _cpu_view() -> dict[str, object]:
    from atfield import cpu_limits
    lim = cpu_limits.this_cpu()
    return {"model": lim.model, "tjmax_c": lim.tjmax_c}


@dataclass
class _CollectorView:
    name: str
    available: bool
    reason: str
    signals: list[str]
    health: str  # HealthState.name


class _Tier:
    """One ring of (ts, value) plus a pending-aggregation accumulator.

    On each upstream push we increment a sum + count; once we've got
    ``aggregate`` upstream samples we emit (mean, latest_ts) into our
    own ring AND return that tuple so the caller can cascade to the
    next tier. Constant-time append; ``capacity`` bounded growth.
    """

    __slots__ = ("_aggregate", "_capacity", "_pending_count", "_pending_sum", "samples")

    def __init__(self, *, capacity: int, aggregate: int) -> None:
        self.samples: deque[tuple[float, float]] = deque(maxlen=capacity)
        self._pending_sum = 0.0
        self._pending_count = 0
        self._aggregate = aggregate
        self._capacity = capacity

    def push(self, ts: float, value: float) -> tuple[float, float] | None:
        self._pending_sum += value
        self._pending_count += 1
        if self._pending_count >= self._aggregate:
            mean = self._pending_sum / self._pending_count
            self.samples.append((ts, mean))
            self._pending_sum = 0.0
            self._pending_count = 0
            return (ts, mean)
        return None


class _MultiResHistory:
    """Three-tier downsampled history for a single signal.

    Memory: capacity bounded; ~7200 (ts, value) tuples = ~115 KB worst
    case. Append cost: O(1) per tier, ≤ 3 tier appends per upstream push.
    Read cost: O(N) to slice the window we care about.
    """

    __slots__ = ("tier0", "tier1", "tier2")

    def __init__(self) -> None:
        # Tier 0 is the raw per-tick stream; aggregate=1 means every push
        # immediately emits to its ring AND cascades to tier 1.
        self.tier0 = _Tier(capacity=_TIER0_CAPACITY, aggregate=1)
        self.tier1 = _Tier(capacity=_TIER1_CAPACITY, aggregate=_TIER1_AGGREGATE)
        self.tier2 = _Tier(capacity=_TIER2_CAPACITY, aggregate=_TIER2_AGGREGATE)

    def push(self, ts: float, value: float) -> None:
        emitted0 = self.tier0.push(ts, value)
        if emitted0 is None:
            return
        # tier 0 emits every push (aggregate=1). Cascade to tier 1, which
        # emits once per 10 pushes; cascade to tier 2, which emits once
        # per 6 tier-1 emissions (i.e. once per 60 tier-0 pushes = 1 min).
        emitted1 = self.tier1.push(*emitted0)
        if emitted1 is None:
            return
        self.tier2.push(*emitted1)

    def slice(self, *, hours: float, now_unix: float) -> list[tuple[float, float]]:
        """Return a single time-ordered list of samples covering ``hours`` back.

        Density tiers are spliced: most recent 1 hour from tier 0,
        1-6 hours from tier 1, 6-24 hours from tier 2. The boundaries
        are inclusive at the older end and exclusive at the newer end
        so we don't double-count overlapping samples.
        """
        cutoff = now_unix - hours * 3600
        if hours <= 1.0:
            return [s for s in self.tier0.samples if s[0] >= cutoff]
        # Newer-than-1h from tier 0; older from tier 1 or 2.
        t0_cutoff = now_unix - 3600
        t0 = [s for s in self.tier0.samples if s[0] >= t0_cutoff]
        if hours <= 6.0:
            t1 = [s for s in self.tier1.samples if cutoff <= s[0] < t0_cutoff]
            return t1 + t0
        t1_cutoff = now_unix - 6 * 3600
        t1 = [s for s in self.tier1.samples if t1_cutoff <= s[0] < t0_cutoff]
        t2 = [s for s in self.tier2.samples if cutoff <= s[0] < t1_cutoff]
        return t2 + t1 + t0


class ServiceState:
    """Thread-safe state mirror for the API layer.

    The service main loop is the sole writer. Every method that mutates
    holds ``self._lock``; every reader takes a snapshot under the lock and
    works with the snapshot outside it. Snapshots are plain dicts/lists so
    the JSON encoder does not need to walk shared mutable state.
    """

    def __init__(
        self,
        *,
        version: str,
        observe_only: bool,
        events_path: Path,
        watchdog_log_path: Path,
        state_dir: Path,
        config_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()

        self._version = version
        self._observe_only = observe_only
        self._events_path = events_path
        self._watchdog_log_path = watchdog_log_path
        self._state_dir = state_dir
        # Path to the on-disk config.toml. None means "no path was passed
        # at startup" -- in that case PATCH /rules will materialize a
        # default config under state_dir/config.toml on first write so the
        # slider has somewhere to persist.
        self._config_path = config_path

        self._started_at = time.time()
        self._last_tick_at: float = 0.0
        self._tick_count: int = 0
        self._paused_until_unix: float = 0.0  # 0 == not paused
        self._reload_requested = False
        # Snooze/mute store (agent notifications), set by the service; drill requests
        # (pids of `atf notify-drill --live` processes) for the tick loop to serve.
        self.notify_prefs: Any = None
        # memwatch.MemWatch, set by the service (0.4.38): per-process memory
        # history of the processes a memory rule named, for GET /memwatch.
        self.memwatch: Any = None
        self._drills: list[int] = []

        # Latest sample per signal, with wall-clock when the tick loop saw it.
        # value: (unix_ts: float, value: float, source_id: str, unit: str)
        self._latest_signal: dict[str, tuple[float, float, str, str]] = {}
        # Whether the LATEST sample for each signal was believable. Kept
        # beside _latest_signal rather than folded into its tuple so the
        # existing unpackers stay unchanged; the pairing is maintained by
        # record_tick, which is the sole writer of both.
        self._credible: dict[str, bool] = {}
        # Monotonic stamp per signal, beside the wall-clock one in
        # _latest_signal. AGE is measured from this; the wall clock is kept
        # only for display. A wall clock can step (NTP, DST, a VM resuming),
        # and a backward step made a signal read `live` while its rule was
        # already `starved` -- one /rules payload asserting both. Monotonic
        # cannot step, and the engine already measures starvation with it, so
        # this also makes the two agree by construction rather than by luck.
        self._mono: dict[str, float] = {}
        # Per-signal multi-resolution history. Tier 0 backs /signals (last
        # hour of raw samples); slice() backs /signals/history (up to 24h
        # of mixed-resolution samples).
        self._history: dict[str, _MultiResHistory] = {}

        # Engine + actuator references for snapshotting rules.
        self._engine: PolicyEngine | None = None

        # Collector probe results.
        self._collectors: list[_CollectorView] = []

        # Most recent action per rule (for `/health` "last action" + UI
        # badges + tray notification trigger). We extend beyond the action
        # itself to surface the killed script when the report rolls in --
        # the tray reads `last_action.script` to title the system toast.
        self._last_action_at: float = 0.0
        # Near-limit warnings (0.4.19) live apart from last_action: the tray pops a
        # kill only on last_action.kind == "kill", and a warning firing in the same
        # tick as its kill must not overwrite it.
        self._last_warning: dict[str, Any] | None = None
        self._last_action_kind: str | None = None
        self._last_action_rule: str | None = None
        self._last_action_signal: str | None = None
        self._last_action_script: str | None = None

        # Optional: handle to the live LhmSupervisor instance (if LHM is
        # being supervised this run). When present, snapshot_health()
        # surfaces the supervisor's per-spawn state -- in particular
        # http_ready, which tells the dashboard the difference between
        # "LHM process is alive but its HTTP server didn't bind"
        # (config wrong, port stolen) and "LHM never started"
        # (binary missing, requires elevation, etc.). The collector's
        # own probe-based 'available' flag is necessary but not
        # sufficient -- it can lag the supervisor by a tick.
        self._lhm_supervisor: Any = None

    # ------------------------------------------------------------------
    # Writers (called by the service tick loop)
    # ------------------------------------------------------------------

    def attach_engine(self, engine: PolicyEngine) -> None:
        with self._lock:
            self._engine = engine

    def set_collectors(self, views: Iterable[_CollectorView]) -> None:
        with self._lock:
            self._collectors = list(views)

    def set_lhm_supervisor(self, supervisor: Any) -> None:
        """Register the live :class:`atfield.lhm_supervisor.LhmSupervisor`
        so /health can surface its status. ``None`` clears the binding
        (used in tests / when LHM is not being supervised this run)."""
        with self._lock:
            self._lhm_supervisor = supervisor

    def update_collector_health(self, name: str, health_name: str) -> None:
        with self._lock:
            for cv in self._collectors:
                if cv.name == name:
                    cv.health = health_name
                    return

    def record_tick(self, *, now_unix: float, samples: dict[str, Any],
                    credible: set[str] | None = None) -> None:
        """Called after each policy tick. ``samples`` is ``{signal: Sample}``.

        ``credible`` is the subset the engine was actually allowed to see (see
        :func:`atfield.service.split_by_credibility`). ALL samples are stored
        either way -- a suspect reading is evidence, and hiding it is how a
        partial failure becomes invisible -- but the ones outside this set are
        marked so no endpoint reports them as though current. ``None`` means
        "caller did not classify", which is treated as all-credible so an
        older caller keeps working.
        """
        with self._lock:
            self._last_tick_at = now_unix
            self._tick_count += 1
            for sig, sample in samples.items():
                value = float(sample.value)
                self._latest_signal[sig] = (now_unix, value, sample.source_id, sample.unit)
                self._credible[sig] = credible is None or sig in credible
                self._mono[sig] = time.monotonic()
                hist = self._history.get(sig)
                if hist is None:
                    hist = _MultiResHistory()
                    self._history[sig] = hist
                hist.push(now_unix, value)

    def record_action(self, action: Action) -> None:
        with self._lock:
            self._last_action_at = time.time()
            self._last_action_kind = action.kind
            self._last_action_rule = action.rule_name
            self._last_action_signal = action.signal
            # Cleared here; populated by record_kill_report once we know
            # WHAT was actually killed.
            self._last_action_script = None

    def record_warning(self, action: Action, *, kill_rule: str | None,
                       kill_threshold: float | None) -> None:
        with self._lock:
            self._last_warning = {
                "at": time.time(),
                "rule": action.base_rule_name,
                "signal": action.signal,
                # None when not finite: /health is plain json.dumps, and a NaN here
                # would make the tray's strict parser drop the whole snapshot.
                "value": action.latest_value if math.isfinite(action.latest_value) else None,
                "threshold": action.threshold,
                "kill_rule": kill_rule,
                "kill_threshold": kill_threshold,
            }

    def record_kill_report(self, script: str | None) -> None:
        """Called immediately after `record_action(kill)` once the kill
        has executed and the script behind the kill root is known. Lets
        the tray notification say "killed train.py" instead of just
        "killed something". """
        with self._lock:
            self._last_action_script = script

    def set_paused_until(self, until_unix: float) -> None:
        with self._lock:
            self._paused_until_unix = max(0.0, until_unix)

    def consume_reload_request(self) -> bool:
        """Returns True if a reload was requested since the last call."""
        with self._lock:
            if self._reload_requested:
                self._reload_requested = False
                return True
            return False

    def request_drill(self, pid: int) -> None:
        with self._lock:
            self._drills = [*self._drills[-7:], pid]

    def consume_drills(self) -> list[int]:
        with self._lock:
            out, self._drills = self._drills, []
            return out

    # Internal: HTTP handler calls this when /reload comes in.
    def _request_reload(self) -> None:
        with self._lock:
            self._reload_requested = True

    # ------------------------------------------------------------------
    # Read snapshots (called by the HTTP handler)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Liveness -- ONE verdict, rendered by every endpoint
    # ------------------------------------------------------------------

    def grace_s(self) -> float:
        """How long a signal may be silent before it is stale.

        The ENGINE's own starvation threshold, deliberately not a second
        constant beside it. Two numbers for one idea drift, and the drift
        would surface as a rule reporting ``starved`` while an endpoint still
        called its signal ``live`` -- exactly the kind of disagreement this
        whole phase exists to remove.
        """
        engine = self._engine
        return float(getattr(engine, "starvation_after_s", 10.0)) if engine else 10.0

    def _age_s(self, signal: str, now_mono: float) -> float:
        """Seconds since this signal last arrived, on the MONOTONIC clock."""
        return max(0.0, now_mono - self._mono.get(signal, now_mono))

    def liveness(self, signal: str, now: float | None = None) -> str:
        """``never`` | ``suspect`` | ``stale`` | ``live`` for one signal.

        Computed at READ time, not at tick time, because age advances without
        ticks: a service whose loop has stopped entirely must go stale on its
        own, with nothing left running to mark it.

        Order matters. ``suspect`` is checked before ``stale`` so a signal
        that is arriving on time with an unbelievable value is named for what
        it is. That is the shape an age-only check cannot see, and the one
        that published 0.0 C on a current timestamp for four days.
        """
        latest = self._latest_signal.get(signal)
        if latest is None:
            return "never"
        if not self._credible.get(signal, True):
            return "suspect"
        now = time.monotonic() if now is None else now
        return "stale" if self._age_s(signal, now) > self.grace_s() else "live"

    def _not_live(self, now_mono: float) -> list[dict[str, Any]]:
        """Every signal that is not live, with the rule it leaves unguarded."""
        now = now_mono
        rules_by_signal: dict[str, str] = {}
        engine = self._engine
        if engine is not None:
            for r in engine.effective_rules:
                rules_by_signal.setdefault(r.signal, r.name)
        out = []
        for sig in self._latest_signal:
            verdict = self.liveness(sig, now)
            if verdict != "live":
                out.append({"signal": sig, "liveness": verdict,
                            "age_s": self._age_s(sig, now),
                            "rule": rules_by_signal.get(sig)})
        # A signal that has NEVER arrived is not in the mirror at all, so
        # iterating the mirror cannot see it -- and that is exactly the state a
        # service restarted into a wedged card lands in permanently: the rule
        # starves, `rules_starved` counts it, and this list stayed EMPTY. The
        # count then said "1" while the list that exists so a reader need not
        # act on a bare count named nothing. Rule-bearing signals are the ones
        # worth reporting: a signal with no rule guards nothing.
        for sig, rule_name in rules_by_signal.items():
            if sig not in self._latest_signal:
                out.append({"signal": sig, "liveness": "never",
                            "age_s": None, "rule": rule_name})
        return sorted(out, key=lambda e: (e["age_s"] is not None, -(e["age_s"] or 0.0)))

    def snapshot_health(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            heartbeat_age = now - self._last_tick_at if self._last_tick_at else None
            paused = self._paused_until_unix > now
            collector_views = [
                {
                    "name": cv.name,
                    "available": cv.available,
                    "reason": cv.reason,
                    "health": cv.health,
                    "signals": list(cv.signals),
                }
                for cv in self._collectors
            ]
            engine = self._engine
            rules_active = len(engine.effective_rules) if engine else 0
            rules_disabled = len(engine.disabled_rules) if engine else 0
            # Enabled but receiving nothing: counted separately from `disabled`
            # because these rules were negotiated successfully at startup and
            # only went dark later. A non-zero value here means the machine is
            # less protected than `rules_active` implies.
            rules_starved = len(engine.starved_rules) if engine else 0
            # Enabled, receiving samples, and STILL unable to fire: the
            # service loop runs slower than the rate min_samples was sized
            # from, so the window can never hold enough. Distinct from
            # starved (no samples at all) and from disabled (never
            # negotiated). Surfaced because its absence is exactly what
            # let a 90 C rule read as "armed" for an hour while inert.
            rules_unable = (
                len(engine.rules_unable_to_fire)
                if engine is not None
                and hasattr(engine, "rules_unable_to_fire") else 0
            )

            # LHM supervisor view, when one is bound. Read OUTSIDE the
            # main lock would be cleaner but the supervisor's
            # snapshot_status() is itself thread-safe (its own lock,
            # different from ours), so nested access is fine and avoids
            # a separate snapshot variable + reordering.
            lhm_supervisor_view: dict[str, Any] | None = None
            sup = self._lhm_supervisor
            if sup is not None:
                try:
                    s = sup.snapshot_status()
                    # Derive a single-token state for UIs that don't want
                    # to interpret the full status struct. The supervisor
                    # exposes the raw fields below for callers that do.
                    if s.stopping:
                        state = "stopping"
                    elif s.running and s.http_ready:
                        state = "ready"
                    elif s.running and not s.http_ready:
                        state = "process_up_no_http"
                    elif s.next_retry_at is not None:
                        state = "backoff"
                    else:
                        state = "down"
                    lhm_supervisor_view = {
                        "state": state,
                        "running": s.running,
                        "http_ready": s.http_ready,
                        "pid": s.pid,
                        "started_at": s.started_at,
                        "restart_count": s.restart_count,
                        "last_exit_code": s.last_exit_code,
                        "last_exit_at": s.last_exit_at,
                        "next_retry_at": s.next_retry_at,
                        "last_error": s.last_error,
                    }
                except Exception:
                    # Defensive: never let a supervisor-snapshot bug
                    # crash /health. The dashboard treats a missing key
                    # as "no supervisor info" and falls back to the
                    # collector's own availability flag.
                    lhm_supervisor_view = None

            return {
                "version": self._version,
                # The CPU and Tjmax the cpu warning quotes (0.4.30), read on THIS host.
                "cpu": _cpu_view(),
                "mode": "observe-only" if self._observe_only else "armed",
                "paused": paused,
                "paused_until": self._paused_until_unix if paused else None,
                "started_at": self._started_at,
                "uptime_s": now - self._started_at,
                "tick_count": self._tick_count,
                "last_tick_at": self._last_tick_at or None,
                "heartbeat_age_s": heartbeat_age,
                "collectors": collector_views,
                "lhm_supervisor": lhm_supervisor_view,
                "rules_active": rules_active,
                "rules_disabled": rules_disabled,
                "rules_starved": rules_starved,
                # The COUNT was already here and was not enough: a reader
                # cannot act on "1". These name the signals and the rule each
                # one leaves unguarded.
                "signals_not_live": self._not_live(time.monotonic()),
                "rules_unable_to_fire": rules_unable,
                "last_action": (
                    {
                        "at": self._last_action_at,
                        "kind": self._last_action_kind,
                        "rule": self._last_action_rule,
                        "signal": self._last_action_signal,
                        # Populated after the kill report rolls in. None for
                        # log/throttle actions or kills where no script could
                        # be extracted from the launcher cmdline.
                        "script": self._last_action_script,
                    }
                    if self._last_action_at
                    else None
                ),
                "last_warning": dict(self._last_warning) if self._last_warning else None,
            }

    def snapshot_signals(
        self,
        *,
        since: float | None,
        hours: float | None = None,
    ) -> dict[str, Any]:
        """Return latest values + history per signal.

        Two mutually-exclusive history modes:

        * ``hours`` is a window (0 < hours <= 24). History for each signal is
          spliced across the same density tiers as
          :meth:`snapshot_signal_history` (1 Hz for the last hour, 10 s for
          1-6 h, 60 s for 6-24 h), so the Signals grid and the per-signal
          detail view agree about the same window. The applied (clamped)
          window is echoed as ``hours`` in the reply.

        * ``since`` is a unix timestamp. When set (and ``hours`` is not),
          only tier-0 samples newer than that are returned -- the cheap
          "deltas since last poll" path.

        With neither set the full tier-0 ring (~1 h at 1 Hz) is returned.
        ``hours`` wins if both are supplied.
        """
        with self._lock:
            now = time.time()
            now_mono = time.monotonic()
            latest = {
                sig: {
                    "value": value,
                    "ts": ts,
                    "source": source,
                    "unit": unit,
                    # Rendered, never re-decided. A tile that shows `value`
                    # without this reports a four-day-old number as current,
                    # which is how the operator found the 2026-09-02 wedge.
                    "liveness": self.liveness(sig, now_mono),
                    "age_s": self._age_s(sig, now_mono),
                }
                for sig, (ts, value, source, unit) in self._latest_signal.items()
            }
            history: dict[str, list[list[float]]] = {}
            out: dict[str, Any] = {"latest": latest, "history": history}
            if hours is not None:
                # Clamped like `snapshot_signal_history`, so one bad client
                # value can't make us read uninitialized tiers.
                hours_c = max(0.001, min(24.0, float(hours)))
                for sig, hist in self._history.items():
                    samples = hist.slice(hours=hours_c, now_unix=now)
                    history[sig] = [[ts, val] for ts, val in samples]
                # Echoed so a client can tell "this window was applied" from
                # "an older service ignored the parameter and sent 1 h".
                out["hours"] = hours_c
            else:
                for sig, hist in self._history.items():
                    buf = hist.tier0.samples
                    if since is None:
                        history[sig] = [[ts, val] for ts, val in buf]
                    else:
                        history[sig] = [[ts, val] for ts, val in buf if ts > since]
            return out

    def snapshot_signal_history(self, signal: str, *, hours: float) -> dict[str, Any]:
        """Multi-resolution history for ONE signal, for the drill-down view.

        Returns a single time-ordered samples list spliced from the three
        density tiers: most recent 1 h at 1 Hz, 1-6 h ago at 10 s, 6-24 h
        ago at 60 s. Each sample inside an averaged tier is the MEAN of
        the underlying raw samples in its window, not the most recent
        value -- so spikes outside sample boundaries don't get hidden.

        ``hours`` is clamped to the configured retention (currently 24 h).
        Unknown signal → empty samples list (not an error).
        """
        # Clamp first so callers can pass anything and we just return what
        # we have. 24 h is the max our 60-second tier can cover.
        hours = max(0.001, min(24.0, float(hours)))
        with self._lock:
            hist = self._history.get(signal)
            now = time.time()
            samples: list[tuple[float, float]] = (
                hist.slice(hours=hours, now_unix=now) if hist is not None else []
            )
            latest = self._latest_signal.get(signal)
            unit = latest[3] if latest is not None else ""
            source = latest[2] if latest is not None else ""
        return {
            "signal": signal,
            "hours": hours,
            "now": now,
            "unit": unit,
            "source": source,
            "samples": [[ts, val] for ts, val in samples],
            "count": len(samples),
        }

    def snapshot_rules(self) -> dict[str, Any]:
        with self._lock:
            engine = self._engine
            if engine is None:
                return {"effective": [], "disabled": []}
            stats = engine.stats_snapshot()
            now_ns = time.monotonic_ns()
            now_wall = time.time()
            effective = [
                _serialize_rule(r, stats.get(r.name, {}), now_ns,
                                self.liveness(r.signal, time.monotonic()))
                for r in engine.effective_rules
            ]
            disabled = [
                {
                    "rule": d.base_rule_name,
                    "signal": d.signal,
                    "reason": d.reason,
                }
                for d in engine.disabled_rules
            ]
            return {"effective": effective, "disabled": disabled}

    def _detail_center(self, signal: str, now: float, fallback: float) -> float:
        """The SAME centre statistic `/headroom/detail` reports for this signal.

        One function, called by both endpoints, so they cannot drift. The
        previous version took an arithmetic mean over the RULE's window while
        detail took a 60 s median -- a difference invisible on constant data and
        52% wide on a ramp. A drift guard written against constant input could
        not have caught it, which is what happened.

        Called with the lock held.
        """
        hist = self._history.get(signal)
        if hist is None:
            return fallback
        vals = [v for (ts, v) in hist.tier0.samples if ts >= now - _DETAIL_WINDOW_S]
        if not vals:
            return fallback
        return _percentile(sorted(vals), 50)

    def snapshot_headroom(self) -> dict[str, Any]:
        """Collapse every kill-action rule to one number: distance to the
        nearest danger line, in [0, 1] (0 = at the kill threshold, 1 = idle).

        Generic and job-agnostic on purpose -- this says nothing about what's
        consuming the resource, only "how close is THIS MACHINE to AT-Field
        taking protective action."

        CLASS-AWARE, and it has to be. One formula for every rule was wrong for
        temperatures in a way that mattered:

          reservoir (percent-of-capacity) -- ``(threshold - mean) / threshold``.
            Correct: 0% is a real zero, so the ratio means something.

          thermal (degrees C) -- ``(threshold - mean) / thermal_band_c``, where
            the band is AUTHORED PER RULE (config.RuleConfig.thermal_band_c).
            Dividing by the threshold treats 0 C as "idle", which is not a
            physical zero for anything. Measured consequence on the shipped
            ``cpu-pkg-hot`` rule (wall 90 C) with a consumer that grows above
            0.35 and cuts below 0.15:

                temp   (90-T)/90   verdict      (90-T)/25   verdict
                70 C     0.222      hold          0.800      grow
                80 C     0.111      CUT           0.400      grow
                84 C     0.067      CUT           0.240      hold

            A loaded 32-core box runs 75-85 C, so under the old formula every
            temperature it ever reached was "hold" or "cut" -- it could shrink
            but never grow back. A one-way ratchet, invisible because each
            individual decision looked locally reasonable.

        MEAN OVER THE RULE'S OWN WINDOW, not ``last_value``. The kill this
        number predicts is sustained (``min_fraction_over`` of ``window_s``
        above the threshold), so a proxy driven by one instantaneous sample is
        twitchier than the thing it is a proxy FOR: a lone 95 C tick inside an
        80 C window used to read 0.0 and trigger a back-off for a kill that
        would never have fired.

        Still DESCRIPTION, not policy (see :meth:`snapshot_headroom_detail`):
        no reservation coefficient, no AIMD, no hysteresis. The band is an
        authored property of the hardware, like the threshold beside it.

        Rules with no reading yet or a non-``kill`` action are excluded --
        headroom is specifically "distance to being killed," not "distance to
        any rule firing."
        """
        with self._lock:
            engine = self._engine
            if engine is None:
                return {"min_headroom": None, "binding_rule": None,
                        "per_rule": {}, "excluded": {}}
            stats = engine.stats_snapshot()
            now = time.time()
            now_mono = time.monotonic()
            per_rule: dict[str, float] = {}
            excluded: dict[str, str] = {}
            for rule in engine.effective_rules:
                if rule.base_rule.action != "kill":
                    continue
                # Every kill rule ends up in EXACTLY ONE of per_rule or
                # excluded. Order matters: the liveness verdict is checked
                # FIRST, because a rule whose signal died also has no
                # last_value, and the old `latest is None -> continue` made it
                # vanish from both -- silently, which is the behaviour this
                # endpoint pair was disagreeing through. Meanwhile a rule
                # reading a fresh garbage zero DID have a last_value and stayed
                # in the fold at 1.0.
                threshold = rule.base_rule.threshold
                verdict = self.liveness(rule.signal, now_mono)
                if verdict != "live":
                    excluded[rule.name] = verdict
                    continue
                latest = stats.get(rule.name, {}).get("last_value")
                if latest is None:
                    excluded[rule.name] = "no_reading"
                    continue
                if not threshold:
                    excluded[rule.name] = "no_threshold"
                    continue
                # THE SAME STATISTIC AND WINDOW AS /headroom/detail, and that
                # is a deliberate choice over the more obvious one.
                #
                # The obvious version used the RULE's own window (30 s for
                # cpu-pkg-hot) and an arithmetic mean, on the reasoning that a
                # proxy should share the time constant of the kill it predicts.
                # But the CONSUMER steers from /headroom/detail, which reports a
                # 60 s MEDIAN -- so the two numbers diverge on any input that is
                # not flat. Measured on a 60 s ramp from 60 to 84 C: scalar
                # 0.468 vs detail-derived 0.712, 52% apart, on exactly the shape
                # (a ramp) that SETTLE_S exists for.
                #
                # Two numbers on one dashboard that disagree is how this whole
                # phase started, so consistency wins: the human-facing scalar
                # now reports what the controller actually steers by. The
                # single-sample twitchiness this replaced (a lone 95 C tick in
                # an 80 C window reading 0.0) is fixed by ANY window; it did not
                # require the rule's own.
                value = self._detail_center(rule.signal, now, latest)
                if classify_signal(rule.signal) == "thermal":
                    band = getattr(rule.base_rule, "thermal_band_c", 25.0) or 25.0
                    headroom = (threshold - value) / band
                else:
                    headroom = (threshold - value) / threshold
                per_rule[rule.name] = max(0.0, min(1.0, headroom))
            if not per_rule:
                return {"min_headroom": None, "binding_rule": None,
                        "per_rule": {}, "excluded": excluded}
            binding_rule = min(per_rule, key=per_rule.get)
            return {
                "min_headroom": per_rule[binding_rule],
                "binding_rule": binding_rule,
                "per_rule": per_rule,
                "excluded": excluded,
            }

    def snapshot_headroom_detail(self) -> dict[str, Any]:
        """Per-signal FACTS for every classified signal (PHASE3.5 §3a, option a).

        Unlike :meth:`snapshot_headroom`, this does NOT iterate kill-action
        rules only -- it reports every signal currently in ``_latest_signal``
        (i.e. everything ``/signals`` already reports, plausibility-filtered
        upstream by the collectors before it ever lands here). A signal that
        happens to have a matching kill rule also carries that rule's
        ``threshold``; one that doesn't (e.g. ``vram_used_percent`` or
        ``hard_fault_rate`` when no operator-authored rule targets it) still
        appears, with ``threshold: null``.

        This is the fix for a real gap found by field measurement
        (2026-07-24): a spike-aware controller fed only the old scalar
        ``/headroom`` was blind to a resource sitting at 96.5% full, because
        that resource had no kill rule and therefore never appeared there.

        Deliberately states facts only -- no reservation coefficient, no
        AIMD, no policy. That's the consumer's job (Kiroshi owns POLICY,
        AT-Field owns the DESCRIPTION -- see PHASE3.5 §3).

        All current rules are upper-bound (``value > threshold`` fires), so
        every entry with a threshold reports ``comparator: "upper"``; this
        module has no notion of a lower-bound rule today, so an unmapped
        signal's ``comparator`` is also ``"upper"`` (the direction "more is
        worse" that a reservoir/thermal signal both share).

        ``mean`` and ``spike`` are percentile-based (median and p95-median
        over the trailing window), not ``max()``/arithmetic-mean -- more
        robust to a single noisy sample. This does NOT make a SUSTAINED
        ramp read as zero spike (p95 rises right along with a real ramp
        too); guarding against a self-inflicted ramp (e.g. a consumer's own
        resize) is the consumer's job, not this endpoint's.
        """
        with self._lock:
            now = time.time()
            thresholds: dict[str, tuple[float, str]] = {}
            bands: dict[str, float] = {}
            engine = self._engine
            if engine is not None:
                for rule in engine.effective_rules:
                    if rule.base_rule.action != "kill":
                        continue
                    threshold = rule.base_rule.threshold
                    if not threshold:
                        continue
                    thresholds[rule.signal] = (threshold, rule.name)
                    if classify_signal(rule.signal) == "thermal":
                        bands[rule.signal] = float(
                            getattr(rule.base_rule, "thermal_band_c", 25.0) or 25.0)

            _now_mono = time.monotonic()
            per_signal: dict[str, Any] = {}
            for sig, (ts, value, _source, unit) in self._latest_signal.items():
                hist = self._history.get(sig)
                window = (
                    [v for (s_ts, v) in hist.tier0.samples if s_ts >= now - _DETAIL_WINDOW_S]
                    if hist is not None
                    else []
                )
                if not window:
                    window = [value]
                # Percentile-based, not max/mean: p50 (median) as the center
                # and p95-p50 as the spike. More robust than max()-mean() to
                # a single noisy/outlier sample -- max() is a single extreme
                # point, so one bad tick can double-count as "spike". This
                # does NOT solve a SUSTAINED ramp (e.g. a consumer's own pool
                # resize allocating memory over tens of seconds) -- p95 rises
                # right along with a real ramp too. That failure mode is the
                # consumer's job to guard against (e.g. Kiroshi's tuner
                # ignores this window for a settling period after its own
                # resize -- see spike_tuner.py's SETTLE_S).
                sorted_window = sorted(window)
                median = _percentile(sorted_window, 50)
                p95 = _percentile(sorted_window, 95)
                spike = max(0.0, p95 - median)
                threshold, rule_name = thresholds.get(sig, (None, None))
                per_signal[sig] = {
                    "class": classify_signal(sig),
                    "unit": unit,
                    "latest": value,
                    "latest_ts": ts,
                    "mean": median,
                    "spike": spike,
                    "threshold": threshold,
                    "comparator": "upper" if threshold is not None else None,
                    "rule": rule_name,
                    # AUTHORED, per rule -- how many degrees below the wall a
                    # consumer should start holding. Reported so the consumer
                    # reads the operator's number instead of inventing one
                    # (PHASE3.5 10a: no second set of limits downstream).
                    # None for non-thermal signals and for signals with no rule.
                    "thermal_band_c": bands.get(sig),
                    # Marked, NOT removed. A consumer has to be able to see
                    # and name a dead signal; dropping it here is precisely
                    # how a partial failure becomes invisible downstream.
                    "liveness": self.liveness(sig, _now_mono),
                    "age_s": self._age_s(sig, _now_mono),
                }
            return {"per_signal": per_signal, "ts": now}

    def events_path(self) -> Path:
        return self._events_path

    def watchdog_log_path(self) -> Path:
        return self._watchdog_log_path

    def state_dir(self) -> Path:
        return self._state_dir

    def config_path(self) -> Path:
        """Return the on-disk config path. Falls back to
        ``state_dir/config.toml`` when no explicit path was registered at
        startup -- the slider needs SOMEWHERE to write."""
        with self._lock:
            return self._config_path or (self._state_dir / "config.toml")

    def set_config_path(self, path: Path | None) -> None:
        with self._lock:
            self._config_path = path

    # ------------------------------------------------------------------
    # Mutating writers used by PATCH /rules and POST /profile
    # ------------------------------------------------------------------

    def patch_rule_threshold(self, base_rule_name: str, new_threshold: float) -> None:
        """Persist a slider's new threshold to disk and queue a reload.

        Validation lives here (not in the handler) so the CLI can use
        the same path. Raises ``ValueError`` for unknown / out-of-range
        rules and ``ConfigWriteError`` for I/O failures -- the HTTP layer
        maps each to the appropriate status code.
        """
        profile = RULE_PROFILES.get(base_rule_name)
        if profile is None:
            raise ValueError(f"unknown rule {base_rule_name!r}")
        if not (profile.min <= new_threshold <= profile.max):
            raise ValueError(
                f"threshold {new_threshold} out of range for {base_rule_name} "
                f"(allowed: {profile.min}..{profile.max})"
            )
        update_rule_threshold(self.config_path(), base_rule_name, new_threshold)
        self._request_reload()

    def patch_rule_fields(
        self,
        base_rule_name: str,
        updates: dict[str, object],
    ) -> dict[str, object]:
        """Apply a multi-field PATCH to a rule. Each field in ``updates`` is
        validated against :data:`MUTABLE_RULE_FIELDS` and bounds-checked
        where applicable. Threshold goes through the existing tier-aware
        ``patch_rule_threshold`` so its slider validation stays consistent.
        Returns the dict of accepted updates so the API can echo them.
        """
        if not isinstance(updates, dict) or not updates:
            raise ValueError("PATCH body must be a non-empty JSON object")
        unknown = set(updates) - set(MUTABLE_RULE_FIELDS)
        if unknown:
            raise ValueError(
                f"unknown field(s) {sorted(unknown)}; "
                f"allowed: {sorted(MUTABLE_RULE_FIELDS)}"
            )

        accepted: dict[str, object] = {}
        for field, value in updates.items():
            if field == "threshold":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise ValueError("'threshold' must be a number")
                self.patch_rule_threshold(base_rule_name, float(value))
                accepted[field] = float(value)
                continue
            if field == "window_s":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError("'window_s' must be an integer (seconds)")
                if not (1 <= value <= 600):
                    raise ValueError(f"window_s must be 1..600, got {value}")
                update_rule_field(self.config_path(), base_rule_name, field, value)
                accepted[field] = value
            elif field == "cooldown_s":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError("'cooldown_s' must be an integer (seconds)")
                if not (0 <= value <= 24 * 3600):
                    raise ValueError(f"cooldown_s must be 0..86400, got {value}")
                update_rule_field(self.config_path(), base_rule_name, field, value)
                accepted[field] = value
            elif field == "min_fraction_over":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise ValueError("'min_fraction_over' must be a number")
                f = float(value)
                if not (0.0 <= f <= 1.0):
                    raise ValueError(f"min_fraction_over must be 0..1, got {f}")
                update_rule_field(self.config_path(), base_rule_name, field, f)
                accepted[field] = f
            elif field == "action":
                if value not in {"kill", "throttle", "log"}:
                    raise ValueError(f"action must be kill / throttle / log, got {value!r}")
                update_rule_field(self.config_path(), base_rule_name, field, value)
                accepted[field] = value
        # Threshold-only path already requested a reload; otherwise we
        # need one here. Simpler to just request unconditionally -- the
        # service collapses repeated requests at the next tick.
        self._request_reload()
        return accepted

    def apply_profile_preset(self, profile_name: str) -> dict[str, float]:
        """Apply an Aggressive/Normal/Relaxed preset to every known rule.

        Returns the mapping of rule name -> new threshold so the caller
        can echo it back. Raises ``ValueError`` for unknown profile names.
        Single reload is queued at the end (not one per rule) so the
        engine sees a consistent set of changes.
        """
        preset = PROFILE_PRESETS.get(profile_name)
        if preset is None:
            raise ValueError(
                f"unknown profile {profile_name!r}; "
                f"valid: {sorted(PROFILE_PRESETS.keys())}"
            )
        applied: dict[str, float] = {}
        for rule_name, threshold in preset.items():
            update_rule_threshold(self.config_path(), rule_name, threshold)
            applied[rule_name] = threshold
        self._request_reload()
        return applied


def _serialize_rule(rule: EffectiveRule, stats: dict[str, Any], now_ns: int,
                    liveness: str = "live") -> dict[str, Any]:
    cooldown_remaining_s = max(0.0, (rule.cooldown_until_ns - now_ns) / 1_000_000_000)
    base_name = rule.base_rule.name
    threshold = rule.base_rule.threshold
    profile = RULE_PROFILES.get(base_name)
    # Slider metadata is OPTIONAL -- only known rules get a `tuning` block;
    # custom user-defined rules without tier definitions still surface
    # cleanly (the UI just doesn't show a slider for them).
    tuning: dict[str, Any] | None = None
    if profile is not None:
        tuning = {
            "min": profile.min,
            "max": profile.max,
            "aggressive_max": profile.aggressive_max,
            "relaxed_min": profile.relaxed_min,
            "step": profile.step,
            "unit": profile.unit,
            "current_tier": classify(base_name, threshold),
            "presets": {
                "aggressive": profile.aggressive_value,
                "normal": profile.normal_value,
                "relaxed": profile.relaxed_value,
            },
        }
    return {
        "name": rule.name,
        "base_rule": base_name,
        "signal": rule.signal,
        "threshold": threshold,
        "window_s": rule.base_rule.window_s,
        "min_fraction_over": rule.base_rule.min_fraction_over,
        "action": rule.base_rule.action,
        # Per-rule override (None means inherit from kill.post_kill_cooldown_seconds).
        # Surfaced so the Settings sliders can show what the user actually wrote.
        "cooldown_s": rule.base_rule.cooldown_s,
        "min_samples": rule.min_samples,
        "verdict": stats.get("last_verdict", "INSUFFICIENT"),
        "fraction_over": stats.get("last_fraction", 0.0),
        # Heat-dose rule (0.4.33): fraction_over is then dose / dose_budget.
        "dose": stats.get("dose"),
        "dose_budget": rule.base_rule.dose_budget,
        "dose_drain_per_s": (rule.base_rule.dose_drain_per_s
                             if rule.base_rule.dose_budget is not None else None),
        "latest_value": stats.get("last_value"),
        "triggers": stats.get("triggers", 0),
        "cooldown_remaining_s": cooldown_remaining_s,
        # A starved rule is enabled and looks healthy in every other field --
        # its verdict is just INSUFFICIENT forever. Surfacing it explicitly is
        # what lets a UI say "not guarding" instead of showing a calm green tile
        # for a rule whose sensor died.
        "starved": rule.starved,
        "liveness": liveness,
        "tuning": tuning,
    }


# ---------------------------------------------------------------------------
# Pause sentinel I/O (mirrors atfield.service for consistency)
# ---------------------------------------------------------------------------


_PAUSE_SENTINEL_FILENAME = "pause.sentinel"


def _write_pause_sentinel(state_dir: Path, *, duration_s: float | None) -> str:
    """Write the pause sentinel file. Returns the ISO timestamp written.

    ``duration_s=None`` means "pause indefinitely" — we encode that as a
    1-year-from-now expiry which the operator/tray can clear with /unpause.
    """
    seconds = 365 * 24 * 3600 if duration_s is None else max(1.0, float(duration_s))
    until = datetime.now(timezone.utc).replace(microsecond=0) + _td(seconds=seconds)
    iso = until.isoformat()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / _PAUSE_SENTINEL_FILENAME).write_text(iso + "\n", encoding="utf-8")
    return iso


def _clear_pause_sentinel(state_dir: Path) -> bool:
    p = state_dir / _PAUSE_SENTINEL_FILENAME
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _td(*, seconds: float):
    # Tiny helper so we don't need to import datetime.timedelta at module top.
    from datetime import timedelta
    return timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# Events tailer
# ---------------------------------------------------------------------------


def _tail_events(path: Path, *, since: float | None, limit: int) -> list[dict[str, Any]]:
    """Read the last ``limit`` JSONL events, filtered by ``ts >= since``.

    Reads the whole file once then slices in memory. The file is rotated at
    the operator's discretion and isn't expected to grow unbounded; if it
    becomes a hot spot we can add reverse-tail later.
    """
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if since is not None:
                    ts = event.get("ts")
                    if not isinstance(ts, (int, float)) or ts < since:
                        continue
                out.append(event)
    except OSError:
        return []
    return out[-limit:]


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


# The tray's WebView origins (Tauri 2 on Windows serves the bundled frontend
# from http://tauri.localhost; macOS/Linux use tauri://localhost) and its vite
# dev server (at-field-tray/vite.config.ts pins 127.0.0.1:5174).
TRAY_ORIGINS = frozenset({
    "http://tauri.localhost",
    "https://tauri.localhost",
    "tauri://localhost",
    "http://127.0.0.1:5174",
    "http://localhost:5174",
})


def origin_allowed(origin: str | None) -> bool:
    """No Origin = not a browser (CLI, Kiroshi, curl): allowed. Otherwise only
    the tray's own origins. ``"null"`` (sandboxed iframe, file://) is refused."""
    return origin is None or origin in TRAY_ORIGINS


def host_allowed(host: str | None) -> bool:
    """Refuse a Host that names a DNS domain other than localhost.

    A DNS-rebinding page re-resolves its own domain to 127.0.0.1 and is then
    same-origin, so it sends no foreign Origin on a GET; its Host still names
    that domain. IP literals stay allowed so an opted-in ``[api] bind`` on a
    LAN address keeps working."""
    if not host:
        return True
    name = host.strip()
    if name.startswith("["):                       # [::1]:8765
        name = name[1:name.find("]")] if "]" in name else name[1:]
    elif name.count(":") == 1:                     # 127.0.0.1:8765 / localhost:8765
        name = name.rsplit(":", 1)[0]
    if name.lower() == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


_refused_logged: set[str] = set()


def make_handler(state: ServiceState) -> type[BaseHTTPRequestHandler]:
    """Build a per-server handler class bound to one :class:`ServiceState`.

    Returning a closure-built class is the standard stdlib pattern for
    injecting state into ``BaseHTTPRequestHandler`` (which is instantiated
    fresh per request by the server).
    """

    class _Handler(BaseHTTPRequestHandler):
        # Quiet the default per-request stderr spam. We log explicitly when
        # something interesting happens.
        def log_message(self, format: str, *args: Any) -> None:
            _log.debug("api: " + format, *args)

        # ------------------------------------------------------------------
        # Origin / Host gate, then CORS
        # ------------------------------------------------------------------
        #
        # The tray's frontend (TRAY_ORIGINS) is cross-origin relative to
        # http://127.0.0.1:8765, so the WebView needs CORS headers naming
        # it. Those headers used to be "*" on the theory that loopback-only
        # meant same-machine-only -- but any web page in a browser on this
        # machine IS on this machine. _admit() refuses foreign origins and
        # rebound DNS names BEFORE any handler acts: CORS only governs
        # whether a page may READ the response, and a text/plain POST
        # /pause is sent without a preflight, so CORS never stopped it.

        def _admit(self) -> bool:
            origin = self.headers.get("Origin")
            host = self.headers.get("Host")
            if origin_allowed(origin) and host_allowed(host):
                return True
            what = f"origin={origin!r} host={host!r}"
            if what not in _refused_logged:
                _refused_logged.add(what)
                _log.warning("api: refused browser request (%s %s): %s -- "
                             "only the tray's origins may call this API",
                             self.command, self.path, what)
            self._send_error(HTTPStatus.FORBIDDEN,
                             "refused: this API only answers the AT-Field tray "
                             "and non-browser clients")
            return False

        def _send_cors_headers(self) -> None:
            self.send_header("Vary", "Origin")
            origin = self.headers.get("Origin")
            if origin is None or not origin_allowed(origin):
                return
            self.send_header("Access-Control-Allow-Origin", origin)
            # PATCH is required for the slider/advanced-controls edits;
            # browsers send an OPTIONS preflight for it and refuse to
            # follow through if PATCH isn't in this allow list.
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, POST, PATCH, OPTIONS",
            )
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")

        def do_OPTIONS(self) -> None:
            if not self._admit():
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.end_headers()

        # ------------------------------------------------------------------
        # PATCH dispatch -- slider-driven rule mutations
        # ------------------------------------------------------------------

        def do_PATCH(self) -> None:
            if not self._admit():
                return
            try:
                parsed = urlsplit(self.path)
                path = parsed.path.rstrip("/") or "/"
                body = self._read_json_body()
                # PATCH /rules/<base_rule_name>
                # Body may include any of {threshold, window_s, cooldown_s,
                # action, min_fraction_over}. Each field is independently
                # validated and persisted; partial-success isn't supported
                # (any failure aborts before later fields are touched).
                if path.startswith("/rules/"):
                    rule_name = path[len("/rules/"):]
                    if not rule_name or "/" in rule_name:
                        self._send_error(HTTPStatus.BAD_REQUEST, "missing rule name")
                        return
                    if not isinstance(body, dict) or not body:
                        self._send_error(
                            HTTPStatus.BAD_REQUEST,
                            "body must be a non-empty JSON object",
                        )
                        return
                    try:
                        accepted = state.patch_rule_fields(rule_name, body)
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except ConfigWriteError as exc:
                        _log.error("config write failed: %s", exc)
                        self._send_error(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            f"config write failed: {exc}",
                        )
                        return
                    payload: dict[str, Any] = {
                        "rule": rule_name,
                        "accepted": accepted,
                        "reload_queued": True,
                    }
                    # Echo the slider's tier classification when threshold
                    # was part of the patch -- preserves the v0.1 contract
                    # the dashboard depends on for optimistic UI updates.
                    if "threshold" in accepted and isinstance(accepted["threshold"], (int, float)):
                        payload["threshold"] = float(accepted["threshold"])
                        payload["tier"] = classify(rule_name, float(accepted["threshold"]))
                    self._send_json(payload)
                else:
                    self._send_error(HTTPStatus.NOT_FOUND, f"unknown endpoint {path}")
            except Exception:
                _log.exception("api: PATCH %s crashed", self.path)
                self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")

        # ------------------------------------------------------------------
        # GET dispatch
        # ------------------------------------------------------------------

        def do_GET(self) -> None:
            if not self._admit():
                return
            try:
                parsed = urlsplit(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)
                if path == "/health":
                    self._send_json(state.snapshot_health())
                elif path == "/signals":
                    since = _maybe_float(qs.get("since"))
                    hours = _maybe_float(qs.get("hours"))
                    self._send_json(state.snapshot_signals(since=since, hours=hours))
                elif path == "/signals/history":
                    signal = qs.get("signal", [None])[0]
                    if not signal:
                        self._send_error(HTTPStatus.BAD_REQUEST, "missing 'signal' parameter")
                        return
                    hours = _maybe_float(qs.get("hours")) or 1.0
                    self._send_json(state.snapshot_signal_history(signal, hours=hours))
                elif path == "/rules":
                    self._send_json(state.snapshot_rules())
                elif path == "/headroom":
                    self._send_json(state.snapshot_headroom())
                elif path == "/headroom/detail":
                    self._send_json(state.snapshot_headroom_detail())
                elif path == "/events":
                    since = _maybe_float(qs.get("since"))
                    limit = _maybe_int(qs.get("limit"))
                    if limit is None:
                        limit = _EVENTS_DEFAULT_LIMIT
                    limit = max(1, min(_EVENTS_MAX_LIMIT, limit))
                    events = _tail_events(state.events_path(), since=since, limit=limit)
                    self._send_json({"events": events, "count": len(events)})
                elif path == "/memwatch":
                    mw = state.memwatch
                    pid = _maybe_int(qs.get("pid"))
                    self._send_json(mw.snapshot(pid) if mw is not None
                                    else {"procs": [], "sample_every_s": None})
                elif path == "/notify/prefs":
                    prefs = state.notify_prefs
                    self._send_json({"prefs": prefs.snapshot() if prefs else []})
                elif path == "/metrics":
                    # Prometheus text-exposition. Build all three snapshots
                    # under the state lock and hand them to the renderer.
                    body = render_metrics(
                        health=state.snapshot_health(),
                        signals=state.snapshot_signals(since=None),
                        rules=state.snapshot_rules(),
                    )
                    self._send_text(body, content_type=PROMETHEUS_CONTENT_TYPE)
                else:
                    self._send_error(HTTPStatus.NOT_FOUND, f"unknown endpoint {path}")
            except Exception:
                _log.exception("api: GET %s crashed", self.path)
                self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")

        # ------------------------------------------------------------------
        # POST dispatch
        # ------------------------------------------------------------------

        def do_POST(self) -> None:
            if not self._admit():
                return
            try:
                parsed = urlsplit(self.path)
                path = parsed.path.rstrip("/") or "/"
                body = self._read_json_body()
                if path == "/pause":
                    duration = body.get("duration_s") if isinstance(body, dict) else None
                    if duration is not None and not isinstance(duration, (int, float)):
                        self._send_error(HTTPStatus.BAD_REQUEST, "duration_s must be a number")
                        return
                    iso = _write_pause_sentinel(state.state_dir(), duration_s=duration)
                    state.set_paused_until(time.time() + (duration if duration else 365 * 24 * 3600))
                    self._send_json({"paused": True, "until": iso})
                elif path == "/unpause":
                    cleared = _clear_pause_sentinel(state.state_dir())
                    state.set_paused_until(0.0)
                    self._send_json({"paused": False, "cleared": cleared})
                elif path in ("/notify/snooze", "/notify/mute", "/notify/unmute",
                              "/notify/drill"):
                    self._notify_post(path, body if isinstance(body, dict) else {})
                elif path == "/reload":
                    state._request_reload()
                    self._send_json({"reload_queued": True})
                elif path == "/profile":
                    # POST /profile body: {"profile": "aggressive"|"normal"|"relaxed"}
                    profile_name = body.get("profile") if isinstance(body, dict) else None
                    if not isinstance(profile_name, str):
                        self._send_error(HTTPStatus.BAD_REQUEST,
                                         "'profile' must be a string")
                        return
                    try:
                        applied = state.apply_profile_preset(profile_name)
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except ConfigWriteError as exc:
                        _log.error("profile apply failed: %s", exc)
                        self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR,
                                         f"config write failed: {exc}")
                        return
                    self._send_json({
                        "profile": profile_name,
                        "applied": applied,
                        "reload_queued": True,
                    })
                else:
                    self._send_error(HTTPStatus.NOT_FOUND, f"unknown endpoint {path}")
            except Exception:
                _log.exception("api: POST %s crashed", self.path)
                self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")

        # ------------------------------------------------------------------
        # Helpers
        # ------------------------------------------------------------------

        def _notify_post(self, path: str, body: dict[str, Any]) -> None:
            """Snooze / mute / unmute an owner's AT-Field notices, or queue a live drill.
            Silencing changes who is TOLD, never what is done (see notify_prefs)."""
            prefs = state.notify_prefs
            if prefs is None:
                self._send_error(HTTPStatus.SERVICE_UNAVAILABLE, "notify prefs not ready")
                return
            try:
                if path == "/notify/snooze":
                    out = {"snoozed": prefs.snooze(
                        session=body.get("session"), job=body.get("job"),
                        minutes=body.get("minutes"), rule=body.get("rule"), by=body.get("by"))}
                elif path == "/notify/mute":
                    if body.get("session"):
                        raise ValueError("mute is per JOB; snooze a session for N minutes instead")
                    out = {"muted": prefs.mute(job=body.get("job"), rule=body.get("rule"),
                                               by=body.get("by"))}
                elif path == "/notify/unmute":
                    out = {"removed": prefs.unmute(session=body.get("session"),
                                                   job=body.get("job"), rule=body.get("rule"))}
                else:
                    pid = body.get("pid")
                    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                        raise ValueError("pid must be a positive integer")
                    state.request_drill(pid)
                    out = {"drill_queued": pid}
            except ValueError as exc:
                self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._send_json(out)

        def _read_json_body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        def _send_json(self, payload: Any, *, status: int = 200) -> None:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(data)

        def _send_text(
            self,
            data: bytes,
            *,
            content_type: str,
            status: int = 200,
        ) -> None:
            """Send a pre-encoded body with a caller-chosen Content-Type.

            Used by /metrics (Prometheus text exposition) where we need
            text/plain instead of application/json.
            """
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(data)

        def _send_error(self, status: HTTPStatus, message: str) -> None:
            self._send_json({"error": message, "status": int(status)}, status=int(status))

    return _Handler


def _maybe_float(values: list[str] | None) -> float | None:
    if not values:
        return None
    try:
        return float(values[0])
    except ValueError:
        return None


def _maybe_int(values: list[str] | None) -> int | None:
    if not values:
        return None
    try:
        return int(values[0])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


class ApiServer:
    """Wrap :class:`ThreadingHTTPServer` with start/stop semantics.

    Designed to live on a daemon thread spawned by :func:`atfield.service.run_service`.
    Stopping is idempotent and safe to call from a signal handler.
    """

    def __init__(
        self,
        state: ServiceState,
        *,
        host: str = DEFAULT_API_HOST,
        port: int = DEFAULT_API_PORT,
    ) -> None:
        self._state = state
        self._host = host
        self._port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None:
            return (self._host, self._port)
        return self._server.server_address[:2]  # type: ignore[return-value]

    def start(self) -> None:
        if self._server is not None:
            return
        handler_cls = make_handler(self._state)
        try:
            server = ThreadingHTTPServer((self._host, self._port), handler_cls)
        except OSError as exc:
            _log.warning("api: cannot bind %s:%d (%s); HTTP API disabled this run", self._host, self._port, exc)
            return
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            name="atfield-http-api",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        _log.info("api: listening on http://%s:%d/", self._host, self._port)

    def stop(self, *, timeout: float = 2.0) -> None:
        srv, thr = self._server, self._thread
        self._server = None
        self._thread = None
        if srv is None:
            return
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            _log.debug("api: server.shutdown() raised", exc_info=True)
        if thr is not None:
            thr.join(timeout=timeout)


# ---------------------------------------------------------------------------
# Helper for the service module to build a CollectorView from a probe result.
# Kept here (rather than in service.py) so the View shape stays co-located
# with ServiceState.
# ---------------------------------------------------------------------------


def collector_view_from_probe(name: str, probe_result: Any, health_name: str) -> _CollectorView:
    return _CollectorView(
        name=name,
        available=bool(probe_result.available),
        reason=str(probe_result.reason),
        signals=list(probe_result.signals),
        health=health_name,
    )
