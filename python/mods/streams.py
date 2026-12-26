"""Stations and streams: definition files, the liquidsoap script, fallback audio.

A *station* is what gets recorded: ``data/stations/<slug>/`` holds ``station.json``, the recorded
segments (``hls/``), the song log (``events.log``), the programme guide settings, the markers and
the fallback audio (encoded at the station's bitrate). A *stream* plays one station in one
timezone: ``data/streams/<stub>/`` holds ``stream.json``, its timeline state and health history,
and links to its station's ``hls/`` and ``fallback/`` so that everything that reads segments by
stream (nginx, the segment index) finds them.

Code that works with one stream gets a *merged view*: the stream's own fields plus its station's
(``url``, ``source_timezone``, ``bitrate``, ``description`` ...), so a stream can be handled without
looking the station up. ``save_metadata`` writes only the stream's own fields back.

Everything here works without a Flask application context so that ``bootstrap.py`` can use it
before the web app starts.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from string import Template

from mods.config import Config

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36")

BACKUP_KINDS = {
    "birdsong": "Bird song",
    "voice": "Voice message",
    "silence": "Silence",
    "live": "Live stream",
}
LEGACY_BACKUP = {
    "backup_bird_song_loop": "birdsong",
    "backup_voice_loop": "voice",
    "backup_silence": "silence",
    "radio_input_stream": "live",
}
BITRATES = ("64k", "96k", "128k", "192k")
# Fallback segment names carry their exact duration: <position>_<duration_ms>.ts
FALLBACK_NAME_EXPR = '"#{m.position}_#{int_of_float(m.duration * 1000.)}.#{m.extname}"'
# Slugs: a station's, and a stream's (its "stub"). The two namespaces are separate.
STUB_RE = re.compile(r"^[a-z0-9]{1,40}$")
# Public URL name (icecast mount, /listen/<mount>, /player/<mount>, /hls/<mount>/*.m3u8)
MOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")

# What each file stores. The merged view adds the station's fields to a stream.
STATION_FIELDS = ("slug", "name", "url", "timezone", "description", "artwork_url", "recording_mode", "bitrate",
                  "enabled", "created_at")
STREAM_FIELDS = ("stub", "name", "station", "target_timezone", "mount", "mp3_relay", "backup_track", "enabled",
                 "sort_order", "created_at", "timeline_origin")
# A stream's links into its station's directory.
LINKED = ("hls", "fallback")


def make_stub(name: str) -> str:
    stub = re.sub(r"[^a-zA-Z0-9]", "", name).lower()[:40]
    return stub or "stream"


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------------------ stations
def station_dir(slug: str) -> str:
    return os.path.join(Config.STATIONS_ROOT, slug)


def station_path(slug: str) -> str:
    return os.path.join(station_dir(slug), "station.json")


def station_id(slug: str) -> str:
    """Prefix of a station's source ids in liquidsoap ("S_kexp_live_raw"). Slugs are lowercase, so
    it can never be mistaken for a stream's ("kexp_relay")."""
    return f"S_{slug}"


def unique_station_slug(name: str) -> str:
    base = make_stub(name)
    slug, n = base, 2
    while os.path.exists(station_dir(slug)):
        slug = f"{base[:38]}{n}"
        n += 1
    return slug


def normalize_station(st: dict) -> dict:
    out = {k: st[k] for k in STATION_FIELDS if k in st}
    out["name"] = str(out.get("name") or out["slug"])[:80]
    out["url"] = str(out.get("url") or "")
    out["timezone"] = str(out.get("timezone") or "UTC")
    out["description"] = str(out.get("description") or "")[:200]
    art = str(out.get("artwork_url") or "").strip()
    out["artwork_url"] = art if art.lower().startswith(("http://", "https://")) and len(art) <= 500 else ""
    if out.get("recording_mode") not in ("aac", "copy"):
        out["recording_mode"] = "aac"
    if out.get("bitrate") not in BITRATES:
        out["bitrate"] = Config.DEFAULT_BITRATE
    out["enabled"] = bool(out.get("enabled", True))
    out.setdefault("created_at", time.time())
    return out


