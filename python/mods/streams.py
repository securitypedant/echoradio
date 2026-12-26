"""Stream definitions: metadata files, liquidsoap scripts, supervisor programs, fallback sets.

Everything here works without a Flask application context so that
``bootstrap.py`` can use it before the web app starts.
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
STUB_RE = re.compile(r"^[a-z0-9]{1,40}$")
# Public URL name (icecast mount, /listen/<mount>, /player/<mount>, /hls/<mount>/*.m3u8)
MOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


# ----------------------------------------------------------------- metadata
def stream_dir(stub: str) -> str:
    return os.path.join(Config.STREAMS_ROOT, stub)


def metadata_path(stub: str) -> str:
    return os.path.join(stream_dir(stub), "metadata.json")


def make_stub(name: str) -> str:
    stub = re.sub(r"[^a-zA-Z0-9]", "", name).lower()[:40]
    return stub or "stream"


def unique_stub(name: str) -> str:
    base = make_stub(name)
    stub, n = base, 2
    while os.path.exists(stream_dir(stub)):
        stub = f"{base}{n}"
        n += 1
    return stub


def normalize_metadata(meta: dict) -> dict:
    """Fill defaults and translate v1 fields."""
    meta = dict(meta)
    meta["backup_track"] = LEGACY_BACKUP.get(meta.get("backup_track"), meta.get("backup_track") or "birdsong")
    if meta["backup_track"] not in BACKUP_KINDS:
        meta["backup_track"] = "birdsong"
    meta.setdefault("bitrate", Config.DEFAULT_BITRATE)
    if meta["bitrate"] not in BITRATES:
        meta["bitrate"] = Config.DEFAULT_BITRATE
    meta.setdefault("status", "STOPPED")
    meta.setdefault("description", "")
    if not MOUNT_RE.match(str(meta.get("mount") or "")):
        meta["mount"] = meta["stub"]
    meta["mp3_relay"] = bool(meta.get("mp3_relay", True))
    rf = str(meta.get("record_from") or "")
    meta["record_from"] = rf if STUB_RE.match(rf) and rf != meta.get("stub") else ""
    if meta.get("recording_mode") not in ("aac", "copy"):
        meta["recording_mode"] = "aac"
    art = str(meta.get("artwork_url") or "").strip()
    meta["artwork_url"] = art if art.lower().startswith(("http://", "https://")) and len(art) <= 500 else ""
    now = time.time()
    meta.setdefault("created_at", now)
    try:
        meta["sort_order"] = float(meta.get("sort_order", meta["created_at"]))
    except (TypeError, ValueError):
        meta["sort_order"] = float(meta["created_at"])
    # Timeline grid anchor: 48 h before creation, on a 10 s boundary (see hls.py).
    meta.setdefault("timeline_origin", float(int((meta["created_at"] - 48 * 3600) // 10) * 10))
    return meta


def load_metadata(stub: str) -> dict | None:
    try:
        with open(metadata_path(stub), encoding="utf-8") as fh:
            return normalize_metadata(json.load(fh))
    except (OSError, ValueError):
        return None


def save_metadata(stub: str, meta: dict) -> None:
    os.makedirs(stream_dir(stub), exist_ok=True)
    tmp = metadata_path(stub) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    os.replace(tmp, metadata_path(stub))
    _invalidate()


def update_metadata(stub: str, **fields) -> dict | None:
    meta = load_metadata(stub)
    if meta is None:
        return None
    meta.update(fields)
    save_metadata(stub, meta)
    return meta


def resolve(name: str) -> dict | None:
    """Metadata for a stream addressed by its stub or its public URL name (mount)."""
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
_all_cache: tuple[float, list[dict]] | None = None


def _invalidate() -> None:
    global _all_cache
    _all_cache = None


def all_streams() -> list[dict]:
    """Every stream's metadata, in card order. Cached for two seconds (status cards and the shared
    recording lookups call this per stream); saving or deleting a stream clears the cache."""
    global _all_cache
    now = time.monotonic()
    if _all_cache is not None and now - _all_cache[0] < _ALL_TTL:
        return [dict(m) for m in _all_cache[1]]
    out = _scan_streams()
    _all_cache = (now, out)
    return [dict(m) for m in out]


def _scan_streams() -> list[dict]:
    out = []
    try:
        names = sorted(os.listdir(Config.STREAMS_ROOT))
    except FileNotFoundError:
        return out
    for stub in names:
        if not STUB_RE.match(stub):
            continue
        meta = load_metadata(stub)
        if meta:
            out.append(meta)
    out.sort(key=lambda m: (m.get("sort_order", 0), m.get("created_at", 0)))
    return out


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


# ------------------------------------------------------------ liquidsoap
def _render(template_name: str, mapping: dict) -> str:
    with open(os.path.join(Config.LIQUIDSOAP_TEMPLATES, template_name), encoding="utf-8") as fh:
        return Template(fh.read()).substitute(mapping)


def _liq_str(value: str) -> str:
    """Escape a value for a double-quoted liquidsoap string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("#{", "#\\{")


