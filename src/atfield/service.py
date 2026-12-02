"""AT-Field service main loop -- the entry point NSSM invokes.

What this does, end to end:

1. Load config (or fall back to safe-mode defaults if config is malformed,
   per PLANNING.md §5.4).
2. Configure logging to ``%ProgramData%\\ATField\\watchdog.log``.
3. Probe every built-in collector. Anything that fails to probe is logged
   and skipped; capability negotiation happens here.
4. Build a :class:`atfield.policy.PolicyEngine` from the union of the
   probed collectors' signals; rules whose signals aren't available are
   reported as disabled (and logged loudly).
5. Tick at ``cfg.general.tick_hz`` Hz: poll every healthy collector, feed
   the samples into the engine, and dispatch any returned actions to the
   :class:`atfield.actuator.Actuator`.
6. Write a heartbeat file every 10 s so ``atf status`` can confirm the
   service is alive.
7. Honor a pause sentinel file (written by ``atf pause``).
8. On SIGTERM/SIGINT (NSSM stop), drain in-flight, write a shutdown event,
   and exit cleanly.

The main loop is a plain function (``run_service``) rather than a class
so it's straightforward to drive from the CLI for ``atf test-kill`` and
the pytest integration tests. ``main()`` is the NSSM entry point.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atfield import __version__, agent_inbox, notify_prefs
from atfield.actuator import KillReport
from atfield.actuator import Actuator, script_name_from_cmdline
from atfield.audit import (
    EVENTS_FILENAME,
    WATCHDOG_LOG_FILENAME,
    AuditWriter,
    configure_service_logging,
)
from atfield.collectors import HealthState, ProbeResult
from atfield.collectors.lhmlib import LhmLibCollector
from atfield.collectors.nvml import NvmlCollector
from atfield.collectors.system import SystemCollector
from atfield.config import AtFieldConfig, ConfigError, default_config, load_config
from atfield.forensics import ForensicBuffer
from atfield.forensics import rotate_on_startup as rotate_forensics_on_startup
from atfield.http_api import ApiServer, ServiceState, collector_view_from_probe
from atfield.policy import Action, EffectiveRule, PolicyEngine, kill_line_for
from atfield.reporter import TelemetryPinger, report_guard_health, report_kill
from atfield.memwatch import MemWatch, is_memory_signal
from atfield.signals import Sample, is_credible, is_plausible

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "HEARTBEAT_FILENAME",
    "PAUSE_SENTINEL_FILENAME",
    "PRESENCE_SENTINEL_FILENAME",
    "main",
    "run_service",
    "split_by_credibility",
]


_log = logging.getLogger("atfield.service")


PAUSE_SENTINEL_FILENAME = "pause.sentinel"
HEARTBEAT_FILENAME = "heartbeat.txt"
DEFAULT_CONFIG_PATH = "config.toml"

_HEARTBEAT_INTERVAL_S = 10.0

# Exit code meaning "I cannot fix this in-process; hand me a fresh one".
# Distinct from 0 (clean stop) and 1 (crash) so a supervisor log says which.
_EXIT_WANTS_RESTART = 3
# A restart request is ignored below this uptime. Belt-and-braces against a
# boot-time condition that would otherwise restart the service in a tight
# loop; NSSM's own AppThrottle (1500 ms) is the other half.
_RESTART_UPTIME_FLOOR_S = 120.0
# ...and a budget ACROSS process lifetimes, because a collector now asks for a fresh
# process on any failure that persists (not only on a replaced driver): a GPU that is
# genuinely gone would otherwise restart the watchdog every two minutes forever.
# Recorded in the state dir so it survives the restarts it counts.
_RESTART_BUDGET_FILENAME = "restart_budget.json"
_RESTART_BUDGET_N = 3
_RESTART_BUDGET_WINDOW_S = 6 * 3600.0



def _watch_memory(memwatch: "MemWatch", report: Any) -> None:
    """Watch the process a MEMORY rule named (warned or killed: a killed one simply
    drops out at the next sample). Never raises -- bookkeeping, not guarding."""
    try:
        action = report.action
        if not is_memory_signal(getattr(action, "signal", None)) or report.offender_pid is None:
            return
        root = report.kill_root
        name = report.offender_name or (root.name if root is not None and root.pid == report.offender_pid else None)
        memwatch.flag(pid=report.offender_pid, name=name, rule=action.rule_name,
                      signal=action.signal, threshold=action.threshold, now_unix=time.time())
    except Exception:  # noqa: BLE001
        _log.debug("memwatch flag failed", exc_info=True)

def _restart_allowed(state_dir: Path, now_s: float) -> tuple[bool, list[float]]:
    """(allowed, recent restart times) under the cross-lifetime restart budget."""
    try:
        past = json.loads((state_dir / _RESTART_BUDGET_FILENAME).read_text(encoding="utf-8"))
        past = [float(t) for t in past if now_s - float(t) < _RESTART_BUDGET_WINDOW_S]
    except (OSError, ValueError, TypeError):
        past = []
    return len(past) < _RESTART_BUDGET_N, past


def _record_restart(state_dir: Path, past: list[float], now_s: float) -> None:
    try:
        (state_dir / _RESTART_BUDGET_FILENAME).write_text(
            json.dumps(past + [now_s]), encoding="utf-8")
    except OSError:
        _log.warning("could not record the restart in %s; the budget may undercount",
                     state_dir / _RESTART_BUDGET_FILENAME)


# ---------------------------------------------------------------------------
# Config loading with safe-mode fallback (PLANNING.md §5.4)
# ---------------------------------------------------------------------------


class _PhaseTimer:
    """Per-phase wall-clock for one tick, and the report when it overruns.

    THE REASON THIS EXISTS. On 2026-09-03 a per-tick RSS cap added as a safety
    feature walked 402 processes including cmdline -- 0.70 s median, 4.32 s
    worst, against a 1 s budget. The tick fell to 0.22 Hz, every rule's window
    stopped holding enough samples, and all seven returned INSUFFICIENT
    forever while /health reported `armed, rules_active: 7, rules_starved: 0`.
    The machine ran an hour at Tjmax.

    Two fixes followed -- min_samples adapts to the observed cadence, and
    rules_unable_to_fire reports a rule that cannot fire -- and both describe
    the SYMPTOM. Neither says what is eating the tick. As of 2026-09-08 Chronos
    runs at 0.36 Hz while bench_tick.py accounts for 0.18 ms of a 2,770 ms
    tick, so the time is outside every component anyone has profiled.

    Deliberately just a measurement: no threshold that changes behaviour, no
    new decision, nothing that can itself starve the loop. A dict of floats and
    one log line on overrun. The last well-meant addition to this function is
    the reason the rest of this docstring exists.
    """

    __slots__ = ("_phases", "_t0", "_mark")

    def __init__(self) -> None:
        self._phases: dict[str, float] = {}
        self._t0 = time.perf_counter()
        self._mark = self._t0

    def phase(self, name: str) -> None:
        """Close the current phase and attribute its elapsed time to ``name``."""
        now = time.perf_counter()
        self._phases[name] = self._phases.get(name, 0.0) + (now - self._mark)
        self._mark = now

    def total_s(self) -> float:
        return time.perf_counter() - self._t0

    def report(self) -> str:
        """`collect 302.1ms, engine 0.4ms, ...` -- worst first."""
        ordered = sorted(self._phases.items(), key=lambda kv: -kv[1])
        return ", ".join(f"{n} {s * 1000:.1f}ms" for n, s in ordered if s * 1000 >= 0.05)

    def slowest(self) -> tuple[str, float]:
        if not self._phases:
            return ("unknown", 0.0)
        return max(self._phases.items(), key=lambda kv: kv[1])


def split_by_credibility(
    samples: dict[str, Sample],
    health_by_source: dict[str, str],
) -> tuple[dict[str, Sample], dict[str, Sample]]:
    """Split a tick's samples into ``(credible, suspect)``.

    The engine is fed ONLY the credible half. That placement is the whole
    point: ``PolicyEngine._track_starvation`` clears ``rule.starved`` on any
    arriving sample, which is CORRECT once only believable samples arrive, and
    was the bug when anything could. Fixing it at this shared entrance leaves
    the pure engine and its tests untouched, and fixes it for every consumer
    at once rather than at one call site.

    Both halves still reach the API mirror and the forensic stream -- a
    suspect sample is evidence, and dropping it is how a partial failure
    becomes invisible.

    A module-level function rather than a closure so it can be tested
    directly; a harness that hands samples straight to ``engine.tick`` would
    bypass this and pass whether or not it exists.
    """
    credible: dict[str, Sample] = {}
    suspect: dict[str, Sample] = {}
    for name, sample in samples.items():
        health = health_by_source.get(sample.source_id, "HEALTHY")
        (credible if is_credible(sample, health) else suspect)[name] = sample
    return credible, suspect


def _load_config_safe(config_path: Path | None) -> tuple[AtFieldConfig, bool]:
    """Load config; on failure fall back to observe-only defaults.

    Returns ``(cfg, observe_only)`` where ``observe_only`` is True when
    the load failed and the service should never actually kill. The
    service downgrades all kill actions to "log" in observe-only mode.
    """
    try:
        return load_config(config_path), False
    except ConfigError as exc:
        _log.error("config load failed (%s); entering OBSERVE-ONLY mode", exc)
        return default_config(), True


# ---------------------------------------------------------------------------
# Pause sentinel
# ---------------------------------------------------------------------------


def _read_pause_sentinel(state_dir: Path) -> int | None:
    """Read ``pause.sentinel`` if present and not expired.

    File format: a single ISO-8601 UTC timestamp on the first line. A
    sentinel without a parseable timestamp is treated as a permanent pause
    (until the file is removed) so a corrupt sentinel never silently
    re-arms killing.

    Returns the monotonic_ns at which the pause expires, or None if no
    valid pause is in effect.
    """
    p = state_dir / PAUSE_SENTINEL_FILENAME
    if not p.exists():
        return None
    try:
        text = p.read_text(encoding="utf-8").strip().splitlines()[0]
        until = datetime.fromisoformat(text)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        seconds_remaining = (until - datetime.now(timezone.utc)).total_seconds()
        if seconds_remaining <= 0:
            return None  # expired
        return time.monotonic_ns() + int(seconds_remaining * 1_000_000_000)
    except Exception:
        # Corrupt sentinel: pause forever (until removed). Better safe.
        return time.monotonic_ns() + (10**18)


# ---------------------------------------------------------------------------
# Presence sentinel
# ---------------------------------------------------------------------------
#
# Deliberately a SEPARATE file from PAUSE_SENTINEL_FILENAME above.
# pause.sentinel is AT-Field's own self-pause (``atf pause`` -- suppresses
# THIS service's kill rules, e.g. "I know what I'm doing, don't kill me").
# presence.sentinel is a read-only-by-consumers signal for any external
# scheduler to back off while a human is at the keyboard. These
# must never be conflated: writing presence into pause.sentinel would
# silently disable AT-Field's own thermal/OOM protection exactly when
# someone is actively using the machine -- the opposite of what's wanted.

PRESENCE_SENTINEL_FILENAME = "presence.sentinel"


# How long system.input_idle_s may be missing before the presence throttle is
# withdrawn. Long enough to ride out a collector hiccup, far short of the
# six hours a stale sentinel actually survived in the field.
_PRESENCE_STALE_AFTER_S = 120.0


def _write_presence_sentinel(state_dir: Path) -> None:
    """Mark the machine as "present" for external consumers. Empty file;
    existence alone is the signal (mirrors pause.sentinel's own convention
    for an indefinite/no-expiry state, since presence has no natural
    "until" -- it's continuously re-evaluated every tick, not scheduled)."""
    p = state_dir / PRESENCE_SENTINEL_FILENAME
    try:
        p.touch(exist_ok=True)
    except OSError:
        _log.exception("failed to write presence.sentinel")


def _clear_presence_sentinel(state_dir: Path) -> None:
    p = state_dir / PRESENCE_SENTINEL_FILENAME
    try:
        p.unlink(missing_ok=True)
    except OSError:
        _log.exception("failed to clear presence.sentinel")


def _pause_until_unix(state_dir: Path) -> float | None:
    """Return wall-clock unix timestamp the pause expires, or None.

    Used to populate the API state mirror (which the tray reads). The
    monotonic version above is what the engine actually gates on; this
    is the human-readable cousin.
    """
    p = state_dir / PAUSE_SENTINEL_FILENAME
    if not p.exists():
        return None
    try:
        text = p.read_text(encoding="utf-8").strip().splitlines()[0]
        until = datetime.fromisoformat(text)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        unix_ts = until.timestamp()
        if unix_ts <= time.time():
            return None
        return unix_ts
    except Exception:
        return time.time() + (365 * 24 * 3600)  # corrupt -> match _read


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------


# Implausible readings are usually a STUCK sensor (the 885510 C case repeated
# every tick), so log once per signal per interval rather than at 1 Hz forever
# -- loud enough to diagnose, quiet enough not to bury the log.
_IMPLAUSIBLE_WARN_INTERVAL_S = 300.0
_implausible_last_warn: dict[str, float] = {}


def _warn_implausible_once(signal: str, value: float, unit: str) -> None:
    """Rate-limited warning that a sample was dropped as physically impossible."""
    now = time.monotonic()
    last = _implausible_last_warn.get(signal, 0.0)
    if now - last < _IMPLAUSIBLE_WARN_INTERVAL_S:
        return
    _implausible_last_warn[signal] = now
    _log.warning(
        "dropping implausible sample %s=%r (%s) -- treating as MISSING so its "
        "rule abstains instead of firing; check the collector/driver for this signal",
        signal, value, unit,
    )


def _write_heartbeat(state_dir: Path, *, observe_only: bool) -> None:
    payload = {
        "ts": time.time(),
        "ts_iso": datetime.now(timezone.utc).isoformat(),
        "version": __version__,
        "observe_only": observe_only,
    }
    try:
        (state_dir / HEARTBEAT_FILENAME).write_text(
            f"{payload['ts_iso']}\nversion={payload['version']}\nobserve_only={payload['observe_only']}\n",
            encoding="utf-8",
        )
    except Exception:
        # Heartbeat is best-effort -- never let it crash the loop.
        _log.debug("failed to write heartbeat", exc_info=True)


# ---------------------------------------------------------------------------
# Collector probing
# ---------------------------------------------------------------------------


def _probe_all_collectors(audit: AuditWriter) -> tuple[list[object], dict[str, ProbeResult]]:
    """Instantiate and probe every built-in collector.

    Returns the list of HEALTHY collectors (caller should poll only these)
    and a per-collector probe result dict (so the audit log records why
    any unavailable collector was rejected).
    """
    # Order matters: the tick loop merges samples with dict.update() in this
    # order, so a later collector wins on signal-key collisions. The LHM
    # library helper provides the thermal/voltage signals NVML and psutil
    # can't (CPU package temp, GPU memory-junction temp, PSU rail voltages),
    # zero-config and bundled.
    collectors_to_try = [
        SystemCollector(),
        NvmlCollector(),
        LhmLibCollector(),
    ]
    healthy: list[object] = []
    results: dict[str, ProbeResult] = {}
    for c in collectors_to_try:
        result = c.probe()
        results[c.name] = result
        if result.available:
            _log.info("collector %s OK -- %s", c.name, result.reason)
            healthy.append(c)
        else:
            _log.warning("collector %s unavailable -- %s", c.name, result.reason)
            audit.write_collector_health(c.name, "unavailable", result.reason)
    return healthy, results


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


class _StopFlag:
    """Cross-thread stop signal usable as `bool(flag)` and `flag.set()`."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def __bool__(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        self._event.set()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)


def demote_for_observe_only(action: Action) -> Action:
    """Safe-mode demotion (PLANNING.md §5.4): a kill becomes a log. Built field by
    field so ``notify`` takes its False default -- a demoted kill must never pop up
    as a near-limit warning."""
    return Action(
        kind="log",
        rule_name=action.rule_name,
        base_rule_name=action.base_rule_name,
        signal=action.signal,
        threshold=action.threshold,
        fraction_over=action.fraction_over,
        samples_considered=action.samples_considered,
        latest_value=action.latest_value,
        triggered_at_ns=action.triggered_at_ns,
        cooldown_seconds=action.cooldown_seconds,
    )


def record_on_health(api_state: ServiceState, action: Action,
                     rules: tuple[EffectiveRule, ...]) -> None:
    """Put a dispatched action on /health. A near-limit warning goes to
    ``last_warning`` and leaves ``last_action`` alone: the tray pops a kill only on
    last_action.kind == "kill", and rules fire in config order, so a warning firing
    in the same tick as its kill would otherwise erase the kill notification."""
    if action.notify and action.kind != "kill":
        kill_rule, kill_threshold = kill_line_for(rules, action.signal, action.threshold)
        api_state.record_warning(action, kill_rule=kill_rule, kill_threshold=kill_threshold)
    else:
        api_state.record_action(action)


def notify_drill(actuator: Any, pid: int, prefs: Any) -> KillReport:
    """A test notice to whoever owns ``pid``, through the same snooze/mute gate as a real
    one (no rate limit, no webhook). Returned for events.jsonl; nothing is killed."""
    from dataclasses import replace
    now = time.monotonic_ns()
    action = Action(kind="log", rule_name=agent_inbox._DRILL_RULE,
                    base_rule_name=agent_inbox._DRILL_RULE, signal="drill", threshold=0.0,
                    fraction_over=0.0, samples_considered=0, latest_value=0.0,
                    triggered_at_ns=now, cooldown_seconds=0, notify=True)
    owner = actuator.owner_of_pid(pid)
    report = KillReport(action=action, offender_pid=pid, kill_root=None,
                        skipped_reason="notify drill", finished_at_ns=now)
    if owner is None:
        return replace(report, skipped_reason="notify drill: pid not found")
    found = [replace(owner, notified=owner.kind != "unattributed")]
    return replace(report, owner=owner, owners=agent_inbox.deliver(
        found, action, report, prefs=prefs, limit=False))


def gpu_use_for(nvml: Any, signal: str, nvml_owned: set[str]) -> dict[int, float] | None:
    """{pid: mean SM %} a ``gpu.*`` rule targets by, or None (not a GPU rule / not
    measurable). An NVML signal reads its own device; an LHM signal's index cannot be
    mapped to an NVML device (the two were measured transposed -- CHANGELOG 0.4.23), so it
    reads each pid's top use across all devices."""
    if not signal.startswith("gpu.") or nvml is None:
        return None
    per_dev = nvml.process_utilization()
    if per_dev is None:
        return None
    if signal in nvml_owned:   # its own card unreadable -> not measurable (None)
        return per_dev.get(int(signal.split(".")[1]))
    _log.warning("%s cannot be mapped to an NVML device; targeting the top GPU user "
                 "across all devices", signal)
    use: dict[int, float] = {}
    for d in per_dev.values():
        for pid, v in d.items():
            use[pid] = max(v, use.get(pid, 0.0))
    return use


def run_service(
    *,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    max_ticks: int | None = None,
    stop_flag: _StopFlag | None = None,
) -> int:
    """The main loop. Returns a process exit code.

    Parameters
    ----------
    config_path :
        Path to ``config.toml``. If None, looks in ``state_dir / 'config.toml'``.
    state_dir :
        Override for the runtime state directory. If None, uses
        ``cfg.general.state_dir`` from the loaded config.
    max_ticks :
        Run at most N ticks then return. Used by ``atf test-kill`` and tests.
        ``None`` means run forever (until SIGTERM/SIGINT).
    stop_flag :
        External stop-event injection (for tests). If None, the service
        installs SIGINT/SIGTERM handlers itself.
    """
    cfg, observe_only = _load_config_safe(config_path)
    sd = state_dir or cfg.general.state_dir
    sd.mkdir(parents=True, exist_ok=True)

    configure_service_logging(sd, level=cfg.general.log_level)

    if observe_only:
        _log.warning("OBSERVE-ONLY mode: kill actions will be downgraded to log entries")
    _log.info("AT-Field %s starting in %s (state=%s)", __version__, "observe-only" if observe_only else "armed", sd)

    audit = AuditWriter(sd)

    # Rotate the previous run's forensic stream and start a fresh one.
    # The ForensicBuffer captures every sampled signal to disk on a 5 s
    # cadence so a hard system crash (Kernel-Power 41, BSOD, power loss)
    # doesn't take the pre-crash signal history with it. Two generations
    # are always preserved -- the file stays readable as raw JSONL.
    rotate_forensics_on_startup(sd)
    forensics = ForensicBuffer(sd)
    forensics.start()

    # Best-effort spawn LibreHardwareMonitor as a child process before we
    # probe collectors. Two reasons to do this here rather than letting
    # the user manage LHM separately:
    #   1. LHM is what unlocks VRAM-junction temp on consumer NVIDIA
    #      cards and CPU-package temp; "AT-Field works" is half-true
    #      without it.
    #   2. Tying LHM's lifecycle to ours means it dies with us instead
    #      of lingering as a forgotten background process.
    # find_lhm_executable() returns None when no LHM binary is on disk;
    # in that case we skip silently and the LHM collector's probe
    # surfaces "unavailable" later. The bundled installer (post-v0.2.0)
    # drops an LHM build under the install root so this Just Works.
    lhm_supervisor = _maybe_start_lhm_supervisor()

    # Probe collectors -> negotiate signal map
    collectors, probe_results = _probe_all_collectors(audit)
    # Which signals did NVML itself declare? A gpu.{n} index is only meaningful
    # within its own collector, and this is what tells the dispatch loop whether
    # an index may be carried into the NVML process map.
    _nvml_probe = probe_results.get("nvml")
    nvml_owned_signals = set(getattr(_nvml_probe, "signals", ()) or ())
    available_signals: set[str] = set()
    for r in probe_results.values():
        if r.available:
            available_signals.update(r.signals)
    policy_signals = available_signals

    # Build engine + actuator
    engine = PolicyEngine(cfg, available_signals=policy_signals)
    actuator = Actuator(cfg)

    # Locate the NVML collector (if present): a GPU rule targets its per-process use.
    nvml: NvmlCollector | None = next(
        (c for c in collectors if hasattr(c, "process_utilization")),
        None,
    )

    audit.write_startup(
        version=__version__,
        config_path=str(config_path) if config_path else None,
        available_signals=sorted(available_signals),
        disabled_rules=list(engine.disabled_rules),
        gpu_info={
            k: v for k, v in (probe_results.get("nvml").metadata.items() if probe_results.get("nvml") else [])
        },
    )

    # Build the API state mirror. The HTTP server reads from this; the tick
    # loop below writes to it. Started after engine exists so /rules works
    # immediately on first request.
    api_state = ServiceState(
        version=__version__,
        observe_only=observe_only,
        events_path=sd / EVENTS_FILENAME,
        watchdog_log_path=sd / WATCHDOG_LOG_FILENAME,
        state_dir=sd,
        # Pass through so PATCH /rules can rewrite the same file we
        # loaded from. None is fine -- ServiceState.config_path() falls
        # back to state_dir/config.toml and materializes defaults.
        config_path=Path(config_path) if config_path else None,
    )
    api_state.attach_engine(engine)
    # Snooze / mute for every notice to an agent; persisted, so it survives this restart.
    prefs = notify_prefs.NotifyPrefs(sd / notify_prefs.FILENAME)
    api_state.notify_prefs = prefs
    prefs_jobs_checked = 0.0
    # Optional collectors (e.g. third-party plugins) report "INACTIVE" rather
    # than "FAILED" when unavailable, so the dashboard reads them as "an
    # optional extra isn't active" instead of "something is broken". The
    # built-in sources (system/nvml/lhm) are all expected, so their absence
    # stays a real "FAILED". No optional collectors ship in core today.
    optional_collectors: set[str] = set()

    def _health_for(name: str, available: bool) -> str:
        if available:
            return "HEALTHY"
        return "INACTIVE" if name in optional_collectors else "FAILED"

    api_state.set_collectors([
        collector_view_from_probe(name, result, _health_for(name, result.available))
        for name, result in probe_results.items()
    ])
    # Hand the LHM supervisor (if we managed to start one) to the API
    # state so /health can surface its per-spawn status -- in particular
    # the http_ready bit that distinguishes "process up but server
    # didn't bind" from "process is down".
    if lhm_supervisor is not None:
        api_state.set_lhm_supervisor(lhm_supervisor)

    api_server: ApiServer | None = None
    if cfg.api.enabled:
        api_server = ApiServer(api_state, host=cfg.api.bind, port=cfg.api.port)
        api_server.start()

    # Stop signaling
    stop = stop_flag or _StopFlag()
    if stop_flag is None:
        def _on_signal(signum, _frame):
            _log.info("received signal %s; shutting down", signum)
            stop.set()
        signal.signal(signal.SIGINT, _on_signal)
        try:
            signal.signal(signal.SIGTERM, _on_signal)
        except (AttributeError, ValueError):
            # SIGTERM not available on Windows in some interpreters
            pass

    tick_period_s = 1.0 / max(cfg.general.tick_hz, 1)
    last_heartbeat_ns = 0
    service_started_at = time.monotonic()
    restart_reason: str | None = None
    restart_budget_spent = False
    # Edge-triggered: log a suspect set when it CHANGES, not every tick.
    last_suspect: set[str] = set()
    last_pause_check_ns = 0
    pause_check_interval_ns = 5_000_000_000  # 5 s
    ticks = 0
    exit_code = 0
    # An idle host's temperatures reach the hub only this way (0.4.17).
    telemetry = TelemetryPinger(cfg.general.telemetry_interval_s)
    # 0.4.37: processes a memory rule named, sampled into each telemetry row so the hub
    # can graph their trend (a warning alone is one number every 30 min).
    memwatch = MemWatch()
    api_state.memwatch = memwatch      # GET /memwatch: the tray's per-process memory graph
    last_presence_state: bool | None = None  # None = not yet determined this run
    # When the idle signal last arrived. Seeded to startup so a sentinel left
    # behind by a PREVIOUS process is withdrawn on schedule rather than
    # inherited forever.
    last_idle_sample_ns: int = time.monotonic_ns()

    try:
        while not stop:
            tick_started_at = time.monotonic()
            timer = _PhaseTimer()

            # Handle reload requests from the HTTP API before doing anything
            # else this tick: rebuild engine + actuator from a fresh config.
            if api_state.consume_reload_request():
                try:
                    new_cfg, new_observe_only = _load_config_safe(config_path)
                    engine = PolicyEngine(new_cfg, available_signals=policy_signals)
                    actuator = Actuator(new_cfg)
                    cfg = new_cfg
                    observe_only = new_observe_only
                    api_state._observe_only = observe_only
                    api_state.attach_engine(engine)
                    telemetry.interval_s = float(cfg.general.telemetry_interval_s or 0)
                    _log.info("config reloaded; engine rebuilt (rules=%d disabled=%d)",
                              len(engine.effective_rules), len(engine.disabled_rules))
                except Exception:
                    _log.exception("config reload failed; keeping previous engine")

            # Honor pause sentinel (re-checked every 5 s, not every tick).
            now_ns = time.monotonic_ns()
            if now_ns - last_pause_check_ns >= pause_check_interval_ns:
                pause_until = _read_pause_sentinel(sd)
                engine.set_paused(pause_until or 0)
                # Also reflect into API state so /health reports paused even
                # when the change came from the CLI/sentinel route.
                api_state.set_paused_until(_pause_until_unix(sd) or 0.0)
                last_pause_check_ns = now_ns

            # Sample every healthy collector
            timer.phase("pause")
            samples: dict[str, Sample] = {}
            for c in collectors:
                if c.health() is HealthState.FAILED:
                    continue
                try:
                    samples.update(c.sample())  # type: ignore[attr-defined]
                except Exception:
                    _log.exception("collector %s.sample() raised; treating tick as no-op for it", getattr(c, "name", "?"))
                # Reflect health state changes into the API mirror.
                api_state.update_collector_health(c.name, c.health().name)  # type: ignore[attr-defined]
            timer.phase("collect")

            # ONE liveness verdict, decided HERE -- the single place that
            # already knew which readings to distrust -- and rendered
            # everywhere downstream. A sample is believable only if its
            # collector reports healthy AND the value is physically possible.
            #
            # A physically-impossible reading must still make its rule ABSTAIN
            # rather than read "far over threshold", which fails open in the
            # dangerous direction (signals.is_plausible, the 885510 C
            # incident). It gets there by being withheld from the engine --
            # NOT by being deleted. Until 2026-09-07 it was `samples.pop`-ed
            # before the mirror and the forensic stream ever saw it, so the
            # wedged card's 2393 zeros were never written down and /health
            # could not name the signal they came from: `rules_starved` said
            # 1 while `signals_not_live` was empty, because the signal was
            # absent from the mirror rather than marked in it.
            health_by_source = {
                c.name: c.health().name for c in collectors  # type: ignore[attr-defined]
            }
            credible_samples, suspect_samples = split_by_credibility(
                samples, health_by_source)
            timer.phase("credibility")
            for k, bad in suspect_samples.items():
                if not is_plausible(bad.value, bad.unit):
                    _warn_implausible_once(k, bad.value, bad.unit)
            if set(suspect_samples) != last_suspect:
                if suspect_samples:
                    _log.warning(
                        "SUSPECT SAMPLES: %s -- arriving but not believable "
                        "(collector unhealthy, or value impossible). Their rules "
                        "will starve rather than read from them.",
                        ", ".join(f"{k}={s.value:g}" for k, s in sorted(suspect_samples.items())))
                elif last_suspect:
                    _log.warning("suspect samples cleared: %s are believable again",
                                 ", ".join(sorted(last_suspect)))
                last_suspect = set(suspect_samples)

            # Presence: write/clear presence.sentinel on state transitions only
            # (not every tick) to avoid needless filesystem churn at 1Hz+.
            if cfg.presence.enabled:
                idle_sample = credible_samples.get("system.input_idle_s")
                if idle_sample is not None:
                    last_idle_sample_ns = now_ns
                    is_present = idle_sample.value < cfg.presence.idle_threshold_s
                    if is_present != last_presence_state:
                        if is_present:
                            _write_presence_sentinel(sd)
                        else:
                            _clear_presence_sentinel(sd)
                        last_presence_state = is_present
                elif (now_ns - last_idle_sample_ns
                      >= int(_PRESENCE_STALE_AFTER_S * 1_000_000_000)):
                    # The idle signal has gone away. Presence must NOT be sticky:
                    # this loop only ever updated the sentinel while a sample was
                    # arriving, so an assertion written before the signal vanished
                    # could never be withdrawn. Measured 2026-08-30: a runner sat
                    # capped at 1 of 3 workers by a sentinel written SIX HOURS
                    # earlier, by a previous service process, on a node reporting
                    # no input_idle_s at all.
                    #
                    # The asymmetry decides the direction. A stale "present"
                    # silently throttles a machine forever and looks like nothing
                    # at all; a stale "absent" costs an operator some noise while
                    # they are sitting at the keyboard, and corrects itself the
                    # moment the signal returns. So unknown means NOT present.
                    if last_presence_state is not False:
                        _log.warning(
                            "presence: system.input_idle_s has not arrived for "
                            "%.0fs -- clearing the presence throttle. Unknown is "
                            "not the same as present, and a stale sentinel "
                            "throttles this host forever.",
                            (now_ns - last_idle_sample_ns) / 1e9,
                        )
                        _clear_presence_sentinel(sd)
                        last_presence_state = False

            # Push samples into the API state mirror BEFORE evaluation so the
            # tray dashboard can show "current value" even if the rule abstained.
            tick_unix = time.time()
            timer.phase("presence")
            api_state.record_tick(now_unix=tick_unix, samples=samples,
                                  credible=set(credible_samples))
            timer.phase("mirror")
            # Stage this tick for the on-disk forensic stream. Non-blocking;
            # the actual write happens in the flusher thread.
            forensics.record(samples, ts=tick_unix,
                             suspect=set(suspect_samples))
            timer.phase("forensics")
            telemetry.maybe_report(sd, samples, credible=set(credible_samples),
                                   now_unix=tick_unix, procs_fn=memwatch.sample)
            # 0.4.38: keep the local history filling even with telemetry off (one
            # psutil call per watched process per minute; nothing when none is).
            try:
                memwatch.maybe_sample(tick_unix)
            except Exception:  # noqa: BLE001 -- bookkeeping must never stop the tick
                _log.debug("memwatch sample failed", exc_info=True)
            timer.phase("telemetry")

            # Evaluate
            try:
                actions = engine.tick(credible_samples, now_ns=now_ns)
            except Exception:
                _log.exception("policy tick raised; skipping action dispatch this tick")
                actions = []
            timer.phase("engine")

            # A rule whose signal died is not "quiet", it is BLIND -- it will sit
            # at INSUFFICIENT forever and never fire, no matter how hot the
            # hardware gets. Say so at ERROR and in events.jsonl, because the
            # operator's only other clue is a tile that looks perfectly calm.
            for change in engine.drain_signal_health_changes():
                audit.write_signal_health(change)
                if change.state == "starved":
                    # Leave the machine. Every other channel for this is local:
                    # the ERROR below, events.jsonl, and a count in /health.
                    # All three fired correctly on 2026-09-02 and the guard
                    # stayed dead for 4.2 days, because the loudest thing a
                    # human could see was a tray tooltip. The subscriber
                    # surfaces this with no worker running on this host.
                    try:
                        report_guard_health(
                            sd, rule=change.rule_name, signal=change.signal,
                            action=change.action,
                            detail=(f"signal silent for {change.silent_for_s:.0f}s"
                                    + ("" if change.ever_seen
                                       else " (never arrived this run)")))
                    except Exception:  # noqa: BLE001 - never break the tick loop
                        _log.debug("guard_health report failed", exc_info=True)
                    _log.error(
                        "SIGNAL LOST: rule=%s signal=%s has produced nothing for %.1fs "
                        "-- this rule is NOT guarding (action=%s would never fire)%s",
                        change.rule_name,
                        change.signal,
                        change.silent_for_s,
                        change.action,
                        "" if change.ever_seen else " [signal never arrived this run]",
                    )
                else:
                    _log.warning(
                        "signal recovered: rule=%s signal=%s after %.1fs dark; "
                        "rule is guarding again",
                        change.rule_name, change.signal, change.silent_for_s,
                    )

            # Notice silencing: a job mute ends when the job has left this host; and serve
            # `atf notify-drill --live` (same gate as a real notice; events.jsonl, no webhook).
            try:
                if time.monotonic() - prefs_jobs_checked >= 60.0:
                    prefs_jobs_checked = time.monotonic()
                    prefs.observe_jobs(actuator.live_worker_jobs())
                for drill_pid in api_state.consume_drills():
                    audit.write_kill_report(notify_drill(actuator, drill_pid, prefs))
            except Exception:  # noqa: BLE001 -- bookkeeping must never stop the tick
                _log.exception("notify prefs / drill failed")

            # Per-process cap, INDEPENDENT of any rule. The rules answer "is
            # the machine in danger", which is necessarily late; this asks "is
            # one process unreasonable", which is answerable while the machine
            # is still healthy. Runs every tick because it is a cheap scan of
            # already-collected process info and has no threshold to debounce:
            # a process is either over its cap or it is not.
            #
            # Demoted with everything else in observe-only mode -- safe mode
            # must mean safe mode, not "safe except this one new path".
            if not observe_only and cfg.kill.max_process_rss_gb > 0:
                try:
                    for cap_report in actuator.enforce_rss_cap():
                        # Tells the owner (warn mode: ONLY tells) -- this path used to tell
                        # nobody, and a 38 GB fit was killed 4x as "child failed rc=15"
                        # (2026-10-25).
                        cap_report = agent_inbox.notify(actuator, cap_report.action, cap_report,
                                                        prefs=prefs)
                        audit.write_kill_report(cap_report)
                        record_on_health(api_state, cap_report.action, engine.effective_rules)
                        report_kill(sd, action=cap_report.action, report=cap_report)
                        _watch_memory(memwatch, cap_report)
                except Exception:  # noqa: BLE001
                    # A bookkeeping failure here must never stop the tick loop
                    # that also handles thermal emergencies.
                    _log.exception("process RSS cap enforcement failed")
                timer.phase("rss_cap")

            # Dispatch
            for action in actions:
                effective = action
                if observe_only and action.kind == "kill":
                    effective = demote_for_observe_only(action)

                audit.write_action(effective)
                record_on_health(api_state, effective, engine.effective_rules)

                gpu_use = gpu_use_for(nvml, effective.signal, nvml_owned_signals)
                report = actuator.execute(effective, gpu_use=gpu_use)
                # Tell the OWNER of the load (a Claude session by pipe; a Kiroshi worker
                # via the webhook's `owners`). Never raises; see agent_inbox.
                report = agent_inbox.notify(actuator, effective, report, gpu_use=gpu_use,
                                            prefs=prefs)
                audit.write_kill_report(report)
                report_kill(sd, action=effective, report=report, samples=samples)
                _watch_memory(memwatch, report)
                if report.kill_root:
                    script = script_name_from_cmdline(report.kill_root.cmdline)
                    # Surface the script on /health so the tray notification
                    # can title itself "killed train.py" rather than the
                    # generic "killed process".
                    api_state.record_kill_report(script)
                    target = script or report.kill_root.name
                    _log.warning(
                        "ACTION %s: rule=%s signal=%s target=%s "
                        "(root=%s pid=%d, %d procs in tree, %d survived)",
                        effective.kind,
                        effective.rule_name,
                        effective.signal,
                        target,
                        report.kill_root.name,
                        report.kill_root.pid,
                        len(report.killed),
                        sum(1 for k in report.killed if k.survived),
                    )

            timer.phase("dispatch")
            # Heartbeat
            if now_ns - last_heartbeat_ns >= int(_HEARTBEAT_INTERVAL_S * 1_000_000_000):
                _write_heartbeat(sd, observe_only=observe_only)
                last_heartbeat_ns = now_ns

            # A collector may conclude that it cannot fix itself in this
            # process. Today only nvml does: when the driver it opened against
            # was replaced, or when its calls have failed continuously for
            # minutes. Its cure is a fresh process (nvml.dll is pinned; an
            # in-process rebuild can even cause the fault -- see the notes at
            # the top of collectors/nvml.py) -- NSSM is configured
            # AppExit=Restart, so exiting IS the cure and not an outage.
            #
            # Bounded three ways so a broken GPU can never crash-loop the
            # watchdog: once per process, only above an uptime floor, and at
            # most _RESTART_BUDGET_N times per _RESTART_BUDGET_WINDOW_S across
            # lifetimes. Past the budget a card simply degrades and its rules
            # starve, loudly -- the correct outcome for hardware that is gone.
            if restart_reason is None and not restart_budget_spent:
                for c in collectors:
                    reason = getattr(c, "wants_process_restart", None)
                    if reason:
                        uptime_s = time.monotonic() - service_started_at
                        if uptime_s < _RESTART_UPTIME_FLOOR_S:
                            _log.warning(
                                "collector %s wants a restart (%s) but this process "
                                "is only %.0fs old; deferring", c.name, reason, uptime_s)
                            break
                        allowed, past = _restart_allowed(sd, time.time())
                        if not allowed:
                            restart_budget_spent = True
                            _log.error(
                                "collector %s wants a restart (%s) but %d restarts in the "
                                "last %.0f h already spent the budget; staying up -- its "
                                "rules will starve rather than read from it",
                                c.name, reason, len(past), _RESTART_BUDGET_WINDOW_S / 3600)
                            audit.write_collector_health(c.name, "restart_budget_spent", reason)
                            break
                        _record_restart(sd, past, time.time())
                        restart_reason = f"{c.name}: {reason}"
                        _log.error(
                            "restarting the service so a fresh process can recover "
                            "(%s). The supervisor will bring it straight back.", restart_reason)
                        audit.write_collector_health(
                            c.name, "wants_process_restart", reason)
                        exit_code = _EXIT_WANTS_RESTART
                        break
                if restart_reason is not None:
                    break

            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break

            # A tick that overruns its period must say WHICH PHASE ate it.
            # Observation only -- see _PhaseTimer for the incident this exists
            # for. Threshold is 2x the period so ordinary jitter stays silent;
            # a diagnostic that fires every tick is noise, and noise is how the
            # last thermal signal went unread for four days.
            timer.phase("heartbeat")
            tick_total = timer.total_s()
            if tick_total > 2.0 * tick_period_s:
                worst, worst_s = timer.slowest()
                _log.warning(
                    "SLOW TICK: %.1fms against a %.1fms budget -- slowest phase "
                    "%s at %.1fms. Full breakdown: %s. A tick this slow shrinks "
                    "every rule's window; check /health rules_unable_to_fire.",
                    tick_total * 1000, tick_period_s * 1000,
                    worst, worst_s * 1000, timer.report())

            # Sleep the remainder of the tick period.
            elapsed = time.monotonic() - tick_started_at
            sleep_for = max(0.0, tick_period_s - elapsed)
            if sleep_for > 0:
                stop.wait(sleep_for)

    except Exception:
        _log.exception("service main loop crashed")
        exit_code = 1
    finally:
        if api_server is not None:
            try:
                api_server.stop()
            except Exception:
                _log.debug("api_server.stop() raised", exc_info=True)
        for c in collectors:
            try:
                c.shutdown()  # type: ignore[attr-defined]
            except Exception:
                pass
        # Resume any throttled processes -- a service crash mid-throttle
        # would otherwise leave the workload paused forever.
        try:
            actuator.shutdown()
        except Exception:
            _log.debug("actuator.shutdown() raised", exc_info=True)
        # Take LHM down with us. If we leak it, every subsequent
        # AT-Field restart spawns a second copy and they fight for the
        # 8085 port.
        if lhm_supervisor is not None:
            try:
                lhm_supervisor.stop()
            except Exception:
                _log.debug("lhm_supervisor.stop() raised", exc_info=True)
        # Drain pending forensic samples to disk before exit. On a clean
        # shutdown this is a tiny last batch; on a crash the finally
        # block may not run at all, which is exactly why the flusher
        # writes every 5 s rather than only at exit.
        try:
            forensics.stop()
        except Exception:
            _log.debug("forensics.stop() raised", exc_info=True)
        audit.write_shutdown("normal" if exit_code == 0 else "error")
        _log.info("AT-Field service stopped (exit=%d, ticks=%d)", exit_code, ticks)

    return exit_code


def _maybe_start_lhm_supervisor():
    """Optionally launch the LHM *GUI* and supervise it. Returns None
    unless explicitly opted in.

    As of the library-based sensor transport, AT-Field reads sensors via
    the bundled headless helper (``atfield-sensors.exe`` ->
    LibreHardwareMonitorLib), NOT LHM's GUI web server. Running the GUI is
    now redundant and would have two processes contend for the WinRing0
    kernel driver, so we no longer auto-start it. Set
    ``ATFIELD_RUN_LHM_GUI=1`` to restore the old behavior (e.g. if you want
    LHM's own UI open alongside).
    """
    if not os.environ.get("ATFIELD_RUN_LHM_GUI"):
        _log.debug(
            "LHM GUI auto-start disabled; sensors come from the headless "
            "library helper. Set ATFIELD_RUN_LHM_GUI=1 to launch the GUI."
        )
        return None
    try:
        from atfield.lhm_supervisor import (
            LhmSupervisor,
            LhmSupervisorConfig,
            find_lhm_executable,
        )
    except ImportError:
        # Module isn't a hard dep; old/dev environments without it
        # should still be able to run the watchdog.
        _log.debug("lhm_supervisor module not importable; skipping LHM auto-start")
        return None

    # Search next to the AT-Field binaries first (the bundled installer
    # drops LHM there). For dev/venv installs, sys.executable is the
    # venv's python.exe -- bundled_root then points at .venv\Scripts\
    # which has no LHM. In that case walk up looking for a sibling
    # `dist/atfield/` tree (where `scripts/fetch_lhm.ps1` lands LHM in
    # a checked-out repo) and also probe %PROGRAMDATA%\ATField\lhm\
    # (where a future installer could drop a per-machine copy without
    # touching the bundled tree). Anything still missing means the
    # user really hasn't fetched LHM; the LHM collector's probe will
    # surface that on /health.
    bundled_root: Path | None = None
    try:
        bundled_root = Path(sys.executable).parent
    except Exception:
        bundled_root = None

    extra_paths: list[Path] = []
    try:
        here = Path(sys.executable).resolve().parent
        # Walk up to 4 levels (.venv\Scripts\ → .venv\ → <repo>\ is 2
        # levels; allow 4 for unusual layouts) looking for a sibling
        # dist/atfield/ tree.
        cur = here
        for _ in range(4):
            cur = cur.parent
            candidate = cur / "dist" / "atfield"
            if candidate.is_dir():
                extra_paths.append(candidate)
                break
    except Exception:
        _log.debug("dev-install LHM probe failed", exc_info=True)

    program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
    extra_paths.append(Path(program_data) / "ATField" / "lhm")

    exe = find_lhm_executable(
        bundled_root=bundled_root,
        extra_search_paths=tuple(extra_paths),
    )
    if exe is None:
        _log.info(
            "LHM not found on disk; skipping auto-spawn. "
            "Run `atf install-lhm` or set ATFIELD_LHM_EXE to enable "
            "CPU-package and VRAM-junction temperature signals."
        )
        return None

    cfg = LhmSupervisorConfig(executable=exe)
    sup = LhmSupervisor(cfg)
    sup.start()
    _log.info("LHM supervisor started (executable=%s, port=%d)", exe, cfg.port)
    return sup


# ---------------------------------------------------------------------------
# NSSM entry point
# ---------------------------------------------------------------------------


def main() -> int:
    """Console-script entry point (``atfield-service``).

    Picks the config from ``%PROGRAMDATA%\\ATField\\config.toml`` if it
    exists, otherwise falls back to defaults. NSSM invokes this directly.
    """
    from atfield.config import default_state_dir

    sd = default_state_dir()
    cfg_path = sd / DEFAULT_CONFIG_PATH
    return run_service(config_path=cfg_path if cfg_path.exists() else None)


if __name__ == "__main__":
    sys.exit(main())
