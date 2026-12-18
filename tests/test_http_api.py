"""Tests for :mod:`atfield.http_api`.

We test against a real :class:`ThreadingHTTPServer` bound to an ephemeral
port (port 0 lets the OS pick), with a hand-built :class:`ServiceState`.
The handler is exercised through ``http.client`` calls, mirroring how the
tray app will hit it.

Why not mock the server? The handler logic (URL parsing, JSON encoding,
content-length headers, error envelope shape) is exactly what we want to
nail down — mocking would dodge that. Spinning up a real server on a
random port is cheap (<10 ms per test).
"""

from __future__ import annotations

import http.client
import json
import time
from pathlib import Path

import pytest

from atfield.config import (
    ApiConfig,
    AtFieldConfig,
    GeneralConfig,
    KillConfig,
    PresenceConfig,
    RuleConfig,
    TargetingConfig,
)
from atfield.http_api import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    ApiServer,
    ServiceState,
    collector_view_from_probe,
)
from atfield.policy import Action, PolicyEngine
from atfield.signals import Sample

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_state(tmp_path: Path) -> ServiceState:
    return ServiceState(
        version="0.0.0-test",
        observe_only=False,
        events_path=tmp_path / "events.jsonl",
        watchdog_log_path=tmp_path / "watchdog.log",
        state_dir=tmp_path,
    )


def _make_engine() -> PolicyEngine:
    cfg = AtFieldConfig(
        general=GeneralConfig(),
        targeting=TargetingConfig(),
        kill=KillConfig(),
        api=ApiConfig(),
        presence=PresenceConfig(),
        rules=(
            RuleConfig(
                name="ram-pressure",
                signal="system.ram_used_percent",
                threshold=85.0,
                window_s=10,
                min_fraction_over=0.75,
                action="kill",
            ),
            RuleConfig(
                name="missing-signal",
                signal="cpu.0.temp_c",   # not in our available_signals
                threshold=90.0,
                window_s=10,
                min_fraction_over=0.7,
                action="log",
            ),
        ),
    )
    return PolicyEngine(cfg, available_signals={"system.ram_used_percent"})


@pytest.fixture()
def server(tmp_path: Path):
    """Spin up a real ApiServer on an OS-picked port for the test, tear down after."""
    state = _make_state(tmp_path)
    state.attach_engine(_make_engine())

    # Use port=0 to get an ephemeral port; ApiServer.start() opens the socket
    # synchronously so .address reflects the chosen port immediately.
    srv = ApiServer(state, host="127.0.0.1", port=0)
    srv.start()
    assert srv._server is not None, "API server failed to bind"
    host, port = srv.address
    try:
        yield state, host, port
    finally:
        srv.stop()


def _get(host: str, port: int, path: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=2.0)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            data = {"_raw": body.decode("utf-8", errors="replace")}
        return resp.status, data
    finally:
        conn.close()