def backup_source_definition(kind: str, copy_mode: bool = False, sid: str = "") -> str:
    """The relay's safety-net source. ``copy_mode`` also covers streams without a PCM "live"
    source of their own (shared recording, or no recorder in this section)."""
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


def records(meta: dict) -> bool:
    """Whether this stream runs its own recorder (it records for itself and is switched on)."""
    return meta.get("status") == "RUNNING" and not is_shared(meta)


def relays(meta: dict) -> bool:
    """Whether this stream runs an MP3 relay (switched on, MP3 stream enabled)."""
    return meta.get("status") == "RUNNING" and bool(meta.get("mp3_relay", True))


def render_section(meta: dict, server_cfg: dict) -> str:
    """This stream's part of the liquidsoap script ("" when it needs nothing from liquidsoap)."""
    stub = meta["stub"]
    rec, rel = records(meta), relays(meta)
    if not rec and not rel:
        return ""
    meta = with_station(meta)
    mapping = {
        "sid": stub,
        "stream_name": _liq_str(meta["name"]),
        "stream_description": _liq_str(meta.get("description") or ""),
        "stream_input": _liq_str(meta["url"]),
        "stream_mount": meta.get("mount") or stub,
        "user_agent": _liq_str(USER_AGENT),
        "record_encoder": ('%ffmpeg(format="mpegts", %audio.copy)' if meta.get("recording_mode") == "copy"
                           else '%ffmpeg(format="mpegts", %audio(codec="aac", b="' + meta.get("bitrate", Config.DEFAULT_BITRATE) + '", ar=44100, channels=2))'),
        "record_bandwidth": _bandwidth(meta.get("bitrate", Config.DEFAULT_BITRATE)),
        "hls_dir": os.path.join(stream_dir(stub), "hls"),
        "relay_playlist_url": f"{Config.RELAY_BASE_URL}/hls/{stub}/relay.m3u8",
        "title_url": f"{Config.WEB_PRIVATE_URL}/api/streams/{stub}/title",
        "events_log": os.path.join(stream_dir(stub), "events.log"),
        "stream_url": _liq_str(f"{(server_cfg.get('public_base_url') or '').rstrip('/')}/player/{meta.get('mount') or stub}"
                               if server_cfg.get("public_base_url") else ""),
        # Without a PCM "live" source in this section (copy mode, or a shared recording) the
        # "live" backup falls back to silence; the playlist already fills long gaps with live audio.
        "backup_source": backup_source_definition(meta.get("backup_track", "birdsong"),
                                                  meta.get("recording_mode") == "copy" or not rec, sid=stub),
        "icecast_host": Config.ICECAST_PRIVATE_HOST,
        "icecast_port": Config.ICECAST_PRIVATE_PORT,
        "icecast_source_password": _liq_str(server_cfg["icecast_source_password"]),
        "source_buffer": _liq_float(server_cfg.get("source_buffer_seconds", 5)),
        "source_buffer_max": _liq_float(server_cfg.get("source_buffer_max_seconds", 40)),
        "source_timeout": _liq_float(server_cfg.get("source_timeout_seconds", 20)),
        "relay_buffer": _liq_float(server_cfg.get("relay_buffer_seconds", 4)),
        "relay_buffer_max": _liq_float(server_cfg.get("relay_buffer_max_seconds", 20)),
    }
    parts = [_render("recorder.liq", mapping)] if rec else []
    if rel:
        parts.append(_render("relay.liq", mapping))
    what = " + ".join(w for w, on in (("recorder", rec), ("MP3 relay", rel)) if on)
    title = meta["name"].replace("\n", " ")
    return (f"# --- {title} ({stub}): {what}\n"
            f"def stream_{stub}() =\n" + "\n".join(parts) + "\n  ()\nend\n"
            f"stream_{stub}()\n")


def render_script(all_meta: list[dict], server_cfg: dict) -> str:
    """The whole liquidsoap script: header plus one section per stream that needs one."""
    sections = [sec for sec in (render_section(m, server_cfg) for m in all_meta) if sec]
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


# ------------------------------------------------------- shared recordings
# A stream can use another stream's recording instead of recording the same station again (the
# same station played back in several time zones). Its hls/ directory and events.log are then
# symlinks to the recording stream's, so everything that reads segments works unchanged, while its
# timeline state, fallback sets, markers and guide stay its own. It never prunes or clears the files.
SHARED_FILES = ("hls", "events.log")
RECORDING_FIELDS = ("url", "source_timezone", "recording_mode", "bitrate")


def is_shared(meta: dict) -> bool:
    return bool(meta.get("record_from"))


def recorder_stub(meta: dict) -> str:
    """Stub of the stream whose recording this stream plays (itself unless shared)."""
    return meta.get("record_from") or meta["stub"]


def followers_of(stub: str) -> list[dict]:
    return [m for m in all_streams() if m.get("record_from") == stub]


def recording_streams(exclude: str | None = None) -> list[dict]:
    """Streams that record for themselves (candidates to share a recording from)."""
    return [m for m in all_streams() if not is_shared(m) and m["stub"] != exclude]


