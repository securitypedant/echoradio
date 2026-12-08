"""Resource statistics: CPU and memory per supervisor program, container totals, restarts, web timings.

A background thread samples ``/proc`` and the cgroup every SAMPLE_SECONDS and keeps 24 hours of
history in compact ring buffers (a few hundred KB for 30 streams). Linux only; on other systems
the readings are simply empty. No Flask dependency apart from the request-timing hooks.
"""
from __future__ import annotations

import os
import threading
import time
from array import array
from collections import deque

from mods import supervisor

SAMPLE_SECONDS = 30
HISTORY_SAMPLES = 24 * 3600 // SAMPLE_SECONDS
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
SERVICES = ("liquidsoap", "web", "nginx", "icecast", "maintenance")
STREAM_PROGRAMS = ("liquidsoap",)  # counted as "Streams" in the CPU breakdown


class Ring:
    """Fixed-size ring of numbers (array-backed, so 2880 samples cost ~12 KB)."""

    def __init__(self, size: int = HISTORY_SAMPLES, typecode: str = "f"):
        self.size = size
        self.data = array(typecode, [0] * size)
        self.n = 0  # samples written in total

    def add(self, value: float) -> None:
        self.data[self.n % self.size] = value
        self.n += 1

    def values(self, last: int | None = None) -> list[float]:
        count = min(self.n, self.size)
        if last is not None:
            count = min(count, last)
        start = self.n - count
        return [self.data[i % self.size] for i in range(start, self.n)]

    def latest(self, default: float = 0.0) -> float:
        return self.data[(self.n - 1) % self.size] if self.n else default


class Series:
    """CPU (% of one core) and RSS (MB) history for one program, plus restart times."""

    def __init__(self):
        self.cpu = Ring()
        self.rss = Ring()
        self.restarts: deque[float] = deque(maxlen=500)
        self.last_start: int | None = None
        self.last_ticks: int | None = None
        self.last_pid: int | None = None


_lock = threading.Lock()
_programs: dict[str, Series] = {}
_times = Ring(typecode="d")
_totals = {k: Ring() for k in ("cpu", "mem", "cpu_streams", "cpu_web", "cpu_other", "load1")}
_last = {"t": None, "cgroup_usec": None}
_info: dict = {}
_web = {"window_start": time.time(), "routes": {}}
_web_prev: dict = {}
_started = False


# ------------------------------------------------------------------ readers
def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _stat(pid: int) -> tuple[int, int, int] | None:
    """(parent pid, CPU ticks incl. reaped children, RSS bytes) from /proc/<pid>/stat."""
    raw = _read(f"/proc/{pid}/stat")
    if not raw:
        return None
    fields = raw[raw.rfind(")") + 2:].split()
    try:
        return (int(fields[1]), int(fields[11]) + int(fields[12]) + int(fields[13]) + int(fields[14]),
                int(fields[21]) * _PAGE)
    except (IndexError, ValueError):
        return None


def process_table() -> dict[int, tuple[int, int, int]]:
    out = {}
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        st = _stat(pid)
        if st:
            out[pid] = st
    return out


def proc_usage(pid: int, table: dict | None = None) -> tuple[int, int] | None:
    """(CPU ticks, RSS bytes) of a process and all its live descendants (gunicorn's worker is a
    child of the supervised master, nginx's workers likewise)."""
    table = table if table is not None else process_table()
    if pid not in table:
        return None
    children: dict[int, list[int]] = {}
    for p, (ppid, _t, _r) in table.items():
        children.setdefault(ppid, []).append(p)
    ticks = rss = 0
    todo = [pid]
    while todo:
        p = todo.pop()
        _ppid, t, r = table[p]
        ticks += t
        rss += r
        todo.extend(children.get(p, ()))
    return ticks, rss