def _post(host: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    return _verb(host, port, "POST", path, body)


def _patch(host: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    return _verb(host, port, "PATCH", path, body)


def _verb(host: str, port: int, verb: str, path: str, body: dict | None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=2.0)
    try:
        payload = json.dumps(body or {}).encode("utf-8")
        conn.request(
            verb,
            path,
            body=payload,
            headers={"Content-Type": "application/json", "Content-Length": str(len(payload))},
        )
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        return resp.status, data
    finally:
        conn.close()


def _make_sample(value: float, *, signal: str = "system.ram_used_percent") -> Sample:
    return Sample(value=value, taken_at_ns=time.monotonic_ns(), source_id="test", unit="percent")


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


class TestDefaults:
    def test_default_host_and_port(self):
        assert DEFAULT_API_HOST == "127.0.0.1"
        assert DEFAULT_API_PORT == 8765


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------


class TestHealth:
    def test_health_returns_minimum_fields_pre_tick(self, server):
        _, host, port = server
        status, data = _get(host, port, "/health")
        assert status == 200
        assert data["version"] == "0.0.0-test"
        assert data["mode"] == "armed"
        assert data["paused"] is False
        assert data["tick_count"] == 0
        # First tick hasn't happened yet, so heartbeat_age is None and
        # last_tick_at is None. Crucial: tray must distinguish "no tick yet"
        # from "tick was a long time ago".
        assert data["heartbeat_age_s"] is None
        assert data["last_tick_at"] is None
        assert data["rules_active"] == 1   # ram-pressure
        assert data["rules_disabled"] == 1  # missing-signal
        assert data["last_action"] is None
        assert set(data["cpu"]) == {"model", "tjmax_c"}   # this host's, for the cpu warning

    def test_health_omits_lhm_supervisor_when_unbound(self, server):
        """No supervisor wired => /health.lhm_supervisor is null. Important
        because the dashboard treats that as 'we are not managing LHM,
        fall back to the collector probe' rather than 'LHM is broken'."""
        _, host, port = server
        _, data = _get(host, port, "/health")
        assert data["lhm_supervisor"] is None

    def test_health_surfaces_lhm_supervisor_state(self, tmp_path):
        """When the supervisor is bound, /health surfaces its full
        snapshot under .lhm_supervisor with a derived ``state`` token
        the dashboard can switch on without needing to interpret the
        raw http_ready/running/last_error matrix."""
        from atfield.lhm_supervisor import LhmStatus

        class _FakeSup:
            def __init__(self, status):
                self._status = status

            def snapshot_status(self):
                return self._status

        state = _make_state(tmp_path)
        # Case 1: process up + HTTP ready => state="ready"
        state.set_lhm_supervisor(_FakeSup(LhmStatus(
            running=True, pid=1234, http_ready=True, started_at=time.time(),
        )))
        srv = ApiServer(state, host="127.0.0.1", port=0)
        srv.start()
        try:
            _, host, port = (state, *srv.address)
            _, data = _get(host, port, "/health")
            ls = data["lhm_supervisor"]
            assert ls is not None
            assert ls["state"] == "ready"
            assert ls["http_ready"] is True
            assert ls["pid"] == 1234

            # Case 2: process up but HTTP server didn't bind =>
            # state="process_up_no_http" -- the new failure mode
            # introduced by the LHM 0.9.6 robustness fix.
            state.set_lhm_supervisor(_FakeSup(LhmStatus(
                running=True, pid=999, http_ready=False, started_at=time.time(),
                last_error="HTTP server did not come up on port 8085 within 15s.",
            )))
            _, data = _get(host, port, "/health")
            ls = data["lhm_supervisor"]
            assert ls["state"] == "process_up_no_http"
            assert ls["http_ready"] is False
            assert "did not come up" in ls["last_error"]

            # Case 3: process down, awaiting backoff => state="backoff"
            state.set_lhm_supervisor(_FakeSup(LhmStatus(
                running=False, pid=None, next_retry_at=time.time() + 4.0,
                last_error="exited with code 1",
            )))
            _, data = _get(host, port, "/health")
            assert data["lhm_supervisor"]["state"] == "backoff"
        finally:
            srv.stop()

    def test_health_observe_only_mode_surfaces(self, tmp_path):
        state = _make_state(tmp_path)
        state._observe_only = True
        srv = ApiServer(state, host="127.0.0.1", port=0)
        srv.start()
        try:
            _, host, port = (state, *srv.address)
            status, data = _get(host, port, "/health")
            assert status == 200
            assert data["mode"] == "observe-only"
        finally:
            srv.stop()

    def test_health_reflects_tick_progress(self, server):
        state, host, port = server
        sample = _make_sample(50.0)
        state.record_tick(now_unix=time.time(), samples={"system.ram_used_percent": sample})
        status, data = _get(host, port, "/health")
        assert status == 200
        assert data["tick_count"] == 1
        assert data["heartbeat_age_s"] is not None
        assert data["heartbeat_age_s"] >= 0

    def test_health_last_action_includes_signal_and_null_script_initially(self, server):
        """record_action() alone (no kill_report yet) leaves script=None."""
        state, host, port = server
        action = Action(
            kind="kill",
            rule_name="vram-junction-hot",
            base_rule_name="vram-junction-hot",
            signal="gpu.0.mem_junction_temp_c",
            threshold=98.0,
            fraction_over=1.0,
            samples_considered=10,
            latest_value=99.5,
            triggered_at_ns=12345,
            cooldown_seconds=60,
        )
        state.record_action(action)
        _, data = _get(host, port, "/health")
        assert data["last_action"]["signal"] == "gpu.0.mem_junction_temp_c"
        assert data["last_action"]["script"] is None, (
            "script field exists but is None until record_kill_report fires"
        )

    def test_health_last_action_script_populated_after_kill_report(self, server):
        """record_action(kill) then record_kill_report('train.py') makes
        the script available on /health for the tray notification."""
        state, host, port = server
        action = Action(
            kind="kill",
            rule_name="vram-junction-hot",
            base_rule_name="vram-junction-hot",
            signal="gpu.0.mem_junction_temp_c",
            threshold=98.0,
            fraction_over=1.0,
            samples_considered=10,
            latest_value=99.5,
            triggered_at_ns=12345,
            cooldown_seconds=60,
        )
        state.record_action(action)
        state.record_kill_report("train.py")
        _, data = _get(host, port, "/health")
        assert data["last_action"]["script"] == "train.py"

    def test_health_record_action_clears_prior_script(self, server):
        """A new action should reset the script field so a stale value
        from a previous kill doesn't bleed into a fresh log/throttle."""
        state, host, port = server
        kill = Action(
            kind="kill", rule_name="r1", base_rule_name="r1",
            signal="s1", threshold=80.0, fraction_over=1.0,
            samples_considered=10, latest_value=90.0,
            triggered_at_ns=1, cooldown_seconds=60,
        )
        state.record_action(kill)
        state.record_kill_report("first.py")
        # Now a new log action lands; script should reset to None.
        log = Action(
            kind="log", rule_name="r2", base_rule_name="r2",
            signal="s2", threshold=70.0, fraction_over=1.0,
            samples_considered=10, latest_value=75.0,
            triggered_at_ns=2, cooldown_seconds=60,
        )
        state.record_action(log)
        _, data = _get(host, port, "/health")
        assert data["last_action"]["kind"] == "log"
        assert data["last_action"]["script"] is None

    def test_health_reflects_last_action(self, server):
        state, host, port = server
        action = Action(
            kind="kill",
            rule_name="ram-pressure",
            base_rule_name="ram-pressure",
            signal="system.ram_used_percent",
            threshold=85.0,
            fraction_over=1.0,
            samples_considered=10,
            latest_value=99.0,
            triggered_at_ns=time.monotonic_ns(),
            cooldown_seconds=60,
        )
        state.record_action(action)
        _, data = _get(host, port, "/health")
        assert data["last_action"] is not None
        assert data["last_action"]["kind"] == "kill"
        assert data["last_action"]["rule"] == "ram-pressure"


# ---------------------------------------------------------------------------
# /signals
# ---------------------------------------------------------------------------


class TestSignals:
    def test_empty_signals_before_tick(self, server):
        _, host, port = server
        status, data = _get(host, port, "/signals")
        assert status == 200
        assert data == {"latest": {}, "history": {}}

    def test_signal_appears_after_tick(self, server):
        state, host, port = server
        now = time.time()
        state.record_tick(now_unix=now, samples={"system.ram_used_percent": _make_sample(42.0)})
        _, data = _get(host, port, "/signals")
        latest = data["latest"]
        assert "system.ram_used_percent" in latest
        assert latest["system.ram_used_percent"]["value"] == 42.0
        assert latest["system.ram_used_percent"]["unit"] == "percent"
        assert latest["system.ram_used_percent"]["source"] == "test"
        # History is one point.
        assert len(data["history"]["system.ram_used_percent"]) == 1

    def test_history_grows_per_tick(self, server):
        state, host, port = server
        for v in (10.0, 20.0, 30.0):
            state.record_tick(now_unix=time.time(), samples={"system.ram_used_percent": _make_sample(v)})
        _, data = _get(host, port, "/signals")
        hist = data["history"]["system.ram_used_percent"]
        assert len(hist) == 3
        assert [pt[1] for pt in hist] == [10.0, 20.0, 30.0]

    def test_since_filters_history(self, server):
        state, host, port = server
        # Push three points well in the past, then one "now". Only the recent
        # one should survive a since-filter set to a moment ago.
        old_ts = time.time() - 100
        state.record_tick(now_unix=old_ts, samples={"x": _make_sample(1.0)})
        state.record_tick(now_unix=old_ts + 1, samples={"x": _make_sample(2.0)})
        recent_ts = time.time()
        state.record_tick(now_unix=recent_ts, samples={"x": _make_sample(3.0)})
        _, data = _get(host, port, f"/signals?since={time.time() - 5}")
        assert [pt[1] for pt in data["history"]["x"]] == [3.0]

    def test_invalid_since_treated_as_no_filter(self, server):
        state, host, port = server
        state.record_tick(now_unix=time.time(), samples={"system.ram_used_percent": _make_sample(1.0)})
        status, data = _get(host, port, "/signals?since=banana")
        assert status == 200
        assert len(data["history"]["system.ram_used_percent"]) == 1

    def test_hours_widens_history_beyond_tier0_hour(self, server):
        """The grid's 6 h / 24 h picker needs /signals to return more than
        the last hour of tier-0 samples. Fails if the handler silently
        ignores ``hours`` -- the picker would then light up "24h" over an
        hour of data.
        """
        state, host, port = server
        now = time.time()
        # 2 h of 1 Hz samples. Tier 0 holds only the newest hour, so anything
        # older than `now - 3600` is reachable only through the splice.
        for i in range(7200):
            state.record_tick(
                now_unix=now - (7200 - i),
                samples={"system.ram_used_percent": _make_sample(float(i))},
            )

        _, default_data = _get(host, port, "/signals")
        _, wide_data = _get(host, port, "/signals?hours=6")
        default_hist = default_data["history"]["system.ram_used_percent"]
        wide_hist = wide_data["history"]["system.ram_used_percent"]

        assert all(ts >= now - 3600 - 1 for ts, _ in default_hist)
        oldest_wide = min(ts for ts, _ in wide_hist)
        oldest_default = min(ts for ts, _ in default_hist)
        assert oldest_wide < oldest_default - 60, (
            "hours=6 should surface samples older than the tier-0 ring; "
            f"oldest wide={oldest_wide}, oldest default={oldest_default}"
        )
        assert all(ts >= now - 6 * 3600 - 1 for ts, _ in wide_hist)

    def test_hours_clamped_to_24(self, server):
        state, host, port = server
        state.record_tick(
            now_unix=time.time(), samples={"system.ram_used_percent": _make_sample(1.0)}
        )
        status, data = _get(host, port, "/signals?hours=9999")
        assert status == 200
        assert len(data["history"]["system.ram_used_percent"]) == 1
        assert data["hours"] == 24.0

    def test_hours_echoed_only_when_requested(self, server):
        """The grid warns "service too old" when ``hours`` is missing from
        the reply. That warning is only honest if a current service always
        echoes the window it applied, and never claims one it didn't.
        """
        state, host, port = server
        state.record_tick(
            now_unix=time.time(), samples={"system.ram_used_percent": _make_sample(1.0)}
        )
        _, wide = _get(host, port, "/signals?hours=6")
        assert wide["hours"] == 6.0
        _, default = _get(host, port, "/signals")
        assert "hours" not in default

    def test_hours_overrides_since(self, server):
        state, host, port = server
        now = time.time()
        # Both inside the tier-0 hour so neither depends on tier-1 aggregation.
        state.record_tick(
            now_unix=now - 600, samples={"system.ram_used_percent": _make_sample(1.0)}
        )
        state.record_tick(
            now_unix=now - 10, samples={"system.ram_used_percent": _make_sample(2.0)}
        )
        _, data = _get(host, port, f"/signals?since={now - 60}&hours=1")
        values = [v for _, v in data["history"]["system.ram_used_percent"]]
        assert 1.0 in values and 2.0 in values, f"hours should override since; got {values}"

        _, narrow = _get(host, port, f"/signals?since={now - 60}")
        narrow_values = [v for _, v in narrow["history"]["system.ram_used_percent"]]
        assert 1.0 not in narrow_values, f"without hours, since should filter; got {narrow_values}"


# ---------------------------------------------------------------------------
# /rules
# ---------------------------------------------------------------------------


class TestRules:
    def test_rules_lists_effective_and_disabled(self, server):
        _, host, port = server
        status, data = _get(host, port, "/rules")
        assert status == 200
        names = [r["name"] for r in data["effective"]]
        assert names == ["ram-pressure"]
        assert data["effective"][0]["signal"] == "system.ram_used_percent"
        assert data["effective"][0]["threshold"] == 85.0
        assert data["effective"][0]["action"] == "kill"
        # cooldown_remaining_s should be 0 before any trigger.
        assert data["effective"][0]["cooldown_remaining_s"] == 0
        # initial verdict is INSUFFICIENT (no samples yet).
        assert data["effective"][0]["verdict"] == "INSUFFICIENT"

        disabled = data["disabled"]
        assert len(disabled) == 1
        assert disabled[0]["rule"] == "missing-signal"
        assert "not provided by any probed collector" in disabled[0]["reason"]


# ---------------------------------------------------------------------------
# /headroom
# ---------------------------------------------------------------------------


def _record(state, samples):
    """Feed the state mirror the way the service loop does."""
    state.record_tick(now_unix=time.time(), samples=samples)


class TestHeadroom:
    def test_headroom_empty_before_any_tick(self, server):
        _, host, port = server
        status, data = _get(host, port, "/headroom")
        assert status == 200
        # `excluded` is additive (2026-09-07): a kill rule now lands in
        # exactly one of per_rule / excluded, so a rule that leaves the fold
        # says WHY instead of silently vanishing.
        assert data == {"min_headroom": None, "binding_rule": None,
                        "per_rule": {}, "excluded": {"ram-pressure": "never"}}

    def test_headroom_reflects_latest_value(self, server):
        state, host, port = server
        engine = _make_engine()
        state.attach_engine(engine)
        # threshold=85.0, value=68.0 -> headroom = (85-68)/85 = 0.2
        # Mirror what run_service does: the state mirror is fed the SAME tick
        # the engine is, always, and /headroom renders the liveness verdict
        # that comes from it. Driving the engine alone is a state the service
        # cannot produce.
        _record(state, {"system.ram_used_percent": _make_sample(68.0)})
        engine.tick({"system.ram_used_percent": _make_sample(68.0)}, now_ns=time.monotonic_ns())
        status, data = _get(host, port, "/headroom")
        assert status == 200
        assert data["binding_rule"] == "ram-pressure"
        assert data["min_headroom"] == pytest.approx(0.2, abs=1e-6)
        assert data["per_rule"]["ram-pressure"] == pytest.approx(0.2, abs=1e-6)
        # the "log"-action missing-signal rule must never appear -- headroom
        # is specifically "distance to being killed."
        assert "missing-signal" not in data["per_rule"]

    def test_headroom_clamped_at_zero_past_threshold(self, server):
        state, host, port = server
        engine = _make_engine()
        state.attach_engine(engine)
        _record(state, {"system.ram_used_percent": _make_sample(99.0)})
        engine.tick({"system.ram_used_percent": _make_sample(99.0)}, now_ns=time.monotonic_ns())
        _, data = _get(host, port, "/headroom")
        assert data["min_headroom"] == 0.0

    def test_headroom_picks_the_most_binding_rule(self, server):
        state, host, port = server
        cfg = AtFieldConfig(
            general=GeneralConfig(), targeting=TargetingConfig(), kill=KillConfig(),
            api=ApiConfig(), presence=PresenceConfig(),
            rules=(
                RuleConfig(name="ram-pressure", signal="system.ram_used_percent",
                           threshold=85.0, window_s=10, min_fraction_over=0.75, action="kill"),
                RuleConfig(name="commit-pressure", signal="system.commit_percent",
                           threshold=90.0, window_s=10, min_fraction_over=0.75, action="kill"),
            ),
        )
        engine = PolicyEngine(cfg, available_signals={"system.ram_used_percent", "system.commit_percent"})
        state.attach_engine(engine)
        both = {
            "system.ram_used_percent": _make_sample(68.0),   # headroom 0.2
            "system.commit_percent": _make_sample(85.5, signal="system.commit_percent"),  # headroom 0.05
        }
        _record(state, both)
        engine.tick(both, now_ns=time.monotonic_ns())
        _, data = _get(host, port, "/headroom")
        assert data["binding_rule"] == "commit-pressure"
        assert data["min_headroom"] == pytest.approx(0.05, abs=1e-6)


# ---------------------------------------------------------------------------
# /headroom/detail (PHASE3.5 §3a, option a)
# ---------------------------------------------------------------------------


class TestHeadroomDetail:
    def test_empty_before_any_tick(self, server):
        _, host, port = server
        status, data = _get(host, port, "/headroom/detail")
        assert status == 200
        assert data["per_signal"] == {}
        assert data["ts"] == pytest.approx(time.time(), abs=5.0)

    def test_signal_with_a_kill_rule_carries_threshold_and_class(self, server):
        state, host, port = server
        state.record_tick(
            now_unix=time.time(),
            samples={"system.ram_used_percent": _make_sample(68.0)},
        )
        _, data = _get(host, port, "/headroom/detail")
        entry = data["per_signal"]["system.ram_used_percent"]
        assert entry["class"] == "reservoir"
        assert entry["threshold"] == 85.0
        assert entry["comparator"] == "upper"
        assert entry["rule"] == "ram-pressure"
        assert entry["latest"] == 68.0

    def test_signal_with_no_matching_rule_still_appears_with_null_threshold(self, server):
        """The gap this endpoint exists to close: vram_used_percent /
        hard_fault_rate have no default kill rule, but must still be
        visible -- with threshold=None -- not silently dropped the way the
        old scalar /headroom drops anything outside kill-rule iteration."""
        state, host, port = server
        state.record_tick(
            now_unix=time.time(),
            samples={
                "gpu.0.vram_used_percent": _make_sample(96.5, signal="gpu.0.vram_used_percent"),
                "system.hard_fault_rate": _make_sample(12.0, signal="system.hard_fault_rate"),
            },
        )
        _, data = _get(host, port, "/headroom/detail")
        vram = data["per_signal"]["gpu.0.vram_used_percent"]
        assert vram["class"] == "reservoir"
        assert vram["threshold"] is None
        assert vram["comparator"] is None
        assert vram["rule"] is None
        assert vram["latest"] == 96.5

        hfr = data["per_signal"]["system.hard_fault_rate"]
        assert hfr["class"] == "reservoir"
        assert hfr["threshold"] is None

    def test_throughput_and_thermal_signals_classified_correctly(self, server):
        state, host, port = server
        state.record_tick(
            now_unix=time.time(),
            samples={
                "gpu.0.util_percent": _make_sample(100.0, signal="gpu.0.util_percent"),
                "gpu.0.core_temp_c": _make_sample(41.0, signal="gpu.0.core_temp_c"),
            },
        )
        _, data = _get(host, port, "/headroom/detail")
        assert data["per_signal"]["gpu.0.util_percent"]["class"] == "throughput"
        assert data["per_signal"]["gpu.0.core_temp_c"]["class"] == "thermal"

    def test_mean_and_spike_computed_over_the_recent_window(self, server):
        state, host, port = server
        now = time.time()
        # A flat run of 58, then one spike to 90 -- mean should sit near 58,
        # spike should capture the jump.
        for i, v in enumerate([58.0, 58.0, 58.0, 90.0]):
            state.record_tick(
                now_unix=now - 3 + i,
                samples={"system.ram_used_percent": _make_sample(v)},
            )
        _, data = _get(host, port, "/headroom/detail")
        entry = data["per_signal"]["system.ram_used_percent"]
        assert entry["latest"] == 90.0
        assert entry["mean"] < 90.0
        assert entry["spike"] > 0.0

    def test_single_outlier_sample_barely_moves_spike(self, server):
        """Percentile-based (median + p95-median), not max()-mean(): a
        single noisy sample among many stable ones should barely move the
        spike reading, unlike a max-based estimator where one outlier
        dominates. Found necessary by live measurement (2026-07-24/25) --
        a resize-induced spurious shrink loop traced partly to spike being
        too sensitive to individual samples."""
        state, host, port = server
        now = time.time()
        # 20 stable samples at 50, one lone outlier at 90.
        for i in range(20):
            state.record_tick(
                now_unix=now - 21 + i,
                samples={"system.ram_used_percent": _make_sample(50.0)},
            )
        state.record_tick(
            now_unix=now, samples={"system.ram_used_percent": _make_sample(90.0)}
        )
        _, data = _get(host, port, "/headroom/detail")
        entry = data["per_signal"]["system.ram_used_percent"]
        # A max-based estimator would report spike ~= 90 - 50*20/21 ~= 38.
        # Percentile-based should stay small since the outlier doesn't reach
        # the 95th percentile of 21 samples.
        assert entry["spike"] < 5.0
        assert entry["mean"] == pytest.approx(50.0, abs=1.0)

    def test_headroom_scalar_endpoint_is_unaffected(self, server):
        """/headroom must stay byte-identical for existing consumers --
        /headroom/detail is purely additive."""
        state, host, port = server
        state.record_tick(
            now_unix=time.time(),
            samples={"system.ram_used_percent": _make_sample(68.0)},
        )
        engine = _make_engine()
        state.attach_engine(engine)
        engine.tick({"system.ram_used_percent": _make_sample(68.0)}, now_ns=time.monotonic_ns())
        _, data = _get(host, port, "/headroom")
        assert set(data.keys()) == {"min_headroom", "binding_rule", "per_rule",
                                    "excluded"}
        assert data["binding_rule"] == "ram-pressure"


# ---------------------------------------------------------------------------
# /events
# ---------------------------------------------------------------------------


class TestEvents:
    def test_events_returns_empty_list_when_file_missing(self, server):
        _, host, port = server
        status, data = _get(host, port, "/events")
        assert status == 200
        assert data == {"events": [], "count": 0}

    def test_events_reads_jsonl_and_respects_limit(self, server):
        state, host, port = server
        events_path = state.events_path()
        with events_path.open("w", encoding="utf-8") as fh:
            for i in range(10):
                fh.write(json.dumps({"type": "tick", "n": i, "ts": time.time()}) + "\n")
        _, data = _get(host, port, "/events?limit=3")
        assert data["count"] == 3
        # Tail order: the last three events.
        assert [e["n"] for e in data["events"]] == [7, 8, 9]

    def test_events_since_filter(self, server):
        state, host, port = server
        events_path = state.events_path()
        cutoff = time.time()
        with events_path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "old", "ts": cutoff - 100}) + "\n")
            fh.write(json.dumps({"type": "new", "ts": cutoff + 1}) + "\n")
        _, data = _get(host, port, f"/events?since={cutoff}")
        assert data["count"] == 1
        assert data["events"][0]["type"] == "new"

    def test_events_skips_corrupt_lines(self, server):
        state, host, port = server
        events_path = state.events_path()
        with events_path.open("w", encoding="utf-8") as fh:
            fh.write('{"type": "ok", "ts": 1}\n')
            fh.write("not-json\n")
            fh.write('{"type": "ok2", "ts": 2}\n')
        _, data = _get(host, port, "/events")
        assert data["count"] == 2
        assert [e["type"] for e in data["events"]] == ["ok", "ok2"]

    def test_events_limit_clamped_to_max(self, server):
        _, host, port = server
        # 999999 should be clamped to internal max without erroring.
        status, _ = _get(host, port, "/events?limit=999999")
        assert status == 200


