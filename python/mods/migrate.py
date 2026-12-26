"""Convert 2.x stream definitions to the 3.0 layout (stations and streams).

2.x kept one directory per stream with everything in ``metadata.json``; a stream either recorded
for itself or shared another stream's recording (``record_from``). In 3.0 each recording becomes a
*station* (``data/stations/<slug>/`` with the recordings, guide, markers, song log and fallback
audio) and each 2.x stream becomes a stream of it, keeping its stub, URL name and timeline.

Runs from bootstrap, before any service starts, and after an import of a 2.x configuration. It is
idempotent: ``metadata.json`` is removed once a stream is converted. A 2.x definition restored over
a stream that exists keeps that stream's station. Recordings are moved, not copied (same volume),
so it is quick and needs no extra space.
"""
from __future__ import annotations

import json
import os
import shutil
import time

from mods import streams
from mods.config import Config

LEGACY_FILE = "metadata.json"


def _legacy(stub: str) -> dict | None:
    try:
        with open(os.path.join(streams.stream_dir(stub), LEGACY_FILE), encoding="utf-8") as fh:
            meta = json.load(fh)
        return meta if isinstance(meta, dict) else None
    except (OSError, ValueError):
        return None


def pending() -> list[str]:
    """Stubs of 2.x streams that have not been converted."""
    try:
        names = sorted(os.listdir(Config.STREAMS_ROOT))
    except FileNotFoundError:
        return []
    return [stub for stub in names
            if streams.STUB_RE.match(stub)
            and os.path.exists(os.path.join(streams.stream_dir(stub), LEGACY_FILE))]


def _move(src: str, dst: str) -> None:
    """Move a file or directory into the station, replacing an empty placeholder there."""
    if os.path.islink(src):
        os.unlink(src)
        return
    if not os.path.exists(src):
        return
    if os.path.isdir(dst) and not os.listdir(dst):
        os.rmdir(dst)
    if os.path.exists(dst):
        return                       # the station already has one (an interrupted run): keep it
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _guide_set(path: str) -> bool:
    data = _read_json(path, {})
    return isinstance(data, dict) and (data.get("provider") or "none") != "none"


def run(log=None) -> list[str]:
    """Convert every pending 2.x stream. Returns the stubs converted."""
    todo = pending()
    if not todo:
        return []
    legacy = {stub: _legacy(stub) for stub in todo}
    legacy = {stub: meta for stub, meta in legacy.items() if meta}
    # A stream that shared a recording which is not (or no longer) there records for itself.
    for meta in legacy.values():
        leader = meta.get("record_from") or ""
        if leader and (leader not in legacy or legacy[leader].get("record_from")):
            already = streams._read_stream(leader) if streams.STUB_RE.match(str(leader)) else None
            meta["record_from"] = "" if already is None else meta["record_from"]
            meta["_station"] = already["station"] if already else ""
    station_of: dict[str, str] = {}
    done: list[str] = []

    # Recording streams first: each becomes a station plus its first stream.
    for stub, meta in legacy.items():
        if meta.get("record_from"):
            continue
        sdir = streams.stream_dir(stub)
        current = streams._read_stream(stub)
        if current and streams.load_station(current["station"]):
            slug = current["station"]          # restored over an existing stream: update its station
        else:
            slug = stub if not os.path.exists(streams.station_path(stub)) else streams.unique_station_slug(stub)
        created = float(meta.get("created_at") or time.time())
        was = streams.load_station(slug) or {}
        streams.save_station({
            "slug": slug, "name": meta.get("station_name") or meta.get("name") or stub,
            "url": meta.get("url") or "", "timezone": meta.get("source_timezone") or "UTC",
            "description": meta.get("description") or "", "artwork_url": meta.get("artwork_url") or "",
            "recording_mode": meta.get("recording_mode") or "aac", "bitrate": meta.get("bitrate"),
            "enabled": was.get("enabled", True), "created_at": was.get("created_at", created),
        })
        st_dir = streams.station_dir(slug)
        for name in ("hls", "fallback", "events.log", "schedule.json", "markers.json"):
            _move(os.path.join(sdir, name), os.path.join(st_dir, name))
        station_of[stub] = slug
        if log:
            log(f"[{stub}] 2.x stream converted: station {slug} with its recordings")

    for stub, meta in legacy.items():
        sdir = streams.stream_dir(stub)
        leader = meta.get("record_from") or ""
        slug = station_of.get(leader or stub) or meta.get("_station")
        if not slug:
            continue
        if leader:
            st_dir = streams.station_dir(slug)
            # The guide and markers belong to the station now. Keep this stream's guide when the
            # station has none, and merge its markers.
            own_guide = os.path.join(sdir, "schedule.json")
            if _guide_set(own_guide) and not _guide_set(os.path.join(st_dir, "schedule.json")):
                shutil.copyfile(own_guide, os.path.join(st_dir, "schedule.json"))
            own_markers = _read_json(os.path.join(sdir, "markers.json"), [])
            if isinstance(own_markers, list) and own_markers:
                have = _read_json(os.path.join(st_dir, "markers.json"), [])
                have = have if isinstance(have, list) else []
                ids = {m.get("id") for m in have if isinstance(m, dict)}
                have += [m for m in own_markers if isinstance(m, dict) and m.get("id") not in ids]
                have.sort(key=lambda m: m.get("aired_at", 0))
                with open(os.path.join(st_dir, "markers.json"), "w", encoding="utf-8") as fh:
                    json.dump(have, fh)
            for name in ("hls", "events.log"):
                if os.path.islink(os.path.join(sdir, name)):
                    os.unlink(os.path.join(sdir, name))
            shutil.rmtree(os.path.join(sdir, "fallback"), ignore_errors=True)
            for name in ("schedule.json", "markers.json"):
                try:
                    os.remove(os.path.join(sdir, name))
                except OSError:
                    pass
        fields = {
            "stub": stub, "name": meta.get("name") or stub, "station": slug,
            "target_timezone": meta.get("target_timezone") or "UTC", "mount": meta.get("mount") or stub,
            "mp3_relay": meta.get("mp3_relay", True), "backup_track": meta.get("backup_track"),
            "enabled": meta.get("status", "RUNNING") == "RUNNING",
            "sort_order": meta.get("sort_order"), "created_at": meta.get("created_at"),
            "timeline_origin": meta.get("timeline_origin"),
        }
        streams.write_stream({k: v for k, v in fields.items() if v is not None})
        os.remove(os.path.join(sdir, LEGACY_FILE))
        done.append(stub)
        if leader and log:
            log(f"[{stub}] 2.x stream converted: a stream of station {slug}")
    streams._invalidate()
    return done
