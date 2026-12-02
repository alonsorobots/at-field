"""The tray can graph a warned process's memory (0.4.38): MemWatch keeps a
bounded local history and GET /memwatch serves it."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from atfield.memwatch import MemWatch  # noqa: E402
from tests.test_http_api import _get, server  # noqa: E402,F401  (fixture)

GB = 1024 ** 3


def _w(procs, **kw):
    return MemWatch(reader=lambda pid: procs.get(pid), **kw)


def _flag(w, pid, t=0.0):
    w.flag(pid=pid, name="python.exe", rule="process-rss-cap", signal="process.rss_bytes",
           threshold=32.0 * GB, now_unix=t)


def test_history_accumulates_and_is_served_per_pid():
    procs = {42: {"name": "python.exe", "create_time": 1.0, "rss_bytes": 33 * GB,
                  "private_bytes": 10 * GB}}
    w = _w(procs)
    _flag(w, 42)
    w.maybe_sample(0.0)                       # new pid: sampled at once
    procs[42]["rss_bytes"] = 35 * GB
    w.maybe_sample(30.0)                      # not due (60 s cadence)
    w.maybe_sample(61.0)
    snap = w.snapshot(42)
    (p,) = snap["procs"]
    assert p["pid"] == 42 and p["threshold"] == 32.0 * GB and p["watched"] is True
    assert p["points"] == [[0.0, 33 * GB, 10 * GB], [61.0, 35 * GB, 10 * GB]]
    assert w.snapshot(7)["procs"] == []


def test_nothing_watched_means_no_reads():
    calls = []
    w = MemWatch(reader=lambda pid: calls.append(pid))
    for t in range(0, 600, 1):
        w.maybe_sample(float(t))
    assert calls == []


def test_an_exited_process_keeps_its_trend_but_is_no_longer_watched():
    procs = {42: {"name": "python.exe", "create_time": 1.0, "rss_bytes": GB, "private_bytes": None}}
    w = _w(procs)
    _flag(w, 42)
    w.maybe_sample(0.0)
    del procs[42]
    w.maybe_sample(120.0)
    (p,) = w.snapshot(42)["procs"]
    assert p["watched"] is False and len(p["points"]) == 1


def test_history_is_bounded_in_points_and_processes():
    procs = {pid: {"name": "x", "create_time": 1.0, "rss_bytes": pid, "private_bytes": None}
             for pid in range(1, 30)}
    w = _w(procs, max_pids=8, hist_points=5, hist_pids=4)
    for pid in range(1, 9):
        _flag(w, pid)
    for t in range(0, 20):
        w.sample(float(t * 60))
    snap = w.snapshot()
    assert len(snap["procs"]) == 4
    assert all(len(p["points"]) == 5 for p in snap["procs"])


def test_a_recycled_pid_starts_a_fresh_history():
    procs = {42: {"name": "a.exe", "create_time": 1.0, "rss_bytes": 5, "private_bytes": None}}
    w = _w(procs)
    _flag(w, 42)
    w.sample(0.0)
    procs[42] = {"name": "b.exe", "create_time": 99.0, "rss_bytes": 7, "private_bytes": None}
    w.sample(60.0)                               # recycled: dropped from the watch
    w.flag(pid=42, name="b.exe", rule="r", signal="process.rss_bytes", threshold=1.0,
           now_unix=70.0, create_time=99.0)
    w.sample(80.0)
    (p,) = w.snapshot(42)["procs"]
    assert p["name"] == "b.exe" and p["points"] == [[80.0, 7, None]]


def test_get_memwatch_endpoint(server):  # noqa: F811
    state, host, port = server
    status, body = _get(host, port, "/memwatch")
    assert status == 200 and body["procs"] == []          # no MemWatch attached yet
    procs = {42: {"name": "python.exe", "create_time": 1.0, "rss_bytes": 33 * GB,
                  "private_bytes": None}}
    w = _w(procs)
    _flag(w, 42)
    w.maybe_sample(5.0)
    state.memwatch = w
    status, body = _get(host, port, "/memwatch?pid=42")
    assert status == 200
    assert body["procs"][0]["points"] == [[5.0, 33 * GB, None]]
    status, body = _get(host, port, "/memwatch?pid=9")
    assert status == 200 and body["procs"] == []