def resolve_shared(meta: dict) -> dict:
    """Validate ``record_from`` and copy the recording's properties from the recording stream.

    An unknown or itself-shared recording stream (no chains) turns the stream back into one that
    records for itself."""
    rf = meta.get("record_from")
    if not rf:
        return meta
    leader = load_metadata(rf)
    if leader is None or is_shared(leader) or rf == meta["stub"]:
        meta["record_from"] = ""
        return meta
    for k in RECORDING_FIELDS:
        meta[k] = leader.get(k)
    return meta


# What a sharing stream takes from its recording stream when its own value is blank.
INHERITED_FIELDS = ("description", "artwork_url")


def with_station(meta: dict) -> dict:
    """``meta`` as shown and played: a stream sharing a recording uses the recording stream's
    description and artwork where its own are blank. Never save the result."""
    if not is_shared(meta) or all(meta.get(k) for k in INHERITED_FIELDS):
        return meta
    leader = next((m for m in all_streams() if m["stub"] == meta["record_from"]), None)
    if leader is None:
        return meta
    out = dict(meta)
    for k in INHERITED_FIELDS:
        if not out.get(k):
            out[k] = leader.get(k) or ""
    return out


def _replace_with_link(path: str, target: str, attempts: int = 5) -> None:
    """Make ``path`` a symlink to ``target``. An existing directory (the stream's own recordings,
    replaced by the shared ones) is moved aside atomically and deleted; a recorder that is still
    running may recreate it in between, hence the retries."""
    for _ in range(attempts):
        if os.path.isdir(path) and not os.path.islink(path):
            aside = f"{path}.old-{time.time_ns()}"
            os.rename(path, aside)
            shutil.rmtree(aside, ignore_errors=True)
        try:
            os.symlink(target, path)
            return
        except FileExistsError:
            time.sleep(0.2)
    raise OSError(f"could not replace {path} with a link to {target}")


def link_recording(meta: dict) -> None:
    """Point hls/ and events.log at the recording stream's (shared) or make them real (own)."""
    sdir = stream_dir(meta["stub"])
    os.makedirs(sdir, exist_ok=True)
    rf = meta.get("record_from")
    for name in SHARED_FILES:
        path = os.path.join(sdir, name)
        target = os.path.join("..", rf, name) if rf else None
        if os.path.islink(path):
            if target and os.readlink(path) == target:
                continue
            os.unlink(path)
        elif target and os.path.exists(path) and not os.path.isdir(path):
            os.remove(path)
        if target:
            if name == "hls":
                os.makedirs(os.path.join(stream_dir(rf), "hls"), exist_ok=True)
            _replace_with_link(path, target)
    if not rf:
        os.makedirs(os.path.join(sdir, "hls"), exist_ok=True)


def delete_stream_files(stub: str) -> None:
    shutil.rmtree(stream_dir(stub), ignore_errors=True)   # does not follow the shared-recording symlinks
    _invalidate()


# ---------------------------------------------------------- fallback sets
def fallback_dir(stub: str, kind: str) -> str:
    return os.path.join(stream_dir(stub), "fallback", kind)


def fallback_ready(stub: str, kind: str) -> bool:
    return os.path.exists(os.path.join(fallback_dir(stub, kind), ".done"))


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


def ensure_fallback_sets(meta: dict, kinds: tuple[str, ...] | None = None, log=None) -> None:
    """Generate codec-matched fallback segments for the stream (silence + its chosen kind)."""
    stub = meta["stub"]
    bitrate = meta.get("bitrate", Config.DEFAULT_BITRATE)
    wanted = set(kinds or ("silence", meta.get("backup_track", "birdsong")))
    wanted.discard("live")
    wanted.add("silence")
    for kind in sorted(wanted):
        if fallback_ready(stub, kind):
            continue
        if log:
            log(f"[{stub}] generating {kind} fallback segments at {bitrate}")
        try:
            res = run_segmenter(fallback_source_def(kind), fallback_dir(stub, kind), bitrate,
                                FALLBACK_NAME_EXPR, max_segments=FALLBACK_SEGMENTS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if log:
                log(f"[{stub}] segmenter for {kind} failed: {exc}")
            continue
        if res.returncode != 0 and log:
            log(f"[{stub}] segmenter for {kind} exited {res.returncode}: {res.stdout[-800:]}")
        if glob.glob(os.path.join(fallback_dir(stub, kind), "*.ts")):
            open(os.path.join(fallback_dir(stub, kind), ".done"), "w").close()


def rebuild_fallback_sets(meta: dict, log=None) -> None:
    shutil.rmtree(os.path.join(stream_dir(meta["stub"]), "fallback"), ignore_errors=True)
    ensure_fallback_sets(meta, log=log)


# --------------------------------------------------------------- creation
def materialize(meta: dict, server_cfg: dict | None = None, fallback: bool = True, log=None) -> dict:
    """Write metadata, the shared-recording links and (optionally) fallback sets for a stream.
    The liquidsoap script covers all streams: see mods/engine.py."""
    meta = resolve_shared(normalize_metadata(meta))
    save_metadata(meta["stub"], meta)
    link_recording(meta)
    if fallback:
        ensure_fallback_sets(meta, log=log)
    return meta