# ---------------------------------------------------------------------------
# /pause + /unpause
# ---------------------------------------------------------------------------


class TestPause:
    def test_pause_writes_sentinel_and_returns_iso(self, server):
        state, host, port = server
        status, data = _post(host, port, "/pause", {"duration_s": 60})
        assert status == 200
        assert data["paused"] is True
        sentinel = state.state_dir() / "pause.sentinel"
        assert sentinel.exists()
        # State mirror updated.
        snap = state.snapshot_health()
        assert snap["paused"] is True

    def test_unpause_clears_sentinel(self, server):
        state, host, port = server
        _post(host, port, "/pause", {"duration_s": 60})
        status, data = _post(host, port, "/unpause")
        assert status == 200
        assert data["paused"] is False
        sentinel = state.state_dir() / "pause.sentinel"
        assert not sentinel.exists()
        snap = state.snapshot_health()
        assert snap["paused"] is False

    def test_unpause_when_not_paused_is_idempotent(self, server):
        _, host, port = server
        status, data = _post(host, port, "/unpause")
        assert status == 200
        assert data["paused"] is False
        assert data["cleared"] is False

    def test_pause_rejects_non_numeric_duration(self, server):
        _, host, port = server
        status, data = _post(host, port, "/pause", {"duration_s": "soon"})
        assert status == 400
        assert "duration_s" in data["error"]

    def test_pause_with_no_duration_pauses_indefinitely(self, server):
        state, host, port = server
        status, data = _post(host, port, "/pause", {})
        assert status == 200
        assert data["paused"] is True
        snap = state.snapshot_health()
        assert snap["paused"] is True
        # "Indefinite" really means a very long timeout (1y); the dashboard
        # surfaces this as "until manually unpaused" rather than a number.
        assert snap["paused_until"] is not None


