"""Per-stream runtime state: segment indexes, status, delay figures, housekeeping."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import delay as delay_mod
import hls
from mods import disk, engine, guide, health, icecast, markers, songlog, streams, supervisor
from mods.config import Config
from mods.logger import logger

_indexes: dict[str, hls.SegmentIndex] = {}
_indexes_lock = threading.Lock()
RECORDING_FRESH_SECONDS = 40.0

# HLS listeners: playlist pollers seen recently, keyed per stream by a client id.
_listeners: dict[str, dict[str, float]] = {}
_listeners_lock = threading.Lock()
LISTENER_TTL_SECONDS = 45.0


def note_listener(stub: str, key: str) -> None:
    now = time.time()
    with _listeners_lock:
        seen = _listeners.setdefault(stub, {})
        seen[key] = now
        for k in [k for k, ts in seen.items() if now - ts > LISTENER_TTL_SECONDS]:
            del seen[k]


def hls_listeners(stub: str) -> int:
    now = time.time()
    with _listeners_lock:
        seen = _listeners.get(stub, {})
        return sum(1 for ts in seen.values() if now - ts <= LISTENER_TTL_SECONDS)


def index_for(meta: dict) -> hls.SegmentIndex:
    stub = meta["stub"]
    owns = not streams.is_shared(meta)
    with _indexes_lock:
        idx = _indexes.get(stub)
        if idx is None or idx.owns_files != owns:
            # A stream sharing another's recording reads the same files but never deletes them.
            idx = hls.SegmentIndex(streams.stream_dir(stub), meta["timeline_origin"], owns_files=owns)
            _indexes[stub] = idx
        return idx


def forget_index(stub: str) -> None:
    with _indexes_lock:
        _indexes.pop(stub, None)


def min_delay() -> timedelta:
    return timedelta(seconds=Config.MIN_DELAY_SECONDS)


def source_instant(meta: dict, now: datetime | None = None) -> datetime:
    return delay_mod.source_instant(now, meta["source_timezone"], meta["target_timezone"], min_delay())


# The "live stream" backup plays the station this far behind real time (seconds). It must exceed the
# largest playlist lead (the MP3 relay's, 40 s by default) plus a segment and the index refresh, or a
# relay playing live fill drains to the end of its playlist every 10 s ("Buffer emptied" cycling).
LIVE_LAG_SECONDS = 90.0


def live_shift(meta: dict, now: datetime | None = None) -> float | None:
    """Timeline-to-recording offset for the live backup kind (None for other kinds)."""
    if meta.get("backup_track") != "live":
        return None
    now = now or delay_mod.utcnow()
    return (now - source_instant(meta, now)).total_seconds() - LIVE_LAG_SECONDS


def delay_info(meta: dict, now: datetime | None = None) -> dict:
    now = now or delay_mod.utcnow()
    instant = source_instant(meta, now)
    td = now - instant
    src_tz = ZoneInfo(meta["source_timezone"])
    tgt_tz = ZoneInfo(meta["target_timezone"])
    return {
        "delay_seconds": int(td.total_seconds()),
        "delay_text": delay_mod.describe_delay(td),
        "source_instant": instant.timestamp(),
        "aired_at": instant.astimezone(src_tz).strftime("%H:%M"),
        "aired_at_iso": instant.astimezone(src_tz).isoformat(),
        "aired_day": ("today" if instant.astimezone(src_tz).date() == now.astimezone(src_tz).date()
                      else "yesterday" if (now.astimezone(src_tz).date() - instant.astimezone(src_tz).date()).days == 1
                      else instant.astimezone(src_tz).strftime("%a %d %b")),
        "source_city": meta["source_timezone"].split("/")[-1].replace("_", " "),
        "target_city": meta["target_timezone"].split("/")[-1].replace("_", " "),
        "listener_now": now.astimezone(tgt_tz).strftime("%H:%M"),
        "source_now": now.astimezone(src_tz).strftime("%H:%M"),
        "source_offset": delay_mod.zone_offset_label(meta["source_timezone"], now),
        "target_offset": delay_mod.zone_offset_label(meta["target_timezone"], now),
    }


def stream_state(meta: dict, now: datetime | None = None, stats: dict | None = None,
                 procs: dict | None = None) -> dict:
    """Everything the UI needs to know about one stream."""
    now = now or delay_mod.utcnow()
    now_ts = now.timestamp()
    stub = meta["stub"]
    idx = index_for(meta)
    proc = engine.stream_process(meta, procs)
    running = proc.get("statename") == "RUNNING"
    newest = idx.newest_start()
    recording = newest is not None and (now_ts - newest) < RECORDING_FRESH_SECONDS
    pstate = proc.get("statename")
    if pstate == "STOPPED" and meta.get("status") != "RUNNING":
        status, status_text = "stopped", "Stopped"
    elif running and recording:
        status, status_text = "recording", "Recording"
    elif pstate in ("STARTING", "BACKOFF") or (not running and engine.pending()):
        status, status_text = "starting", "Starting"
    elif not running:
        status, status_text = "source_down", "Liquidsoap not running"
    else:
        status, status_text = "source_down", "Source unavailable"
    shared_from = None
    if streams.is_shared(meta):
        leader = streams.load_metadata(meta["record_from"]) or {"stub": meta["record_from"], "name": meta["record_from"]}
        shared_from = {"stub": leader["stub"], "name": leader["name"]}
        if running and not recording and leader.get("status") != "RUNNING":
            status_text = f"Recording off on “{leader['name']}”"
    shared_by = [m["name"] for m in streams.followers_of(stub)] if not shared_from else []
    info = delay_info(meta, now)
    instant = info["source_instant"]
    kind = meta.get("backup_track", "birdsong")
    playing = idx.entries_between(kind, instant - 12.0, instant + 0.01, live_shift(meta, now))
    playing_kind = playing[-1].kind if playing else None
    coverage = idx.coverage(now_ts - 24 * 3600, now_ts, 3600.0)
    song = songlog.song_at(stub, instant) if playing_kind == "rec" else None
    try:
        prog = guide.programme_at(meta, instant)
        if song is None and playing_kind == "rec":
            song = guide.external_song_at(meta, instant)
    except Exception:  # noqa: BLE001 - never let the guide break the page
        prog = None
    stats = stats if stats is not None else icecast.fetch_stats()
    mount = stats.get(stub, {})
    backup_label = streams.BACKUP_KINDS.get(kind, kind)
    fill_names = {"live": "live station", "birdsong": "bird song", "voice": "voice message", "silence": "silence"}
    fill_label = f"No recording · {fill_names.get(kind, kind)}"
    if kind == "live" and playing_kind == "fill" and running:
        oldest = idx.oldest_start()
        if oldest is None or now_ts - oldest < LIVE_LAG_SECONDS + 15:
            fill_label = "No recording yet · live station in about a minute"
    return {
        **meta,
        "status": status,
        "status_text": status_text,
        "process_state": proc.get("statename", "UNKNOWN"),   # liquidsoap's (all streams share it)
        "enabled": meta.get("status") == "RUNNING",          # the stream's own on/off switch
        "uptime": supervisor.uptime_text(proc) if running and not proc.get("idle") else "",
        "recording": recording,
        "newest_segment_age": (now_ts - newest) if newest is not None else None,
        "playing_kind": playing_kind,          # "rec", "fill" or None
        "now_playing_song": song,
        "now_programme": prog,
        "coverage": coverage,                  # 24 hourly fractions, oldest first
        "hours_recorded": round(sum(coverage), 1),
        "disk_mb": round(idx.disk_bytes() / (1024 * 1024)),
        "listeners_mp3": mount.get("listeners", 0),
        "listeners_hls": hls_listeners(stub),
        "listeners": mount.get("listeners", 0) + hls_listeners(stub),
        "backup_label": backup_label,
        "shared_from": shared_from,            # {"stub", "name"} of the stream whose recording this plays
        "shared_by": shared_by,                # names of streams playing this stream's recording
        "fill_label": fill_label,
        **info,
    }


def all_states(now: datetime | None = None) -> list[dict]:
    now = now or delay_mod.utcnow()
    stats = icecast.fetch_stats()
    procs = supervisor.all_process_info()
    return [stream_state(m, now, stats, procs) for m in streams.all_streams()]


# ---------------------------------------------------------- housekeeping
_housekeeper_started = False


_disk_state = {"low": False, "trimmed_hours": 0, "checked": 0.0}


def disk_status() -> dict:
    info = disk.usage()
    info.update({"trimmed_hours": _disk_state["trimmed_hours"]})
    return info


def prune_all(retention_hours: int) -> None:
    cutoff = time.time() - retention_hours * 3600
    all_meta = streams.all_streams()
    for meta in all_meta:
        try:
            idx = index_for(meta)
            removed = idx.prune(cutoff, meta.get("backup_track", "birdsong"), live_shift(meta))
            if not streams.is_shared(meta):
                songlog.prune(meta["stub"], cutoff)
            markers.prune(meta["stub"], cutoff)
            health.record_completed_hours(meta, idx)
            if removed:
                logger.info("Pruned %d segments from %s", removed, meta["stub"])
        except Exception:  # noqa: BLE001
            logger.exception("Housekeeping failed for %s", meta["stub"])
    enforce_disk_guardrail(all_meta, retention_hours)
    from mods import playerlog
    playerlog.trim_segments_log()


def enforce_disk_guardrail(all_meta: list[dict], retention_hours: int) -> None:
    """If the volume is nearly full, trim the oldest recordings (all streams equally) until it is not."""
    info = disk.usage()
    _disk_state["checked"] = time.time()
    _disk_state["low"] = info["low"]
    if not info["low"] or not all_meta:
        _disk_state["trimmed_hours"] = 0
        return
    hours = retention_hours
    while info["low"] and hours > 2:
        hours -= 1
        cutoff = time.time() - hours * 3600
        for meta in all_meta:
            try:
                index_for(meta).prune(cutoff, meta.get("backup_track", "birdsong"), live_shift(meta))
            except Exception:  # noqa: BLE001
                logger.exception("Guardrail prune failed for %s", meta["stub"])
        info = disk.usage()
    _disk_state["trimmed_hours"] = retention_hours - hours
    logger.warning("Low disk space: trimmed recordings to %d h (free %s, want %s)", hours,
                   disk.human(info["free"]), disk.human(info["threshold"]))


def start_housekeeper(get_retention_hours, interval: int = 600) -> None:
    global _housekeeper_started
    if _housekeeper_started:
        return
    _housekeeper_started = True

    def loop():
        time.sleep(60)
        while True:
            try:
                prune_all(int(get_retention_hours()))
            except Exception:  # noqa: BLE001
                logger.exception("Housekeeping failed")
            time.sleep(interval)

    threading.Thread(target=loop, name="housekeeper", daemon=True).start()


def now_playing_title(meta: dict, now: datetime | None = None) -> str:
    """Short ICY title for the MP3 relay, e.g. "11:21 London time" or "Bird song - buffer filling".

    ASCII only: ICY metadata has no declared character set, and players of the Winamp family
    decode it as Latin-1, so a middle dot or dash came out as a replacement character.
    """
    now = now or delay_mod.utcnow()
    info = delay_info(meta, now)
    idx = index_for(meta)
    kind = meta.get("backup_track", "birdsong")
    instant = info["source_instant"]
    playing = idx.entries_between(kind, instant - 12.0, instant + 0.01, live_shift(meta, now))
    city = meta["source_timezone"].split("/")[-1].replace("_", " ")
    if playing and playing[-1].kind == "fill":
        if kind == "live":
            return f"Live now - recording for {info['aired_at']} {city} time"
        return f"{streams.BACKUP_KINDS.get(kind, kind)} - buffer filling"
    base = f"{info['aired_at']} {city} time"
    song = songlog.song_at(meta["stub"], instant)
    try:
        if not song:
            song = guide.external_song_at(meta, instant)
        prog = guide.programme_at(meta, instant)
    except Exception:  # noqa: BLE001
        prog = None
    if song:
        return f"{song[:90]} - {base}"
    return f"{prog['title'][:90]} - {base}" if prog and prog.get("title") else base


# ------------------------------------------------------------- resources
def stream_resources(meta: dict, procs: dict, mounts: dict) -> dict:
    """Recorder and relay health for one stream (cheap: no timeline build).

    ``ok`` means the stream does its whole job: liquidsoap runs, a segment was written recently
    (its own or the shared recording) and, when its MP3 stream is on, the relay is connected to
    Icecast. Stopped streams are not ``ok`` but are not failures either (``enabled`` is false).
    CPU and memory are per process, so they are reported for liquidsoap as a whole.
    """
    stub = meta["stub"]
    proc = engine.stream_process(meta, procs)
    newest = index_for(meta).newest_start()
    age = (time.time() - newest) if newest is not None else None
    running = proc.get("statename") == "RUNNING"
    recording = age is not None and age < RECORDING_FRESH_SECONDS
    mount = meta.get("mount") or stub
    mp3 = bool(meta.get("mp3_relay", True))
    relay = mount in mounts
    enabled = meta.get("status") == "RUNNING"
    problems = []
    if enabled and not running:
        problems.append(f"liquidsoap {proc.get('statename', 'UNKNOWN').lower()}")
    if running and not recording:
        problems.append("no segment in the last %d s" % RECORDING_FRESH_SECONDS)
    if running and mp3 and not relay:
        problems.append("MP3 relay not connected to Icecast")
    failure = engine.failed_streams().get(stub) if enabled else None
    if failure:
        problems.insert(0, "stopped by an error; liquidsoap restarts to recover")
    return {
        "stub": stub, "name": meta["name"], "mount": mount, "enabled": enabled,
        "recording_mode": "shared" if streams.is_shared(meta) else meta.get("recording_mode", "aac"),
        "record_from": meta.get("record_from") or "",
        "process": proc.get("statename", "UNKNOWN"),
        "recording": recording, "last_segment_age": round(age, 1) if age is not None else None,
        "mp3_relay": mp3, "relay_connected": relay, "listeners_mp3": mounts.get(mount, {}).get("listeners", 0),
        "ok": running and recording and (relay or not mp3) and not failure, "problems": problems,
        "error": failure or "",
    }


def all_resources() -> list[dict]:
    procs = supervisor.all_process_info()
    mounts = icecast.fetch_stats()
    return [stream_resources(m, procs, mounts) for m in streams.all_streams()]
