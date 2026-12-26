"""The stations file: every station and its streams in one JSON document.

A *station* is what gets recorded (URL, timezone, quality, artwork, programme guide); each of its
*streams* plays that recording in one timezone. The file is the supported way to create or change
stations and streams from code: the server validates it, fills in defaults (names, slugs, URL
names) and writes the definitions. See docs/stations-file.md for the format.

No Flask dependency: bootstrap (first-boot seed) and the ``echoconfig`` command use it too.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass, field
from zoneinfo import available_timezones

import bcrypt

import delay as delay_mod
from mods import guide, streams
from mods.config import Config, TUNABLE_BOUNDS, load_server_config, new_server_config, save_server_config

VERSION = 1

TOP_KEYS = {"version", "server", "stations"}
STATION_KEYS = {"name", "slug", "url", "timezone", "description", "artwork_url", "recording_mode", "bitrate",
                "backup", "guide", "enabled", "streams"}
STREAM_KEYS = {"timezone", "name", "slug", "mount", "mp3_relay", "backup", "enabled"}
# Accepted from 2.3 files and ignored: description and artwork belong to the station now.
IGNORED_STREAM_KEYS = {"description", "artwork_url"}
GUIDE_KEYS = {"provider", "service", "manual"}
SERVER_KEYS = ({"admin_password", "icecast_admin_password", "icecast_source_password", "public_base_url",
                "retention_hours", "dvr_hours"} | set(TUNABLE_BOUNDS))
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_BAD_PASSWORD_CHARS = "<>&\"'"


@dataclass
class Result:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stubs: list[str] = field(default_factory=list)            # streams written
    created: list[str] = field(default_factory=list)          # of those, the new ones
    stations: list[str] = field(default_factory=list)         # stations written
    unlisted: list[str] = field(default_factory=list)         # existing streams the file does not mention
    unlisted_stations: list[str] = field(default_factory=list)  # existing stations it does not mention
    server: dict | None = None                                # validated "server" section
    # [{"station": {...}, "guide": {...} | None, "new": bool, "streams": [{"meta": {...}, "new": bool}]}]
    plan: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def planned_streams(self) -> list[dict]:
        return [item for st in self.plan for item in st["streams"]]


# ------------------------------------------------------------------ validation
def _text(result: Result, where: str, obj: dict, key: str, limit: int, required: bool = False) -> str:
    value = obj.get(key)
    if value is None or value == "":
        if required:
            result.errors.append(f"{where}.{key}: required")
        return ""
    if not isinstance(value, str):
        result.errors.append(f"{where}.{key}: must be text")
        return ""
    value = value.strip()
    if len(value) > limit:
        result.errors.append(f"{where}.{key}: at most {limit} characters")
    return value


def _flag(result: Result, where: str, obj: dict, key: str, default: bool) -> bool:
    value = obj.get(key, default)
    if not isinstance(value, bool):
        result.errors.append(f"{where}.{key}: must be true or false")
        return default
    return value


def _choice(result: Result, where: str, obj: dict, key: str, allowed, default: str) -> str:
    value = obj.get(key, default)
    if value not in allowed:
        result.errors.append(f"{where}.{key}: must be one of {', '.join(sorted(allowed))}")
        return default
    return value


def _http_url(result: Result, where: str, obj: dict, key: str, limit: int, required: bool = False) -> str:
    value = _text(result, where, obj, key, limit, required)
    if value and not value.lower().startswith(("http://", "https://")):
        result.errors.append(f"{where}.{key}: must start with http:// or https://")
    return value


def _unknown(result: Result, where: str, obj: dict, known: set) -> None:
    for key in sorted(set(obj) - known):
        result.errors.append(f"{where}.{key}: unknown key")


def _zone(result: Result, where: str, obj: dict, zones: set) -> str:
    value = obj.get("timezone")
    if not isinstance(value, str) or value not in zones:
        result.errors.append(f"{where}.timezone: {'required' if not value else 'unknown timezone ' + repr(value)} "
                             "(an IANA name such as Europe/London, or Etc/GMT+8 for a fixed UTC-8)")
        return "UTC"
    return value


def _guide(result: Result, where: str, value, url: str) -> dict | None:
    """Validated guide settings, or None when the station has no "guide" key."""
    if value is None:
        return None
    if not isinstance(value, dict):
        result.errors.append(f"{where}: must be an object")
        return None
    _unknown(result, where, value, GUIDE_KEYS)
    provider = _choice(result, where, value, "provider", guide.PROVIDERS, "none")
    service = _text(result, where, value, "service", 300)
    if provider not in guide.DAY_FETCHERS:
        service = ""
    elif service and not guide.valid_service(provider, service):
        result.errors.append(f"{where}.service: not a valid {provider} service id")
    manual = []
    entries = value.get("manual") or []
    if not isinstance(entries, list) or len(entries) > 60:
        result.errors.append(f"{where}.manual: must be a list of at most 60 entries")
        entries = []
    for i, e in enumerate(entries):
        ew = f"{where}.manual[{i}]"
        if not isinstance(e, dict):
            result.errors.append(f"{ew}: must be an object")
            continue
        days = e.get("days")
        if (not isinstance(days, list) or not days
                or not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days)):
            result.errors.append(f"{ew}.days: a list of weekdays, 0 (Monday) to 6 (Sunday)")
            days = []
        start, end = str(e.get("start", "")), str(e.get("end", ""))
        for key, v in (("start", start), ("end", end)):
            if not _TIME_RE.match(v):
                result.errors.append(f"{ew}.{key}: a time such as 06:30")
        title = _text(result, ew, e, "title", 120, required=True)
        manual.append({"days": sorted(set(days)), "start": start, "end": end, "title": title,
                       "subtitle": _text(result, ew, e, "subtitle", 120)})
    return {"provider": provider, "service": service, "manual": manual}


def _server(result: Result, value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        result.errors.append("server: must be an object")
        return None
    _unknown(result, "server", value, SERVER_KEYS)
    out: dict = {}
    for key in ("icecast_admin_password", "icecast_source_password"):
        if key in value:
            pw = value[key]
            if not isinstance(pw, str) or not pw.strip() or any(c in pw for c in _BAD_PASSWORD_CHARS):
                result.errors.append(f"server.{key}: non-empty text without < > & \" or '")
            else:
                out[key] = pw.strip()
    if "admin_password" in value:
        pw = value["admin_password"]
        if not isinstance(pw, str):
            result.errors.append("server.admin_password: must be text (\"\" switches the admin password off)")
        else:
            out["admin_password"] = pw
    if "public_base_url" in value:
        out["public_base_url"] = _http_url(result, "server", value, "public_base_url", 300).rstrip("/")
    for key in ("retention_hours", "dvr_hours", *TUNABLE_BOUNDS):
        if key in value:
            v = value[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                result.errors.append(f"server.{key}: must be a number")
            else:
                out[key] = v
    return out


def check(doc, existing: list[dict] | None = None, existing_stations: list[dict] | None = None) -> Result:
    """Validate a stations document and work out the definitions it stands for.

    Streams are matched to existing ones by slug. A station is matched by its ``slug``; without
    one it is the station its listed streams already belong to, else a new one named after it."""
    result = Result()
    if not isinstance(doc, dict):
        result.errors.append("The file must contain a JSON object with a \"stations\" list.")
        return result
    _unknown(result, "file", doc, TOP_KEYS)
    if doc.get("version", VERSION) != VERSION:
        result.errors.append(f"version: this server reads version {VERSION}")
    result.server = _server(result, doc.get("server"))
    stations = doc.get("stations")
    if not isinstance(stations, list):
        result.errors.append("stations: required, a list")
        return result

    existing = streams.all_streams() if existing is None else existing
    existing_stations = streams.all_stations() if existing_stations is None else existing_stations
    by_stub = {m["stub"]: m for m in existing}
    by_slug = {st["slug"]: st for st in existing_stations}
    zones = available_timezones()
    slugs: dict[str, str] = {}          # stream slug -> where it was defined
    mounts: dict[str, str] = {}
    station_slugs: dict[str, str] = {}

    for si, st in enumerate(stations):
        sw = f"stations[{si}]"
        if not isinstance(st, dict):
            result.errors.append(f"{sw}: must be an object")
            continue
        _unknown(result, sw, st, STATION_KEYS)
        name = _text(result, sw, st, "name", 80, required=True)
        url = _http_url(result, sw, st, "url", 2000, required=True)
        tz = _zone(result, sw, st, zones)
        station = {
            "name": name, "url": url, "timezone": tz,
            "description": _text(result, sw, st, "description", 200),
            "artwork_url": _http_url(result, sw, st, "artwork_url", 500),
            "recording_mode": _choice(result, sw, st, "recording_mode", ("aac", "copy"), "aac"),
            "bitrate": _choice(result, sw, st, "bitrate", streams.BITRATES, Config.DEFAULT_BITRATE),
            "enabled": _flag(result, sw, st, "enabled", True),
        }
        backup = _choice(result, sw, st, "backup", streams.BACKUP_KINDS, "birdsong")
        guide_settings = _guide(result, f"{sw}.guide", st.get("guide"), url)
        items = st.get("streams")
        if not isinstance(items, list) or not items:
            result.errors.append(f"{sw}.streams: required, at least one stream (a timezone to play the station in)")
            items = []

        planned = []
        for ti, sm in enumerate(items):
            tw = f"{sw}.streams[{ti}]"
            if not isinstance(sm, dict):
                result.errors.append(f"{tw}: must be an object")
                continue
            _unknown(result, tw, sm, STREAM_KEYS | IGNORED_STREAM_KEYS)
            for key in sorted(IGNORED_STREAM_KEYS & set(sm)):
                result.warnings.append(f"{tw}.{key}: ignored; the description and artwork belong to the station")
            target = _zone(result, tw, sm, zones)
            sname = _text(result, tw, sm, "name", 80) or f"{name} - {delay_mod.zone_label(target)}"[:80]
            slug = sm.get("slug", streams.make_stub(sname))
            if not isinstance(slug, str) or not streams.STUB_RE.match(slug):
                result.errors.append(f"{tw}.slug: lowercase letters and digits, at most 40")
                slug = streams.make_stub(sname)
            old = by_stub.get(slug) or {}
            mount = sm.get("mount", old.get("mount") or slug)
            if not isinstance(mount, str) or not streams.MOUNT_RE.match(mount):
                result.errors.append(f"{tw}.mount: lowercase letters, digits, - and _ (at most 41, starting with a letter or digit)")
                mount = slug
            if slug in slugs:
                result.errors.append(f"{tw}.slug: {slug!r} is also used by {slugs[slug]}"
                                     + ("" if "slug" in sm else " (it is derived from the name: set \"name\" or \"slug\")"))
                continue
            slugs[slug] = tw
            if mount in mounts:
                result.errors.append(f"{tw}.mount: {mount!r} is also used by {mounts[mount]}")
            mounts[mount] = tw
            meta = {k: old[k] for k in streams.STREAM_FIELDS if k in old}
            meta.update({
                "stub": slug, "name": sname, "mount": mount, "target_timezone": target,
                "backup_track": _choice(result, tw, sm, "backup", streams.BACKUP_KINDS, backup),
                "mp3_relay": _flag(result, tw, sm, "mp3_relay", True),
                "enabled": _flag(result, tw, sm, "enabled", True),
            })
            planned.append({"meta": meta, "new": not old, "was_station": old.get("station")})

        # Which station this is.
        if "slug" in st:
            sslug = st["slug"]
            if not isinstance(sslug, str) or not streams.STUB_RE.match(sslug):
                result.errors.append(f"{sw}.slug: lowercase letters and digits, at most 40")
                sslug = streams.make_stub(name)
        else:
            sslug = next((p["was_station"] for p in planned if p["was_station"]), None) or streams.make_stub(name)
        if sslug in station_slugs:
            result.errors.append(f"{sw}.slug: {sslug!r} is also used by {station_slugs[sslug]}"
                                 + ("" if "slug" in st else " (it is derived from the name: set \"slug\")"))
            continue
        station_slugs[sslug] = sw
        station["slug"] = sslug
        was = by_slug.get(sslug)
        if was:
            station["created_at"] = was["created_at"]
        for p in planned:
            p["meta"]["station"] = sslug
        result.plan.append({"station": station, "guide": guide_settings, "new": was is None, "streams": planned})

    # Against what the file leaves alone.
    result.unlisted = sorted(stub for stub in by_stub if stub not in slugs)
    result.unlisted_stations = sorted(slug for slug in by_slug if slug not in station_slugs)
    for stub in result.unlisted:
        other = by_stub[stub]
        for mount, where in mounts.items():
            if mount in (other.get("mount"), stub):
                result.errors.append(f"{where}.mount: {mount!r} is already used by the stream “{other['name']}”, "
                                     "which is not in this file")
    for slug, where in slugs.items():
        if slug in mounts and mounts[slug] != where:
            result.errors.append(f"{mounts[slug]}.mount: {slug!r} is the slug of {where}")
    return result


# ----------------------------------------------------------------------- apply
def _apply_server(server: dict | None) -> None:
    """Merge the "server" section into server_config.json; create the file when there is none."""
    exists = os.path.exists(Config.SERVER_CONFIG_FILE)
    if exists and not server:
        return
    cfg = load_server_config(Config.SERVER_CONFIG_FILE) if exists else new_server_config()
    for key, value in (server or {}).items():
        if key == "admin_password":
            cfg["enable_admin"] = bool(value)
            cfg["admin_password"] = (bcrypt.hashpw(value.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
                                     if value else "")
        else:
            cfg[key] = value
    if "dvr_hours" in (server or {}) or "retention_hours" in (server or {}):
        cfg["dvr_hours"] = max(1, min(int(cfg.get("dvr_hours") or 4), 24))
        cfg["retention_hours"] = max(cfg["dvr_hours"] + 25, min(int(cfg.get("retention_hours") or 30), 168))
    os.makedirs(Config.DATA_ROOT, exist_ok=True)
    save_server_config(Config.SERVER_CONFIG_FILE, cfg)
    # Through load_server_config once so the tunables are clamped as the settings page clamps them.
    save_server_config(Config.SERVER_CONFIG_FILE, load_server_config(Config.SERVER_CONFIG_FILE))


def apply(doc, log=None, create_server_config: bool = False) -> Result:
    """Validate ``doc`` and, when it is valid, write the stations, their guides and the streams
    (and the "server" section). Nothing is written when there are errors. Stations and streams
    the file does not mention are left alone (``Result.unlisted``, ``Result.unlisted_stations``).

    Only definition files are written. The caller makes the running services follow: restart
    liquidsoap (``engine``), drop cached segment indexes, generate fallback audio."""
    result = check(doc)
    if result.errors:
        return result
    if result.server or create_server_config:
        _apply_server(result.server)
    before = {m["stub"]: m for m in streams.all_streams()}
    stations_before = {st["slug"]: st for st in streams.all_stations()}
    now = time.time()
    order = 0
    for item in result.plan:
        station = dict(item["station"])
        slug = station["slug"]
        was = stations_before.get(slug)
        if was and was["bitrate"] != station["bitrate"]:
            # The fallback audio is encoded at the station's bitrate: drop the sets, they are rebuilt.
            root = os.path.join(streams.station_dir(slug), "fallback")
            if os.path.isdir(root):
                for kind in os.listdir(root):
                    shutil.rmtree(os.path.join(root, kind), ignore_errors=True)
        station.setdefault("created_at", now)
        streams.save_station(station)
        result.stations.append(slug)
        if item["guide"] is not None:
            settings = dict(item["guide"])
            if settings["provider"] in guide.DAY_FETCHERS and not settings["service"]:
                try:
                    settings["service"] = guide.guess_service(settings["provider"], station["url"])
                except Exception:  # noqa: BLE001 - a lookup that fails leaves the guide without a service
                    settings["service"] = ""
            guide.save_settings(slug, settings)
        if log:
            log(f"[{slug}] station {'updated' if was else 'created'} from the stations file")
        for planned in item["streams"]:
            meta = dict(planned["meta"])
            stub = meta["stub"]
            old = before.get(stub)
            meta["sort_order"] = float(order)
            order += 1
            if old is None:
                meta["created_at"] = now + order * 0.001
                meta.pop("timeline_origin", None)
                result.created.append(stub)
            elif old["station"] != slug:
                # Another station's recordings: start the timeline afresh (its old base points elsewhere).
                try:
                    os.remove(os.path.join(streams.stream_dir(stub), "hls_index.json"))
                except OSError:
                    pass
            streams.write_stream(meta)
            result.stubs.append(stub)
            if log:
                log(f"[{stub}] stream {'created' if old is None else 'updated'} from the stations file")
    return result


def empty_stations() -> list[str]:
    """Stations left without a stream: they record nothing but still hold their recordings."""
    used = {m["station"] for m in streams.all_streams()}
    return [st["slug"] for st in streams.all_stations() if st["slug"] not in used]


# ---------------------------------------------------------------------- export
def export() -> dict:
    """The current stations and streams as a stations document (no server settings: those hold
    passwords and travel in the configuration zip). Applying the result changes nothing."""
    all_meta = streams.all_streams()
    used = []
    for meta in all_meta:                      # stations in card order of their first stream
        if meta["station"] not in used:
            used.append(meta["station"])
    out = []
    for slug in used:
        st = streams.load_station(slug)
        members = [m for m in all_meta if m["station"] == slug]
        station = {
            "name": st["name"], "slug": slug, "url": st["url"], "timezone": st["timezone"],
            "description": st["description"], "artwork_url": st["artwork_url"],
            "recording_mode": st["recording_mode"], "bitrate": st["bitrate"], "enabled": st["enabled"],
        }
        settings = guide.load_settings(slug)
        if settings["provider"] != "none":
            station["guide"] = settings
        station["streams"] = [
            {"name": m["name"], "slug": m["stub"], "mount": m.get("mount") or m["stub"],
             "timezone": m["target_timezone"], "mp3_relay": bool(m.get("mp3_relay", True)),
             "backup": m["backup_track"], "enabled": bool(m["enabled"])}
            for m in members]
        out.append(station)
    return {"version": VERSION, "stations": out}
