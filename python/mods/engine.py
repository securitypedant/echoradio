"""The liquidsoap engine: one process runs every station's recorder and every stream's MP3 relay.

One process instead of one per stream saves ~95 MB of liquidsoap runtime per stream (30 streams
went from ~5 GB to about 1 GB). The price is that adding, removing, starting, stopping or editing
any stream rewrites the script and restarts the process, a few seconds' gap for every stream;
changes in quick succession are coalesced into one restart.

No Flask dependency, so ``bootstrap.py`` can write the script before anything starts.
"""
from __future__ import annotations

import os
import re
import threading
import time
from collections import deque

from mods import streams, supervisor
from mods.config import Config, load_server_config

PROGRAM = "liquidsoap"
RESTART_DELAY = 2.0          # seconds of quiet before applying a change (coalesces bursts)
LOG_MAX_BYTES = "20MB"

_lock = threading.Lock()          # serialises script writes and process control
_timer_lock = threading.Lock()    # guards the pending-apply timer (never held while restarting)
_timer: threading.Timer | None = None
LOG_TAIL_BYTES = 4 * 1024 * 1024  # per-stream log view reads only the end of the shared log


def script_dir() -> str:
    return os.path.join(Config.DATA_ROOT, "liquidsoap")


def script_path() -> str:
    return os.path.join(script_dir(), "streams.liq")


def failed_dir() -> str:
    """Marker files written by the script's error guard: one per stream stopped by an error."""
    return os.path.join(script_dir(), "failed")


_FAILED_RE = re.compile(r"^(S_)?[a-z0-9]{1,40}$")


def failed_streams() -> dict[str, str]:
    """{id: error text} for what liquidsoap stopped after an error (until the next restart): a
    stream's MP3 relay under its stub, a station's recorder under ``streams.station_id(slug)``."""
    out = {}
    try:
        names = os.listdir(failed_dir())
    except OSError:
        return out
    for name in names:
        if _FAILED_RE.match(name):
            try:
                with open(os.path.join(failed_dir(), name), encoding="utf-8", errors="replace") as fh:
                    out[name] = fh.read().strip().splitlines()[-1].split("\t", 1)[-1][:300]
            except (OSError, IndexError):
                out[name] = "error"
    return out


def _clear_failures() -> None:
    os.makedirs(failed_dir(), exist_ok=True)
    for name in os.listdir(failed_dir()):
        try:
            os.remove(os.path.join(failed_dir(), name))
        except OSError:
            pass


def log_path() -> str:
    return os.path.join(Config.LOGS_ROOT, "liquidsoap.log")


def conf_path() -> str:
    return os.path.join(Config.SUPERVISOR_CONF_ROOT, f"{PROGRAM}.conf")


def active() -> list[dict]:
    """Stations with a section in the script (a recorder, and their streams' MP3 relays)."""
    return [st for st in streams.all_stations() if streams.records(st)]


def failure_for(meta: dict, failed: dict[str, str] | None = None) -> str | None:
    """The error that stopped this stream's relay or its station's recorder, if any."""
    failed = failed_streams() if failed is None else failed
    return failed.get(meta["stub"]) or failed.get(streams.station_id(meta["station"]))


def write_script(server_cfg: dict | None = None) -> bool:
    """Render the script for all streams; returns True when it changed."""
    server_cfg = server_cfg or load_server_config(Config.SERVER_CONFIG_FILE)
    text = streams.render_script(server_cfg)
    os.makedirs(failed_dir(), exist_ok=True)  # the script's error guard writes here
    try:
        with open(script_path(), encoding="utf-8") as fh:
            if fh.read() == text:
                return False
    except OSError:
        pass
    tmp = script_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, script_path())
    return True


def write_supervisor_conf() -> bool:
    """The supervisor program for the engine; returns True when it changed."""
    conf = f"""[program:{PROGRAM}]
command={Config.LIQUIDSOAP_BIN} {script_path()}
directory={script_dir()}
autostart=false
autorestart=true
startsecs=5
stopwaitsecs=30
killasgroup=true
stopasgroup=true
stdout_logfile={log_path()}
stdout_logfile_maxbytes={LOG_MAX_BYTES}
stdout_logfile_backups=5
redirect_stderr=true
environment=TZ="UTC",HOME="/home/streamer"
"""
    os.makedirs(Config.SUPERVISOR_CONF_ROOT, exist_ok=True)
    try:
        with open(conf_path(), encoding="utf-8") as fh:
            if fh.read() == conf:
                return False
    except OSError:
        pass
    with open(conf_path(), "w", encoding="utf-8") as fh:
        fh.write(conf)
    return True


def remove_legacy_files(log=None) -> None:
    """Per-stream supervisor programs and scripts from before 2.2.0."""
    import glob
    for conf in glob.glob(os.path.join(Config.SUPERVISOR_CONF_ROOT, "*.conf")):
        if os.path.basename(conf) != f"{PROGRAM}.conf":
            os.remove(conf)
            if log:
                log(f"removed old supervisor program {os.path.basename(conf)}")
    for script in glob.glob(os.path.join(Config.STREAMS_ROOT, "*", "stream.liq")):
        os.remove(script)