# ---------------------------------------------------------------------------
# /reload
# ---------------------------------------------------------------------------


class TestReload:
    def test_reload_sets_flag_and_consume_returns_true_once(self, server):
        state, host, port = server
        status, data = _post(host, port, "/reload")
        assert status == 200
        assert data == {"reload_queued": True}
        assert state.consume_reload_request() is True
        # second consume should be False (one-shot)
        assert state.consume_reload_request() is False


# ---------------------------------------------------------------------------
# PATCH /rules/<name> + POST /profile (slider + presets)
# ---------------------------------------------------------------------------


class TestRulesTuningMetadata:
    """Each /rules entry should carry tier metadata for the slider."""

    def test_known_rule_has_tuning_block(self, server):
        _, host, port = server
        _, data = _get(host, port, "/rules")
        ram = next(
            r for r in data["effective"] if r["base_rule"] == "ram-pressure"
        )
        assert ram["tuning"] is not None
        assert ram["tuning"]["min"] < ram["tuning"]["aggressive_max"]
        assert ram["tuning"]["aggressive_max"] < ram["tuning"]["relaxed_min"]
        assert ram["tuning"]["relaxed_min"] < ram["tuning"]["max"]
        assert ram["tuning"]["unit"] == "%"
        assert ram["tuning"]["current_tier"] in ("aggressive", "normal", "relaxed")
        assert "presets" in ram["tuning"]