def cgroup_info() -> dict:
    """Container CPU limit (cores), memory limit/usage and CPU time from cgroup v2 (or v1)."""
    out: dict = {"cores": os.cpu_count() or 1, "mem_limit": None, "mem_used": None, "cpu_usec": None}
    cpu_max = _read("/sys/fs/cgroup/cpu.max")
    if cpu_max:
        quota, _, period = cpu_max.strip().partition(" ")
        if quota != "max" and period:
            out["cores"] = min(out["cores"], round(int(quota) / int(period), 2))
    try:
        out["cores"] = min(out["cores"], len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    stat = _read("/sys/fs/cgroup/cpu.stat")
    if stat:
        for line in stat.splitlines():
            if line.startswith("usage_usec "):
                out["cpu_usec"] = int(line.split()[1])
    else:
        v1 = _read("/sys/fs/cgroup/cpuacct/cpuacct.usage")
        if v1:
            out["cpu_usec"] = int(v1) // 1000
    cur = _read("/sys/fs/cgroup/memory.current") or _read("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    lim = _read("/sys/fs/cgroup/memory.max") or _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if cur:
        out["mem_used"] = int(cur)
        # Page cache (recorded segments being written/served) is reclaimable; show what is really held.
        mstat = _read("/sys/fs/cgroup/memory.stat")
        if mstat:
            for line in mstat.splitlines():
                if line.startswith("inactive_file "):
                    out["mem_used"] = max(0, out["mem_used"] - int(line.split()[1]))
    host_mem = None
    meminfo = _read("/proc/meminfo")
    if meminfo:
        for line in meminfo.splitlines():
            if line.startswith("MemTotal:"):
                host_mem = int(line.split()[1]) * 1024
    out["host_mem"] = host_mem
    if lim and lim.strip() != "max" and int(lim) < (host_mem or 1 << 62):
        out["mem_limit"] = int(lim)
    else:
        out["mem_limit"] = host_mem
    load = _read("/proc/loadavg")
    out["load"] = [float(x) for x in load.split()[:3]] if load else None
    return out


# ------------------------------------------------------------------ sampler
def sample() -> None:
    """Take one sample of every program (called by the thread; safe to call directly in tests)."""
    now = time.time()
    procs = supervisor.all_process_info()
    cg = cgroup_info()
    table = process_table()
    with _lock:
        dt = (now - _last["t"]) if _last["t"] else None
        totals = {"cpu_streams": 0.0, "cpu_web": 0.0, "cpu_other": 0.0}
        mem_sum = 0
        for name, p in procs.items():
            series = _programs.setdefault(name, Series())
            start = p.get("start") or 0
            if series.last_start is not None and start and start != series.last_start:
                series.restarts.append(float(start))
            if start:
                series.last_start = start
            pid = p.get("pid") or 0
            usage = proc_usage(pid, table) if pid and p.get("statename") in ("RUNNING", "STARTING") else None
            cpu = 0.0
            rss = 0
            if usage:
                ticks, rss = usage
                if dt and series.last_pid == pid and series.last_ticks is not None:
                    cpu = max(0.0, (ticks - series.last_ticks) / _CLK_TCK / dt * 100)
                series.last_ticks, series.last_pid = ticks, pid
            else:
                series.last_ticks, series.last_pid = None, None
            series.cpu.add(cpu)
            series.rss.add(rss / 2**20)
            mem_sum += rss
            bucket = ("cpu_web" if name == "web" else
                      "cpu_streams" if name in STREAM_PROGRAMS or name not in SERVICES else "cpu_other")
            totals[bucket] += cpu
        # Container CPU from the cgroup when available (counts everything, including short-lived tools).
        total_cpu = sum(totals.values())
        if cg.get("cpu_usec") is not None and _last["cgroup_usec"] is not None and dt:
            total_cpu = max(total_cpu, (cg["cpu_usec"] - _last["cgroup_usec"]) / 1e6 / dt * 100)
        _last["cgroup_usec"] = cg.get("cpu_usec")
        _last["t"] = now
        if dt:  # the very first sample has no CPU interval; skip it so charts don't start at zero
            _times.add(now)
            _totals["cpu"].add(total_cpu)
            _totals["mem"].add((cg.get("mem_used") or mem_sum) / 2**20)
            for k, v in totals.items():
                _totals[k].add(v)
            _totals["load1"].add((cg.get("load") or [0])[0])
        for name in [n for n in _programs if n not in procs]:
            del _programs[name]
        _info.update(cg)
        _info["sampled_at"] = now
        _roll_web_window(now)


def start_sampler() -> None:
    global _started
    if _started or not os.path.exists("/proc/self/stat"):
        return
    _started = True

    def loop():
        while True:
            try:
                sample()
            except Exception:  # noqa: BLE001 - statistics must never take the app down
                pass
            time.sleep(SAMPLE_SECONDS)

    threading.Thread(target=loop, name="sysstats", daemon=True).start()


# --------------------------------------------------------------- web timings
def note_request(endpoint: str | None, seconds: float) -> None:
    """Accumulate request count and time per Flask endpoint for the current window."""
    key = endpoint or "other"
    with _lock:
        rec = _web["routes"].setdefault(key, [0, 0.0, 0.0])
        rec[0] += 1
        rec[1] += seconds
        rec[2] = max(rec[2], seconds)


def _roll_web_window(now: float) -> None:
    """Keep the last complete window's per-route figures (called under the lock)."""
    span = now - _web["window_start"]
    if span < SAMPLE_SECONDS * 0.5:
        return
    _web_prev.clear()
    _web_prev.update({"span": span, "routes": _web["routes"]})
    _web["routes"] = {}
    _web["window_start"] = now


# ------------------------------------------------------------------ reports
def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def program_stats(name: str) -> dict:
    with _lock:
        s = _programs.get(name)
        if s is None:
            return {"cpu": None, "rss_mb": None, "cpu_1h": None, "cpu_peak_24h": None, "restarts_24h": 0,
                    "last_restart": None, "cpu_spark": []}
        cutoff = time.time() - 86400
        hour = s.cpu.values(3600 // SAMPLE_SECONDS)
        day = s.cpu.values()
        restarts = [t for t in s.restarts if t >= cutoff]
        return {
            "cpu": round(s.cpu.latest(), 1),
            "rss_mb": round(s.rss.latest()),
            "cpu_1h": round(_avg(hour), 1),
            "cpu_peak_24h": round(max(day), 1) if day else 0.0,
            "restarts_24h": len(restarts),
            "last_restart": restarts[-1] if restarts else None,
            "cpu_spark": [round(v, 1) for v in hour[-60:]],
        }


def system_stats(history_points: int = 288) -> dict:
    """Container totals now and a downsampled 24 h history (``history_points`` buckets)."""
    with _lock:
        times = _times.values()
        series = {k: r.values() for k, r in _totals.items()}
        info = dict(_info)
        web = {"span": _web_prev.get("span"), "routes": dict(_web_prev.get("routes") or {})}
    n = len(times)
    step = max(1, -(-n // history_points)) if n else 1
    hist = []
    for i in range(0, n, step):
        j = min(n, i + step)
        hist.append({"t": round(times[j - 1])} | {k: round(_avg(v[i:j]), 1) for k, v in series.items()})
    routes = []
    if web["span"]:
        for ep, (count, total, peak) in web["routes"].items():
            routes.append({"endpoint": ep, "per_min": round(count / web["span"] * 60, 1),
                           "avg_ms": round(total / count * 1000, 1) if count else 0,
                           "max_ms": round(peak * 1000), "busy_pct": round(total / web["span"] * 100, 1)})
        routes.sort(key=lambda r: -r["busy_pct"])
    latest = hist[-1] if hist else {}
    return {
        "sample_seconds": SAMPLE_SECONDS,
        "sampled_at": info.get("sampled_at"),
        "cores": info.get("cores"),
        "mem_limit_mb": round(info["mem_limit"] / 2**20) if info.get("mem_limit") else None,
        "host_mem_mb": round(info["host_mem"] / 2**20) if info.get("host_mem") else None,
        "load": info.get("load"),
        "cpu": round(series["cpu"][-1], 1) if series["cpu"] else None,
        "mem_mb": round(series["mem"][-1]) if series["mem"] else None,
        "cpu_avg_24h": round(_avg(series["cpu"]), 1) if series["cpu"] else None,
        "cpu_peak_24h": round(max(series["cpu"]), 1) if series["cpu"] else None,
        "mem_peak_24h": round(max(series["mem"])) if series["mem"] else None,
        "history": hist if latest else [],
        "web_routes": routes[:12],
    }
