"""A memory warning names its process, and that process's memory rides telemetry (0.4.37).

2026-12-01: a trainer's working set climbed 32 -> 95 GB over hours on Chronos.
The hub got one `process-rss-cap` warning per 30 min, each with NO pid (a
warn-only report has no kill_root), so it could neither say which process nor
draw its trend. Now:

* every kill/warning webhook carries ``offender: {pid, name}``;
* a process a MEMORY rule named is watched (bounded) and each telemetry row
  carries its RSS / private bytes under ``detail.procs``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from atfield import reporter, service  # noqa: E402
from atfield.actuator import RSS_CAP_RULE, KillReport  # noqa: E402
from atfield.memwatch import MemWatch, is_memory_signal  # noqa: E402
from atfield.policy import Action  # noqa: E402
from tests.test_idle_host_telemetry import HUB, _manifest, _samples, _sent  # noqa: E402

GB = 1024 ** 3


def _cap_action(rss=34.4 * GB):
    return Action(kind="log", rule_name=RSS_CAP_RULE, base_rule_name=RSS_CAP_RULE,
                  signal="process.rss_bytes", threshold=float(32 * GB), fraction_over=1.0,
                  samples_considered=1, latest_value=float(rss), triggered_at_ns=0,
                  cooldown_seconds=0, notify=True)


def _warn_report(pid=4242, name="python.exe"):
    return KillReport(action=_cap_action(), offender_pid=pid, kill_root=None,
                      offender_name=name, skipped_reason="warn only")


def test_a_warn_only_report_names_its_process_on_the_webhook(tmp_path, monkeypatch):
    out = _sent(monkeypatch)
    sd = _manifest(tmp_path, "w1", HUB)
    rep = _warn_report()
    reporter.report_kill(sd, action=rep.action, report=rep)
    assert out, "nothing posted"
    payload = out[0][1]
    assert payload["kill_root"] is None
    assert payload["offender"] == {"pid": 4242, "name": "python.exe"}, payload
    json.dumps(payload)                              # still valid JSON


def test_a_report_that_names_no_process_sends_offender_none(tmp_path, monkeypatch):
    out = _sent(monkeypatch)
    sd = _manifest(tmp_path, "w1", HUB)
    rep = KillReport(action=_cap_action(), offender_pid=None, kill_root=None)
    reporter.report_kill(sd, action=rep.action, report=rep)
    assert out[0][1]["offender"] is None


def test_only_memory_signals_are_watched():
    for s in ("process.rss_bytes", "system.ram_used_percent", "system.commit_percent",
              "system.swap_used_percent"):
        assert is_memory_signal(s), s
    for s in ("gpu.0.vram_used_percent", "system.cpu_package_temp_c", "gpu.0.core_temp_c", None):
        assert not is_memory_signal(s), s


def _reader(table):
    return lambda pid: table.get(pid)


def test_a_flagged_process_is_sampled_until_it_exits():
    procs = {4242: {"name": "python.exe", "create_time": 100.0,
                    "rss_bytes": 40 * GB, "private_bytes": 12 * GB}}
    w = MemWatch(reader=_reader(procs))
    service._watch_memory(w, _warn_report())
    rows = w.sample(1000.0)
    assert [r["pid"] for r in rows] == [4242]
    assert rows[0]["rss_bytes"] == 40 * GB and rows[0]["private_bytes"] == 12 * GB
    assert rows[0]["rule"] == RSS_CAP_RULE and rows[0]["threshold"] == float(32 * GB)
    assert rows[0]["signal"] == "process.rss_bytes"
    del procs[4242]                                  # it exited
    assert w.sample(1060.0) == [] and w.watched() == []


def test_a_recycled_pid_is_not_followed():
    procs = {7: {"name": "a.exe", "create_time": 100.0, "rss_bytes": 1, "private_bytes": None}}
    w = MemWatch(reader=_reader(procs))
    w.flag(pid=7, name="a.exe", rule="r", signal="process.rss_bytes", threshold=1.0,
           now_unix=0.0)
    assert len(w.sample(10.0)) == 1                  # learns create_time 100
    procs[7] = {"name": "b.exe", "create_time": 999.0, "rss_bytes": 1, "private_bytes": None}
    assert w.sample(20.0) == [] and w.watched() == []


def test_the_watch_list_is_bounded_and_expires():
    procs = {p: {"name": "x", "create_time": 1.0, "rss_bytes": p, "private_bytes": None}
             for p in range(1, 20)}
    w = MemWatch(max_pids=3, ttl_s=100.0, reader=_reader(procs))
    for p in range(1, 10):
        w.flag(pid=p, name="x", rule="r", signal="process.rss_bytes", threshold=1.0,
               now_unix=float(p))
    assert w.watched() == [7, 8, 9]                  # newest-flagged kept
    assert [r["pid"] for r in w.sample(105.0)] == [7, 8, 9]
    assert [r["pid"] for r in w.sample(108.5)] == [9]


def test_a_non_memory_kill_is_not_watched():
    w = MemWatch(reader=_reader({5: {"name": "x", "create_time": 1.0, "rss_bytes": 1,
                                     "private_bytes": None}}))
    a = Action(kind="kill", rule_name="cpu-pkg-hot", base_rule_name="cpu-pkg-hot",
               signal="system.cpu_package_temp_c", threshold=90.0, fraction_over=1.0,
               samples_considered=1, latest_value=91.0, triggered_at_ns=0, cooldown_seconds=0)
    service._watch_memory(w, KillReport(action=a, offender_pid=5, kill_root=None))
    assert w.watched() == []


def test_the_telemetry_row_carries_procs_only_when_some_are_watched(tmp_path, monkeypatch):
    out = _sent(monkeypatch)
    sd = _manifest(tmp_path, "w1", HUB)
    s = _samples()
    p = reporter.TelemetryPinger(60.0)
    row = [{"pid": 4242, "name": "python.exe", "rss_bytes": 40 * GB, "private_bytes": None,
            "rule": RSS_CAP_RULE, "signal": "process.rss_bytes", "threshold": 32.0 * GB,
            "ts": 1.0}]
    assert p.maybe_report(sd, s, credible=set(s), now_unix=1_790_000_000.0,
                          procs_fn=lambda now: row)
    detail = json.loads(out[-1][1]["detail"])
    assert detail["procs"] == row
    p2 = reporter.TelemetryPinger(60.0)
    assert p2.maybe_report(sd, s, credible=set(s), now_unix=1_790_000_100.0,
                           procs_fn=lambda now: [])
    assert "procs" not in json.loads(out[-1][1]["detail"])
    # a sampler that raises must not cost the row
    p3 = reporter.TelemetryPinger(60.0)
    assert p3.maybe_report(sd, s, credible=set(s), now_unix=1_790_000_200.0,
                           procs_fn=lambda now: 1 / 0)