def load_station(slug: str) -> dict | None:
    if not slug or not STUB_RE.match(slug):
        return None
    try:
        with open(station_path(slug), encoding="utf-8") as fh:
            data = json.load(fh)
        data["slug"] = slug
        return normalize_station(data)
    except (OSError, ValueError):
        return None


def save_station(station: dict) -> dict:
    """Write station.json and make sure the recording directory exists."""
    station = normalize_station(station)
    _write_json(station_path(station["slug"]), station)
    os.makedirs(os.path.join(station_dir(station["slug"]), "hls"), exist_ok=True)
    _invalidate()
    return station


def update_station(slug: str, **fields) -> dict | None:
    station = load_station(slug)
    if station is None:
        return None
    station.update(fields)
    return save_station(station)


def all_stations() -> list[dict]:
    """Every station, by name. Cached with the streams."""
    return [dict(st) for st in _snapshot()[0]]


def streams_of(slug: str) -> list[dict]:
    """A station's streams, oldest first."""
    out = [m for m in all_streams() if m["station"] == slug]
    out.sort(key=lambda m: (m.get("created_at", 0), m["stub"]))
    return out


def owner_stub(slug: str) -> str | None:
    """The stream whose segment index deletes the station's old segments (its oldest stream; every
    stream's index reads them)."""
    members = streams_of(slug)
    return members[0]["stub"] if members else None


def delete_station_files(slug: str) -> None:
    """Remove a station with its recordings. Its streams must be gone, and its recorder stopped."""
    shutil.rmtree(station_dir(slug), ignore_errors=True)
    _invalidate()


def clear_recordings(slug: str) -> None:
    """Delete a station's finished segments. liquidsoap keeps writing the current one into a
    temporary file in the directory, so the directory itself must stay."""
    hdir = os.path.join(station_dir(slug), "hls")
    os.makedirs(hdir, exist_ok=True)
    for name in os.listdir(hdir):
        if name.endswith(".ts"):
            try:
                os.remove(os.path.join(hdir, name))
            except OSError:
                pass
    for meta in streams_of(slug):
        try:
            os.remove(os.path.join(stream_dir(meta["stub"]), "hls_index.json"))
        except OSError:
            pass


# ------------------------------------------------------------------- streams
def stream_dir(stub: str) -> str:
    return os.path.join(Config.STREAMS_ROOT, stub)


def metadata_path(stub: str) -> str:
    return os.path.join(stream_dir(stub), "stream.json")


def unique_stub(name: str) -> str:
    base = make_stub(name)
    stub, n = base, 2
    while os.path.exists(stream_dir(stub)):
        stub = f"{base[:38]}{n}"
        n += 1
    return stub


