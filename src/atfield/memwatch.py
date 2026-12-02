"""Per-process memory TREND for every process a memory rule flagged (0.4.37).

A memory warning used to leave the host as ONE number: "process-rss-cap,
34.4 GB". On 2026-12-01 a trainer's working set climbed 32 -> 95 GB over hours
(Windows kept a memory-mapped file resident) and Chronos reached 87.8 % RAM;
the hub had a warning every 30 min and no way to show the climb.

So a process named by a memory rule (the per-process RSS cap, or a RAM /
commit / swap rule's offender) is WATCHED: once a minute its RSS and private
bytes ride the telemetry row (``procs`` in its ``detail``), which the hub
records with its fleet snapshot. Bounded: at most ``max_pids`` processes, each
forgotten when it exits (pid + create_time, so a recycled pid is not followed)
or ``ttl_s`` after it was last flagged.

Sampling happens only when the telemetry row is built (once a minute) and
costs one psutil call per watched process -- never a process-table walk.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Callable

__all__ = ["MemWatch", "is_memory_signal"]

#: Signals whose rule names a PROCESS for memory: the per-process cap, and the
#: system memory reservoirs a pressure rule picks an offender for.
_MEMORY_MARKERS = ("process.rss", "ram_", "commit", "swap", "pagefile")


def is_memory_signal(signal: str | None) -> bool:
    s = str(signal or "")
    return "vram" not in s and any(m in s for m in _MEMORY_MARKERS)


@dataclass
class _Watched:
    pid: int
    name: str
    create_time: float | None
    rule: str
    signal: str
    threshold: float | None
    flagged_at: float


def _psutil_reader(pid: int) -> dict[str, Any] | None:
    """{name, create_time, rss_bytes, private_bytes} or None when gone/denied."""
    try:
        import psutil  # type: ignore
        p = psutil.Process(pid)
        with p.oneshot():
            mi = p.memory_info()
            ct = p.create_time()
            name = p.name()
        # Windows: `private` is the process's private commit (what pagefile-pressure
        # counts). Elsewhere there is no cheap equivalent; None, never a guess.
        priv = getattr(mi, "private", None) if sys.platform == "win32" else None
        return {"name": name, "create_time": ct, "rss_bytes": int(mi.rss),
                "private_bytes": None if priv is None else int(priv)}
    except Exception:  # noqa: BLE001 -- gone, denied, or psutil missing: not watched
        return None


class MemWatch:
    def __init__(self, *, max_pids: int = 8, ttl_s: float = 6 * 3600.0,
                 reader: Callable[[int], dict[str, Any] | None] = _psutil_reader) -> None:
        self.max_pids = int(max_pids)
        self.ttl_s = float(ttl_s)
        self._read = reader
        self._by_pid: dict[int, _Watched] = {}

    def flag(self, *, pid: int | None, name: str | None, rule: str | None,
             signal: str | None, threshold: float | None, now_unix: float,
             create_time: float | None = None) -> None:
        """Start (or refresh) watching ``pid``. Over the cap, the oldest-flagged goes."""
        if pid is None:
            return
        pid = int(pid)
        old = self._by_pid.get(pid)
        if old is not None and create_time and old.create_time and old.create_time != create_time:
            old = None                                      # a recycled pid: new process
        self._by_pid[pid] = _Watched(
            pid=pid, name=str(name or (old.name if old else "?")),
            create_time=create_time or (old.create_time if old else None),
            rule=str(rule or "?"), signal=str(signal or ""), threshold=threshold, flagged_at=float(now_unix))
        while len(self._by_pid) > self.max_pids:
            oldest = min(self._by_pid.values(), key=lambda w: w.flagged_at)
            self._by_pid.pop(oldest.pid, None)

    def watched(self) -> list[int]:
        return sorted(self._by_pid)

    def sample(self, now_unix: float) -> list[dict[str, Any]]:
        """One reading per live watched process; drops the exited and the expired."""
        out: list[dict[str, Any]] = []
        for pid, w in list(self._by_pid.items()):
            if now_unix - w.flagged_at > self.ttl_s:
                self._by_pid.pop(pid, None)
                continue
            r = self._read(pid)
            if r is None:
                self._by_pid.pop(pid, None)
                continue
            ct = r.get("create_time")
            if w.create_time and ct and abs(float(ct) - float(w.create_time)) > 1.0:
                self._by_pid.pop(pid, None)                 # the pid now names another process
                continue
            if w.create_time is None and ct:
                w.create_time = float(ct)
            out.append({"pid": pid, "name": r.get("name") or w.name,
                        "rss_bytes": r.get("rss_bytes"), "private_bytes": r.get("private_bytes"),
                        "rule": w.rule, "signal": w.signal, "threshold": w.threshold,
                        "ts": round(float(now_unix), 1)})
        return out