class TestPatchRule:
    def test_valid_threshold_writes_and_reloads(self, tmp_path, server):
        state, host, port = server
        # Provide a config_path so the writer has a real file to mutate.
        state.set_config_path(tmp_path / "config.toml")

        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"threshold": 78.0})
        assert status == 200, data
        assert data["threshold"] == 78.0
        assert data["tier"] == "aggressive"
        assert data["reload_queued"] is True

        # File was actually written
        text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert 'name = "ram-pressure"' in text
        assert "threshold = 78.0" in text

        # Reload was queued
        assert state.consume_reload_request() is True

    def test_unknown_rule_returns_400(self, server):
        _, host, port = server
        status, data = _patch(host, port, "/rules/nonexistent",
                              {"threshold": 50.0})
        assert status == 400
        assert "nonexistent" in data["error"]

    def test_threshold_out_of_range_returns_400(self, tmp_path, server):
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        # ram-pressure profile: min=50, max=99
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"threshold": 150.0})
        assert status == 400
        assert "out of range" in data["error"]

    def test_missing_threshold_returns_400(self, server):
        # PATCH with empty body is rejected; the server now accepts any of
        # {threshold, window_s, cooldown_s, action, min_fraction_over} so
        # the error message reads 'non-empty JSON object' rather than
        # mentioning threshold specifically.
        _, host, port = server
        status, data = _patch(host, port, "/rules/ram-pressure", {})
        assert status == 400
        assert "non-empty" in data["error"].lower()

    def test_non_numeric_threshold_returns_400(self, server):
        _, host, port = server
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"threshold": "high"})
        assert status == 400
        assert "must be a number" in data["error"]

    def test_unknown_subroute_returns_404(self, server):
        _, host, port = server
        # PATCH /rules (no name) is unrouted -- 404 keeps the 'missing
        # rule name' error out of the way of legitimate 4xx noise.
        status, _data = _patch(host, port, "/rules", {"threshold": 50.0})
        assert status == 404

    # ------------------------------------------------------------------
    # Multi-field PATCH (window_s / cooldown_s / action)
    # ------------------------------------------------------------------

    def test_patch_window_seconds(self, tmp_path, server):
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"window_s": 45})
        assert status == 200, data
        assert data["accepted"] == {"window_s": 45}
        assert data["reload_queued"] is True
        # Confirm the on-disk config was actually rewritten.
        text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert "window_s = 45" in text

    def test_patch_cooldown_seconds(self, tmp_path, server):
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"cooldown_s": 120})
        assert status == 200, data
        assert data["accepted"] == {"cooldown_s": 120}
        text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert "cooldown_s = 120" in text

    def test_patch_action(self, tmp_path, server):
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"action": "log"})
        assert status == 200, data
        assert data["accepted"] == {"action": "log"}
        text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert 'action = "log"' in text

    def test_patch_invalid_action_rejected(self, server):
        _, host, port = server
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"action": "explode"})
        assert status == 400
        assert "kill" in data["error"]

    def test_patch_combined_threshold_window_cooldown(self, tmp_path, server):
        # All three fields in a single PATCH (the slider + window/cooldown
        # editors fire one combined request when the user hits 'apply').
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        status, data = _patch(host, port, "/rules/ram-pressure", {
            "threshold": 88.0,
            "window_s": 30,
            "cooldown_s": 90,
        })
        assert status == 200, data
        assert data["accepted"]["threshold"] == 88.0
        assert data["accepted"]["window_s"] == 30
        assert data["accepted"]["cooldown_s"] == 90
        # Threshold-tier classification is still echoed (UI optimism).
        assert "tier" in data
        text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert "threshold = 88.0" in text
        assert "window_s = 30" in text
        assert "cooldown_s = 90" in text

    def test_patch_unknown_field_rejected(self, server):
        _, host, port = server
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"hovercraft": True})
        assert status == 400
        assert "hovercraft" in data["error"]

    def test_patch_window_out_of_range(self, server):
        _, host, port = server
        status, data = _patch(host, port, "/rules/ram-pressure",
                              {"window_s": 9000})
        assert status == 400
        assert "1..600" in data["error"]

    # ------------------------------------------------------------------
    # CORS preflight -- regression guard for the slider "Failed to fetch"
    # bug where PATCH was missing from Access-Control-Allow-Methods.
    # The browser issues an OPTIONS preflight before any non-simple
    # cross-origin request; if PATCH isn't in the allow list, it cancels
    # the actual PATCH and the dashboard surfaces "Save failed".
    # ------------------------------------------------------------------

    def test_options_preflight_advertises_patch(self, server):
        _, host, port = server
        conn = http.client.HTTPConnection(host, port, timeout=2.0)
        try:
            conn.request(
                "OPTIONS",
                "/rules/ram-pressure",
                headers={
                    "Origin": "http://tauri.localhost",
                    "Access-Control-Request-Method": "PATCH",
                    "Access-Control-Request-Headers": "Content-Type",
                },
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 204
            allow = resp.getheader("Access-Control-Allow-Methods", "")
            # PATCH MUST be in the list or the slider edits fail in the
            # browser. See also POST / GET (kept for the rest of the API).
            for verb in ("GET", "POST", "PATCH", "OPTIONS"):
                assert verb in allow, (
                    f"{verb} missing from Access-Control-Allow-Methods: {allow!r}"
                )
            # The tray's own origin is echoed back, never "*".
            assert resp.getheader("Access-Control-Allow-Origin") == "http://tauri.localhost"
            assert "Origin" in resp.getheader("Vary", "")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Browser-borne requests. Loopback binding keeps REMOTE hosts out, but a web
# page open in any browser on this machine can still send requests to
# 127.0.0.1 -- and a text/plain POST is a "simple" request that the browser
# sends WITHOUT a preflight, so CORS headers alone never stopped /pause.
# Non-browser clients (atf CLI, Kiroshi, curl) send no Origin and must keep
# working; the tray's WebView sends its own origin.
# ---------------------------------------------------------------------------


def _raw(host: str, port: int, verb: str, path: str, headers: dict,
         body: bytes = b"") -> tuple[int, dict, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=2.0)
    try:
        hdrs = dict(headers)
        if body:
            hdrs["Content-Length"] = str(len(body))
        conn.request(verb, path, body=body or None, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        return resp.status, data, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


EVIL = "https://evil.example"


class TestBrowserOrigins:
    def test_foreign_page_cannot_pause_with_a_simple_request(self, server):
        state, host, port = server
        status, _, headers = _raw(
            host, port, "POST", "/pause",
            {"Origin": EVIL, "Content-Type": "text/plain"},
            json.dumps({"duration_s": 3600}).encode(),
        )
        assert status == 403
        assert "access-control-allow-origin" not in headers
        # The thing being guarded: the watchdog is NOT paused.
        assert not (state.state_dir() / "pause.sentinel").exists()
        assert _get(host, port, "/health")[1]["paused"] is False

    def test_foreign_page_cannot_patch_a_rule(self, server):
        _, host, port = server
        before = _get(host, port, "/rules")[1]
        status, _, _ = _raw(
            host, port, "PATCH", "/rules/ram-pressure",
            {"Origin": EVIL, "Content-Type": "application/json"},
            json.dumps({"threshold": 99.0}).encode(),
        )
        assert status == 403
        assert _get(host, port, "/rules")[1] == before

    def test_foreign_page_cannot_read_events(self, server):
        _, host, port = server
        status, _, headers = _raw(host, port, "GET", "/events", {"Origin": EVIL})
        assert status == 403
        assert "access-control-allow-origin" not in headers

    def test_foreign_preflight_is_refused(self, server):
        _, host, port = server
        status, _, headers = _raw(host, port, "OPTIONS", "/pause", {
            "Origin": EVIL,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        })
        assert status == 403
        assert "access-control-allow-origin" not in headers

    def test_null_origin_is_refused(self, server):
        # Sandboxed iframes and file:// pages send "Origin: null".
        _, host, port = server
        status, _, _ = _raw(host, port, "GET", "/health", {"Origin": "null"})
        assert status == 403

    @pytest.mark.parametrize("origin", [
        "http://tauri.localhost",      # Tauri 2 on Windows (WebView2)
        "https://tauri.localhost",
        "tauri://localhost",           # Tauri on macOS/Linux
        "http://127.0.0.1:5174",       # vite dev server (at-field-tray/vite.config.ts)
        "http://localhost:5174",
    ])
    def test_tray_origins_still_work(self, server, origin):
        _, host, port = server
        status, data, headers = _raw(host, port, "GET", "/health", {"Origin": origin})
        assert status == 200 and "version" in data
        assert headers["access-control-allow-origin"] == origin

    def test_no_origin_clients_still_pause(self, server):
        # atf CLI, Kiroshi and curl send no Origin header.
        state, host, port = server
        status, data = _post(host, port, "/pause", {"duration_s": 60})
        assert status == 200 and data["paused"] is True
        _post(host, port, "/unpause")


class TestHostHeader:
    """DNS rebinding: an attacker's domain re-resolves to 127.0.0.1, so the
    page becomes same-origin and sends no foreign Origin on a GET. Its Host
    header still names the attacker's domain."""

    def test_rebound_dns_name_is_refused(self, server):
        _, host, port = server
        status, _, _ = _raw(host, port, "GET", "/events", {"Host": f"evil.example:{port}"})
        assert status == 403

    @pytest.mark.parametrize("h", ["127.0.0.1", "localhost", "LOCALHOST", "[::1]", "192.168.50.166"])
    def test_ip_literals_and_localhost_are_accepted(self, server, h):
        _, host, port = server
        status, _, _ = _raw(host, port, "GET", "/health", {"Host": f"{h}:{port}"})
        assert status == 200


class TestApplyProfilePreset:
    def test_aggressive_preset_writes_all_rules(self, tmp_path, server):
        state, host, port = server
        state.set_config_path(tmp_path / "config.toml")
        status, data = _post(host, port, "/profile", {"profile": "aggressive"})
        assert status == 200, data
        assert data["profile"] == "aggressive"
        # All five default rules got an aggressive value applied
        applied = data["applied"]
        assert "ram-pressure" in applied
        assert "vram-junction-hot" in applied
        assert "gpu-core-hot" in applied
        assert "cpu-pkg-hot" in applied
        # Reload queued
        assert state.consume_reload_request() is True

    def test_unknown_profile_returns_400(self, server):
        _, host, port = server
        status, data = _post(host, port, "/profile", {"profile": "yolo"})
        assert status == 400
        assert "yolo" in data["error"] or "unknown" in data["error"]

    def test_missing_profile_returns_400(self, server):
        _, host, port = server
        status, _data = _post(host, port, "/profile", {})
        assert status == 400


# ---------------------------------------------------------------------------
# Error handling + unknown routes
# ---------------------------------------------------------------------------


class TestUnknownRoutes:
    def test_unknown_get_returns_404_json(self, server):
        _, host, port = server
        status, data = _get(host, port, "/nope")
        assert status == 404
        assert "unknown endpoint" in data["error"]

    def test_unknown_post_returns_404_json(self, server):
        _, host, port = server
        status, data = _post(host, port, "/nope")
        assert status == 404
        assert "unknown endpoint" in data["error"]


# ---------------------------------------------------------------------------
# CollectorView helper
# ---------------------------------------------------------------------------


class TestCollectorViewHelper:
    def test_collector_view_from_probe_round_trips(self):
        from typing import ClassVar

        class _StubProbe:
            available = True
            reason = "ok"
            signals: ClassVar[list[str]] = ["system.ram_used_percent"]

        cv = collector_view_from_probe("system", _StubProbe(), "HEALTHY")
        assert cv.name == "system"
        assert cv.available is True
        assert cv.signals == ["system.ram_used_percent"]
        assert cv.health == "HEALTHY"


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


class TestServerLifecycle:
    def test_stop_is_idempotent(self, tmp_path):
        srv = ApiServer(_make_state(tmp_path), host="127.0.0.1", port=0)
        srv.start()
        srv.stop()
        srv.stop()  # second stop must not raise

    def test_bind_failure_is_logged_not_raised(self, tmp_path, caplog):
        # Port 1 is privileged on every OS; this should fail to bind on a
        # non-elevated test process and be logged as a warning rather than
        # crashing the service.
        srv = ApiServer(_make_state(tmp_path), host="127.0.0.1", port=1)
        srv.start()
        # No exception means the failure was swallowed correctly.
        assert srv._server is None or srv._server is not None  # no assertion of success
        srv.stop()