def normalize_stream(meta: dict) -> dict:
    """A stream's own fields, with defaults."""
    out = {k: meta[k] for k in STREAM_FIELDS if k in meta}
    out["name"] = str(out.get("name") or out["stub"])[:80]
    out["station"] = str(out.get("station") or "")
    out["target_timezone"] = str(out.get("target_timezone") or "UTC")
    out["backup_track"] = LEGACY_BACKUP.get(out.get("backup_track"), out.get("backup_track") or "birdsong")
    if out["backup_track"] not in BACKUP_KINDS:
        out["backup_track"] = "birdsong"
    if not MOUNT_RE.match(str(out.get("mount") or "")):
        out["mount"] = out["stub"]
    out["mp3_relay"] = bool(out.get("mp3_relay", True))
    out["enabled"] = bool(out.get("enabled", True))
    now = time.time()
    out.setdefault("created_at", now)
    try:
        out["sort_order"] = float(out.get("sort_order", out["created_at"]))
    except (TypeError, ValueError):
        out["sort_order"] = float(out["created_at"])
    # Timeline grid anchor: 48 h before creation, on a 10 s boundary (see hls.py).
    out.setdefault("timeline_origin", float(int((out["created_at"] - 48 * 3600) // 10) * 10))
    return out


def merged(stream: dict, station: dict) -> dict:
    """The view of a stream that the rest of the app works with: its own fields plus its station's."""
    out = dict(stream)
    out.update({
        "station_name": station["name"],
        "station_enabled": station["enabled"],
        "url": station["url"],
        "source_timezone": station["timezone"],
        "description": station["description"],
        "artwork_url": station["artwork_url"],
        "recording_mode": station["recording_mode"],
        "bitrate": station["bitrate"],
        # Switched on means: the stream is on and its station is on (a station that is off records
        # nothing and plays nothing).
        "status": "RUNNING" if stream["enabled"] and station["enabled"] else "STOPPED",
    })
    return out


def _read_stream(stub: str) -> dict | None:
    try:
        with open(metadata_path(stub), encoding="utf-8") as fh:
            data = json.load(fh)
        data["stub"] = stub
        return normalize_stream(data)
    except (OSError, ValueError):
        return None


def load_metadata(stub: str) -> dict | None:
    """Merged view of one stream, read from disk (None when it or its station is missing)."""
    if not stub or not STUB_RE.match(stub):
        return None
    stream = _read_stream(stub)
    if stream is None:
        return None
    station = load_station(stream["station"])
    return merged(stream, station) if station else None


def save_metadata(stub: str, meta: dict) -> None:
    """Write a stream's own fields (the station's fields in a merged view are not stored)."""
    _write_json(metadata_path(stub), normalize_stream({**meta, "stub": stub}))
    _invalidate()


def update_metadata(stub: str, **fields) -> dict | None:
    meta = load_metadata(stub)
    if meta is None:
        return None
    meta.update(fields)
    save_metadata(stub, meta)
    return load_metadata(stub)


def resolve(name: str) -> dict | None:
    """Merged view of a stream addressed by its stub or its public URL name (mount)."""
    if not name or not MOUNT_RE.match(name):
        return None
    if STUB_RE.match(name):
        meta = load_metadata(name)
        if meta is not None:
            return meta
    for meta in all_streams():
        if meta.get("mount") == name:
            return meta
    return None


def mount_taken(mount: str, exclude_stub: str | None = None) -> bool:
    for meta in all_streams():
        if meta["stub"] == exclude_stub:
            continue
        if meta.get("mount") == mount or meta["stub"] == mount:
            return True
    return False


_ALL_TTL = 2.0
_all_cache: tuple[float, list[dict], list[dict]] | None = None


def _invalidate() -> None:
    global _all_cache
    _all_cache = None


def _snapshot() -> tuple[list[dict], list[dict]]:
    """(stations, merged streams) from disk, cached for two seconds (status cards call this per
    stream); saving or deleting anything clears the cache."""
    global _all_cache
    now = time.monotonic()
    if _all_cache is not None and now - _all_cache[0] < _ALL_TTL:
        return _all_cache[1], _all_cache[2]
    stations = {}
    try:
        names = sorted(os.listdir(Config.STATIONS_ROOT))
    except FileNotFoundError:
        names = []
    for slug in names:
        station = load_station(slug)
        if station:
            stations[slug] = station
    out = []
    try:
        names = sorted(os.listdir(Config.STREAMS_ROOT))
    except FileNotFoundError:
        names = []
    for stub in names:
        if not STUB_RE.match(stub):
            continue
        stream = _read_stream(stub)
        if stream and stream["station"] in stations:
            out.append(merged(stream, stations[stream["station"]]))
    out.sort(key=lambda m: (m.get("sort_order", 0), m.get("created_at", 0)))
    station_list = sorted(stations.values(), key=lambda st: (st["name"].lower(), st["slug"]))
    _all_cache = (now, station_list, out)
    return station_list, out


def all_streams() -> list[dict]:
    """Merged view of every stream, in card order."""
    return [dict(m) for m in _snapshot()[1]]


def set_order(stubs: list[str]) -> int:
    """Persist a manual card order; unknown stubs are ignored, missing ones keep their place at the end."""
    known = {m["stub"]: m for m in all_streams()}
    n = 0
    for i, stub in enumerate(stubs):
        meta = known.get(stub)
        if meta is None:
            continue
        meta["sort_order"] = float(i)
        save_metadata(stub, meta)
        n += 1
    rest = [m for m in known.values() if m["stub"] not in stubs]
    for j, meta in enumerate(rest):
        meta["sort_order"] = float(n + j)
        save_metadata(meta["stub"], meta)
    return n


def link_stream(stub: str, station: str) -> None:
    """Point the stream's hls/ and fallback/ at its station's."""
    sdir = stream_dir(stub)
    os.makedirs(sdir, exist_ok=True)
    for name in LINKED:
        path = os.path.join(sdir, name)
        target = os.path.join("..", "..", "stations", station, name)
        if os.path.islink(path):
            if os.readlink(path) == target:
                continue
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            os.remove(path)
        os.makedirs(os.path.join(station_dir(station), name), exist_ok=True)
        os.symlink(target, path)


def write_stream(meta: dict) -> dict:
    """Create or update a stream (its station must exist): stream.json and the links. Returns the
    merged view."""
    stream = normalize_stream(meta)
    if load_station(stream["station"]) is None:
        raise ValueError(f"stream {stream['stub']}: unknown station {stream['station']!r}")
    save_metadata(stream["stub"], stream)
    link_stream(stream["stub"], stream["station"])
    return load_metadata(stream["stub"])


def delete_stream_files(stub: str) -> None:
    shutil.rmtree(stream_dir(stub), ignore_errors=True)   # does not follow the links into the station
    _invalidate()


# ------------------------------------------------------------ liquidsoap
def _render(template_name: str, mapping: dict) -> str:
    with open(os.path.join(Config.LIQUIDSOAP_TEMPLATES, template_name), encoding="utf-8") as fh:
        return Template(fh.read()).substitute(mapping)


def _liq_str(value: str) -> str:
    """Escape a value for a double-quoted liquidsoap string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("#{", "#\\{")


def backup_source_definition(kind: str, copy_mode: bool = False, sid: str = "") -> str:
    """The relay's safety-net source. ``copy_mode`` also covers relays that cannot use the
    station's PCM "live" source (only one relay per station can)."""
    fb = Config.FALLBACK_AUDIO_ROOT
    bid = f"{sid}_backup" if sid else "backup"
    if kind == "live" and copy_mode:
        # In copy mode the recorded "live" source is encoded packets, which cannot feed the PCM relay
        # chain; the playlist already fills gaps with live audio, so the relay just needs a safety net.
        return f'backup = blank(id="{bid}")'
    if kind == "birdsong":
        return f'backup = mksafe(playlist(id="{bid}", mode="normal", reload_mode="never", "{fb}/birdsong"))'
    if kind == "voice":
        return f'backup = mksafe(playlist(id="{bid}", mode="normal", reload_mode="never", "{fb}/voices"))'
    if kind == "live":
        return "backup = mksafe(live)"
    return f'backup = blank(id="{bid}")'


def records(station: dict) -> bool:
    """Whether a station's recorder runs: it is switched on and has a stream to record for."""
    return bool(station.get("enabled")) and bool(streams_of(station["slug"]))


def relays(meta: dict) -> bool:
    """Whether this stream runs an MP3 relay (switched on, MP3 stream enabled)."""
    return meta.get("status") == "RUNNING" and bool(meta.get("mp3_relay", True))


def render_section(station: dict, members: list[dict], server_cfg: dict) -> str:
    """A station's part of the liquidsoap script: its recorder and the MP3 relay of each of its
    streams that has one ("" when the station is off or has no streams)."""
    slug = station["slug"]
    if not station.get("enabled") or not members:
        return ""
    sid = station_id(slug)
    copy_mode = station["recording_mode"] == "copy"
    common = {
        "user_agent": _liq_str(USER_AGENT),
        "icecast_host": Config.ICECAST_PRIVATE_HOST,
        "icecast_port": Config.ICECAST_PRIVATE_PORT,
        "icecast_source_password": _liq_str(server_cfg["icecast_source_password"]),
        "source_buffer": _liq_float(server_cfg.get("source_buffer_seconds", 5)),
        "source_buffer_max": _liq_float(server_cfg.get("source_buffer_max_seconds", 40)),
        "source_timeout": _liq_float(server_cfg.get("source_timeout_seconds", 20)),
        "relay_buffer": _liq_float(server_cfg.get("relay_buffer_seconds", 4)),
        "relay_buffer_max": _liq_float(server_cfg.get("relay_buffer_max_seconds", 20)),
    }
    parts = [_render("recorder.liq", {
        **common,
        "sid": sid,
        "stream_input": _liq_str(station["url"]),
        "record_encoder": ('%ffmpeg(format="mpegts", %audio.copy)' if copy_mode
                           else '%ffmpeg(format="mpegts", %audio(codec="aac", b="' + station["bitrate"] + '", ar=44100, channels=2))'),
        "record_bandwidth": _bandwidth(station["bitrate"]),
        "hls_dir": os.path.join(station_dir(slug), "hls"),
        "events_log": os.path.join(station_dir(slug), "events.log"),
    })]
    relayed = [m for m in members if relays(m)]
    public = (server_cfg.get("public_base_url") or "").rstrip("/")
    for n, meta in enumerate(relayed):
        stub = meta["stub"]
        mount = meta.get("mount") or stub
        # Each relay sits in its own function: the templates reuse variable names.
        parts.append(f"  def relay_{stub}() =\n" + _render("relay.liq", {
            **common,
            "sid": stub,
            "stream_name": _liq_str(meta["name"]),
            "stream_description": _liq_str(station.get("description") or ""),
            "stream_mount": mount,
            "relay_playlist_url": f"{Config.RELAY_BASE_URL}/hls/{stub}/relay.m3u8",
            "title_url": f"{Config.WEB_PRIVATE_URL}/api/streams/{stub}/title",
            "stream_url": _liq_str(f"{public}/player/{mount}" if public else ""),
            # The "live" backup's safety net is the station's PCM source, for one relay only (a
            # source cannot feed several relay clocks) and not in copy mode, where it is encoded
            # packets; the others get silence. The playlist already fills long gaps with live audio.
            "backup_source": backup_source_definition(meta.get("backup_track", "birdsong"), copy_mode or n > 0, sid=stub),
        }) + f"\n    ()\n  end\n  relay_{stub}()")
    what = "recorder" + (f" + {len(relayed)} MP3 relay{'' if len(relayed) == 1 else 's'}" if relayed else "")
    title = station["name"].replace("\n", " ")
    return (f"# --- {title} ({slug}): {what}\n"
            f"def station_{slug}() =\n" + "\n".join(parts) + "\n  ()\nend\n"
            f"station_{slug}()\n")


def render_script(server_cfg: dict) -> str:
    """The whole liquidsoap script: header plus one section per station that is switched on."""
    sections = [sec for sec in (render_section(st, streams_of(st["slug"]), server_cfg) for st in all_stations()) if sec]
    failed_dir = os.path.join(Config.DATA_ROOT, "liquidsoap", "failed")
    return _render("engine.liq", {"failed_dir": failed_dir}) + "\n" + "\n".join(sections)


def _bandwidth(bitrate: str) -> int:
    """Bits per second for an "128k" style bitrate (HLS BANDWIDTH; copy mode cannot infer it)."""
    try:
        return int(str(bitrate).rstrip("k")) * 1000
    except ValueError:
        return 128000


def _liq_float(value) -> str:
    """Liquidsoap float literal (always with a decimal point)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.0
    return f"{v:.1f}"


# ---------------------------------------------------------- fallback sets
# Fallback audio is encoded at the station's bitrate, so the sets belong to the station; each
# stream reaches them through its fallback/ link.
def fallback_dir(slug: str, kind: str) -> str:
    return os.path.join(station_dir(slug), "fallback", kind)


def fallback_ready(slug: str, kind: str) -> bool:
    return os.path.exists(os.path.join(fallback_dir(slug, kind), ".done"))


def run_segmenter(source_def: str, out_dir: str, bitrate: str, name_expr: str,
                  timeout: int = 600, max_segments: int = 0) -> subprocess.CompletedProcess:
    """Run the one-shot liquidsoap segmenter (faster than real time) into ``out_dir``."""
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    script = _render("segment_files.liq", {
        "source_def": source_def, "out_dir": out_dir, "bitrate": bitrate, "name_expr": name_expr,
        "max_segments": int(max_segments),
    })
    script_path = os.path.join(out_dir, "segment.liq")
    with open(script_path, "w", encoding="utf-8") as fh:
        fh.write(script)
    env = dict(os.environ, TZ="UTC", HOME=os.environ.get("HOME", "/home/streamer"))
    return subprocess.run([Config.LIQUIDSOAP_BIN, script_path], capture_output=True, text=True,
                          timeout=timeout, env=env)


FALLBACK_SEGMENTS = 8  # ~80 s of looped fallback audio per set


def fallback_source_def(kind: str) -> str:
    """Looping source; the segmenter stops after FALLBACK_SEGMENTS full segments."""
    fb = Config.FALLBACK_AUDIO_ROOT
    if kind == "birdsong":
        return f's = playlist(mode="normal", loop=true, reload_mode="never", "{fb}/birdsong")'
    if kind == "voice":
        return f's = playlist(mode="normal", loop=true, reload_mode="never", "{fb}/voices")'
    return "s = blank()"


def fallback_kinds(slug: str) -> set[str]:
    """The sets a station needs: silence, plus what its streams chose."""
    wanted = {m.get("backup_track", "birdsong") for m in streams_of(slug)} | {"silence"}
    wanted.discard("live")
    return wanted


def ensure_fallback_sets(station: dict, log=None) -> None:
    """Generate the station's missing codec-matched fallback segments."""
    slug = station["slug"]
    bitrate = station.get("bitrate", Config.DEFAULT_BITRATE)
    for kind in sorted(fallback_kinds(slug)):
        if fallback_ready(slug, kind):
            continue
        if log:
            log(f"[{slug}] generating {kind} fallback segments at {bitrate}")
        try:
            res = run_segmenter(fallback_source_def(kind), fallback_dir(slug, kind), bitrate,
                                FALLBACK_NAME_EXPR, max_segments=FALLBACK_SEGMENTS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if log:
                log(f"[{slug}] segmenter for {kind} failed: {exc}")
            continue
        if res.returncode != 0 and log:
            log(f"[{slug}] segmenter for {kind} exited {res.returncode}: {res.stdout[-800:]}")
        if glob.glob(os.path.join(fallback_dir(slug, kind), "*.ts")):
            open(os.path.join(fallback_dir(slug, kind), ".done"), "w").close()


def rebuild_fallback_sets(station: dict, log=None) -> None:
    """After a bitrate change. The directory stays (streams link to it); its sets are replaced."""
    root = os.path.join(station_dir(station["slug"]), "fallback")
    if os.path.isdir(root):
        for kind in os.listdir(root):
            shutil.rmtree(os.path.join(root, kind), ignore_errors=True)
    ensure_fallback_sets(station, log=log)