# ------------------------------------------------------------------- control
def process() -> dict:
    return supervisor.process_info(PROGRAM)


def sync(log=None) -> dict:
    """Make the running process match the streams now: (re)start it when the script changed or it
    is not running, stop it when no stream needs it. Blocking (a restart takes a few seconds)."""
    with _lock:
        changed = write_script()
        if write_supervisor_conf():
            supervisor.reread_update()
        state = process().get("statename")
        if not active():
            if state in ("RUNNING", "STARTING", "BACKOFF"):
                res = supervisor.control("stop", PROGRAM)
                _log(log, "no stations are switched on: liquidsoap stopped")
                return res
            return {"status": "success", "action": "none"}
        if state in ("RUNNING", "STARTING") and not changed:
            return {"status": "success", "action": "none"}
        action = "restart" if state in ("RUNNING", "STARTING", "BACKOFF") else "start"
        _clear_failures()
        res = supervisor.control(action, PROGRAM)
        _log(log, f"liquidsoap {action}: {res.get('status')} ({len(active())} stations)")
        return res


def apply(log=None, delay: float = RESTART_DELAY) -> None:
    """Schedule a sync after ``delay`` seconds of quiet (callers return immediately)."""
    global _timer
    with _timer_lock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, _run_sync, kwargs={"log": log})
        _timer.daemon = True
        _timer.start()


def _run_sync(log=None) -> None:
    global _timer
    with _timer_lock:
        _timer = None
    try:
        sync(log=log)
    except Exception as exc:  # noqa: BLE001 - a background thread must not die silently
        _log(log, f"liquidsoap sync failed: {exc}")


def pending() -> bool:
    """True while a change is waiting to be applied."""
    return _timer is not None


def restart(log=None) -> None:
    """Restart even if the script is unchanged (Icecast password or buffer settings changed)."""
    def run():
        with _lock:
            write_script()
            if not active():
                return
            _clear_failures()
            res = supervisor.control("restart", PROGRAM)
        _log(log, f"liquidsoap restart: {res.get('status')}")
    threading.Thread(target=run, name="engine-restart", daemon=True).start()


def _log(log, msg: str) -> None:
    if log:
        log(msg)


# ------------------------------------------------------------------ watchdog
WATCHDOG_SECONDS = 30
RECOVERY_MIN_INTERVAL = 600   # restart for a failed stream at most every 10 minutes
_watchdog_started = False


def check_failures(log=None) -> bool:
    """Restart liquidsoap when the error guard stopped a stream, unless it (re)started recently,
    so one broken stream cannot keep interrupting all the others. Returns True if it restarted."""
    failed = failed_streams()
    if not failed:
        return False
    proc = process()
    if proc.get("statename") != "RUNNING":
        return False
    age = (proc.get("now") or time.time()) - (proc.get("start") or 0)
    if age < RECOVERY_MIN_INTERVAL:
        return False
    _log(log, f"liquidsoap stopped {', '.join(sorted(failed))} after an error; restarting to recover")
    restart(log=log)
    return True


def start_watchdog(log=None) -> None:
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True

    def loop():
        while True:
            time.sleep(WATCHDOG_SECONDS)
            try:
                check_failures(log=log)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=loop, name="engine-watchdog", daemon=True).start()


# --------------------------------------------------------------- per stream
def stream_process(meta: dict, procs: dict | None = None) -> dict:
    """Supervisor-style process info for one stream: the engine's (its station's recorder runs
    there), or STOPPED when the stream or its station is switched off."""
    if meta.get("status") != "RUNNING":
        return {"statename": "STOPPED"}
    proc = (procs or {}).get(PROGRAM) if procs is not None else process()
    proc = dict(proc or {"statename": "UNKNOWN"})
    if pending() and proc.get("statename") == "RUNNING":
        proc["statename"] = "STARTING"
    return proc


_LINE_RE_CACHE: dict[str, re.Pattern] = {}


def stream_log(stub: str, lines: int = 200, station: str | None = None) -> str:
    """This stream's lines from the shared liquidsoap log: source ids carry the stub prefix, and
    its station's recorder the station id."""
    key = f"{stub}/{station or ''}"
    pat = _LINE_RE_CACHE.get(key)
    if pat is None:
        names = [re.escape(stub)] + ([re.escape(streams.station_id(station))] if station else [])
        pat = re.compile(r"\[[^\]]*\b(?:" + "|".join(names) + r")_")
        _LINE_RE_CACHE[key] = pat
    out: deque[str] = deque(maxlen=lines)
    try:
        with open(log_path(), "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - LOG_TAIL_BYTES))
            if size > LOG_TAIL_BYTES:
                fh.readline()  # skip the partial first line
            for raw in fh:
                line = raw.decode("utf-8", errors="replace")
                if pat.search(line):
                    out.append(line)
    except OSError:
        return "(no log yet)\n"
    return "".join(out) or "(nothing logged for this stream yet)\n"
