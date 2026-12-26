"""HTML pages and form handlers."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from zoneinfo import available_timezones

from flask import (Response, abort, current_app, flash, redirect, render_template, request, send_file,
                   session, url_for)

import delay as delay_mod
from mods import backups, disk, engine, guide, health, icecast, state, stationsfile, streams, supervisor
from mods.auth import auth_required, hash_password, is_admin
from mods.config import (Config, load_server_config, save_server_config, generate_password, new_server_config,
                         PLACEHOLDER_PASSWORD,
                         SERVER_DEFAULTS, TUNABLE_BOUNDS, LIQUIDSOAP_TUNABLES, clamp_tunable)
from mods.logger import logger
from mods.utils import grouped_timezones, stream_urls

SERVER_LOGS = ("echoradio.log", "liquidsoap.log", "web.log", "maintenance.log", "icecast.log", "nginx.log", "supervisord.log",
               "icecast-access.log", "icecast-error.log")


def first_use() -> bool:
    return not os.path.exists(Config.SERVER_CONFIG_FILE)


def first_use_redirect():
    """Send everything to the setup page until the server has been configured once."""
    if not first_use():
        return None
    allowed = {"settings", "settings_import", "static", "healthz", "stream_healthz", "api_title", "login", "about", "manifest",
               "service_worker", "fallback_preview", "api_delay"}
    if request.endpoint in allowed or request.path.startswith("/hls/"):
        return None
    return redirect(url_for("settings"))


def _meta_or_404(name: str) -> dict:
    """Stream by stub or public URL name."""
    meta = streams.resolve(name or "")
    if meta is None:
        abort(404)
    return meta


def _wants_fragment() -> bool:
    return bool(request.headers.get("HX-Request"))


# ------------------------------------------------------------------- pages
def home():
    states = state.all_states()
    return render_template("home.html", streams=states, disk=state.disk_status(),
                           urls={s["stub"]: stream_urls(s) for s in states})


def stream_card(stub: str):
    meta = _meta_or_404(stub)
    s = state.stream_state(meta)
    return render_template("_stream_card.html", s=s, urls=stream_urls(meta))


def about():
    return render_template("about.html")


def player(stub: str):
    meta = _meta_or_404(stub)
    s = state.stream_state(meta)
    return render_template("player.html", s=s, urls=stream_urls(meta))


@auth_required
def stream_detail(stub: str):
    meta = _meta_or_404(stub)
    s = state.stream_state(meta)
    return render_template("status.html", s=s, urls=stream_urls(meta),
                           retention_hours=current_app.config.get("RETENTION_HOURS", 30),
                           health=health.summary(meta["stub"], days=7))


@auth_required
def stream_detail_panel(stub: str):
    meta = _meta_or_404(stub)
    s = state.stream_state(meta)
    return render_template("_stream_detail.html", s=s)


@auth_required
def stream_log(stub: str):
    try:
        lines = max(10, min(int(request.args.get("lines", 200)), 2000))
    except ValueError:
        lines = 200
    meta = _meta_or_404(stub)
    return Response(engine.stream_log(meta["stub"], lines, station=meta["station"]), mimetype="text/plain")


def _tail(path: str, lines: int) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return "".join(deque(fh, maxlen=lines))
    except OSError:
        return "(no log yet)\n"


def _log_catalog() -> list[dict]:
    """All viewable logs: server logs plus each stream's share of the liquidsoap log."""
    items = []
    for name in SERVER_LOGS:
        path = os.path.join(Config.LOGS_ROOT, name)
        if os.path.exists(path):
            items.append({"id": name, "label": name, "group": "Server", "path": path})
    for meta in streams.all_streams():
        items.append({"id": f"stream-{meta['stub']}.log", "label": f"{meta['name']} (liquidsoap)",
                      "group": "Streams", "path": None, "stub": meta["stub"]})
    for name, label in (("player.log", "Player sessions (playlists + uploaded client logs)"),
                        ("segments.log", "Segment downloads (nginx)")):
        path = os.path.join(Config.LOGS_ROOT, name)
        if os.path.exists(path) or current_app.config.get("PLAYER_DEBUG"):
            items.append({"id": name, "label": label, "group": "Player diagnostics", "path": path})
    return items


def _log_item(name: str) -> dict | None:
    for item in _log_catalog():
        if item["id"] == name:
            return item
    return None


@auth_required
def logs_page():
    catalog = _log_catalog()
    selected = request.args.get("file") or (catalog[0]["id"] if catalog else "")
    return render_template("logs.html", catalog=catalog, selected=selected)


@auth_required
def system_page():
    return render_template("system.html")


@auth_required
def server_log(name: str):
    item = _log_item(name)
    if item is None:
        abort(404)
    try:
        lines = max(50, min(int(request.args.get("lines", 1000)), 20000))
    except ValueError:
        lines = 1000
    text = engine.stream_log(item["stub"], lines) if item.get("stub") else _tail(item["path"], lines)
    return Response(text, mimetype="text/plain", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------- stream and station forms
def _parse_station_form(form) -> tuple[dict, list[str]]:
    """The station part of a form: what is recorded."""
    errors: list[str] = []
    name = (form.get("station_name") or "").strip()[:80]
    url = (form.get("stream_url") or "").strip()
    artwork = (form.get("artwork_url") or "").strip()[:500]
    source_tz = form.get("source_tz") or ""
    bitrate = form.get("bitrate") or Config.DEFAULT_BITRATE
    recording_mode = form.get("recording_mode") or "aac"
    if not name or not streams.make_stub(name).strip():
        errors.append("Give the station a name.")
    if not url.lower().startswith(("http://", "https://")):
        errors.append("The stream URL must start with http:// or https://.")
    if source_tz not in available_timezones():
        errors.append("Choose the station's timezone.")
    if bitrate not in streams.BITRATES:
        errors.append("Unknown bitrate.")
    if artwork and not artwork.lower().startswith(("http://", "https://")):
        errors.append("Artwork must be an http(s) image URL.")
    if recording_mode not in ("aac", "copy"):
        errors.append("Unknown recording mode.")
    fields = {"name": name, "url": url, "timezone": source_tz,
              "description": (form.get("stream_description") or "").strip()[:200], "artwork_url": artwork,
              "bitrate": bitrate, "recording_mode": recording_mode}
    return fields, errors


def _parse_stream_form(form, exclude_stub: str | None = None) -> tuple[dict, list[str]]:
    """The stream part of a form: where and how a station is played."""
    errors: list[str] = []
    name = (form.get("stream_name") or "").strip()[:80]
    mount = (form.get("stream_mount") or "").strip().lower()
    target_tz = form.get("target_tz") or ""
    backup = form.get("backup_track") or "birdsong"
    if target_tz not in available_timezones():
        errors.append("Choose your playback timezone.")
    if backup not in streams.BACKUP_KINDS:
        errors.append("Unknown backup audio choice.")
    if mount:
        if not streams.MOUNT_RE.match(mount):
            errors.append("The URL name may only contain lowercase letters, digits, dashes and underscores.")
        elif streams.mount_taken(mount, exclude_stub):
            errors.append(f"The URL name “{mount}” is already used by another stream.")
    fields = {"name": name, "target_timezone": target_tz, "backup_track": backup,
              "mp3_relay": form.get("mp3_relay") == "1"}
    if mount:
        fields["mount"] = mount
    return fields, errors


def _stream_name(name: str, station_name: str, target_tz: str) -> str:
    """A stream left without a name is called after its station and timezone."""
    return name or f"{station_name} - {delay_mod.zone_label(target_tz)}"[:80]


def _parse_guide_form(form, stream_url: str) -> dict:
    provider = form.get("guide_provider") or "none"
    if provider not in guide.PROVIDERS:
        provider = "none"
    if provider == "none" and form.get("guide_auto") == "1":
        provider = guide.guess_provider(stream_url)
    service = (form.get("guide_service") or "").strip()
    if provider in guide.DAY_FETCHERS:
        if not service:
            service = guide.guess_service(provider, stream_url)
        if service and not guide.valid_service(provider, service):
            service = ""
    else:
        service = ""
    manual = []
    try:
        for e in json.loads(form.get("manual_schedule") or "[]")[:60]:
            days = sorted({int(d) for d in e.get("days", []) if 0 <= int(d) <= 6})
            start, end = str(e.get("start", ""))[:5], str(e.get("end", ""))[:5]
            if days and re.match(r"^\d{2}:\d{2}$", start) and re.match(r"^\d{2}:\d{2}$", end) and e.get("title"):
                manual.append({"days": days, "start": start, "end": end, "title": str(e["title"])[:120],
                               "subtitle": str(e.get("subtitle") or "")[:120]})
    except (ValueError, TypeError, AttributeError):
        manual = []
    return {"provider": provider, "service": service, "manual": manual}


def _form_context(**extra) -> dict:
    ctx = {"timezones": grouped_timezones(), "backup_kinds": streams.BACKUP_KINDS,
           "bitrates": streams.BITRATES, "guide": {"provider": "none", "service": "", "manual": []},
           "guide_providers": guide.PROVIDER_LABELS, "guide_help": guide.SERVICE_HELP,
           "stations": streams.all_stations(), "station": {}, "stream": {}, "siblings": []}
    ctx.update(extra)
    return ctx


def _flash_all(errors: list[str]) -> None:
    for e in errors:
        flash(e, "danger")


def _fallbacks_in_background(slug: str, rebuild: bool = False) -> None:
    """Fallback audio takes a few seconds per set; do not hold the page for it."""
    station = streams.load_station(slug)
    if station is None:
        return

    def work():
        try:
            (streams.rebuild_fallback_sets if rebuild else streams.ensure_fallback_sets)(station, log=logger.info)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Fallback audio for %s failed: %s", slug, exc)
    threading.Thread(target=work, name=f"fallback-{slug}", daemon=True).start()


@auth_required
def stream_new():
    """Add a stream: of a new station (the form's station part) or of an existing one."""
    preset = request.args.get("station") or ""
    if request.method == "POST":
        form = request.form
        slug = (form.get("station") or "").strip()
        station = streams.load_station(slug) if slug else None
        errors: list[str] = []
        if slug and station is None:
            errors.append("That station no longer exists.")
        station_fields: dict = {}
        if not slug:
            station_fields, errors = _parse_station_form(form)
        fields, stream_errors = _parse_stream_form(form)
        errors += stream_errors
        station_view = station or station_fields
        if not errors:
            fields["name"] = _stream_name(fields["name"], station_view["name"], fields["target_timezone"])
            stub = streams.unique_stub(fields["name"])
            fields.setdefault("mount", stub)
            if fields["mount"] != stub and streams.mount_taken(fields["mount"]):
                errors.append(f"The URL name “{fields['mount']}” is already in use.")
        if errors:
            _flash_all(errors)
            return render_template("stream_form.html", **_form_context(
                mode="new", stream=fields, station={**station_view, "slug": slug},
                guide=_parse_guide_form(form, station_view.get("url", ""))))
        if station is None:
            slug = streams.unique_station_slug(station_fields["name"])
            station = streams.save_station({**station_fields, "slug": slug, "enabled": True})
            guide.save_settings(slug, _parse_guide_form(form, station["url"]))
            logger.info("Created station %s (%s)", station["name"], slug)
        meta = streams.write_stream({**fields, "stub": stub, "station": slug, "enabled": True,
                                     "created_at": time.time()})
        logger.info("Created stream %s (%s) of station %s", meta["name"], stub, slug)
        _fallbacks_in_background(slug)
        backups.snapshot(f"add-{stub}")
        engine.apply(log=logger.info)
        flash(f"Stream “{meta['name']}” created; " +
              ("it starts recording in a few seconds. " if len(streams.streams_of(slug)) == 1 else "") +
              f"Playback runs {state.delay_info(meta)['delay_text']} behind the station.", "success")
        return redirect(url_for("home"))
    station = streams.load_station(preset) or {}
    return render_template("stream_form.html", **_form_context(mode="new", station=station))


@auth_required
def stream_edit(stub: str):
    meta = _meta_or_404(stub)
    stub = meta["stub"]
    station = streams.load_station(meta["station"])
    siblings = [m for m in streams.streams_of(meta["station"]) if m["stub"] != stub]
    if request.method == "POST":
        fields, errors = _parse_stream_form(request.form, exclude_stub=stub)
        fields.setdefault("mount", stub)
        if errors:
            _flash_all(errors)
            return render_template("stream_form.html", **_form_context(
                mode="edit", stream={**meta, **fields}, station=station, siblings=siblings))
        fields["name"] = _stream_name(fields["name"], station["name"], fields["target_timezone"])
        meta.update(fields)
        logger.info("Updating stream %s", stub)
        meta = streams.write_stream(meta)
        _fallbacks_in_background(meta["station"])     # a newly chosen backup kind
        backups.snapshot(f"edit-{stub}")
        engine.apply(log=logger.info)
        flash(f"Stream “{meta['name']}” updated.", "success")
        return redirect(url_for("home"))
    return render_template("stream_form.html", **_form_context(mode="edit", stream=meta, station=station,
                                                               siblings=siblings))


def _remove_station(slug: str) -> None:
    """Delete a station, its streams and its recordings. The recorder is taken out of liquidsoap
    before the files go."""
    members = streams.streams_of(slug)
    streams.update_station(slug, enabled=False)
    engine.sync(log=logger.info)
    for m in members:
        streams.delete_stream_files(m["stub"])
        state.forget_index(m["stub"])
    streams.delete_station_files(slug)


@auth_required
def stream_delete(stub: str):
    meta = _meta_or_404(stub)
    stub, slug = meta["stub"], meta["station"]
    logger.info("Deleting stream %s", stub)
    backups.snapshot(f"before-delete-{stub}")
    if len(streams.streams_of(slug)) <= 1:
        # The station's only stream: the station and its recordings go with it.
        _remove_station(slug)
        flash(f"Stream “{meta['name']}” and its station’s recordings were deleted.", "success")
    else:
        streams.delete_stream_files(stub)     # only its definition and links; the recordings stay
        state.forget_index(stub)
        engine.apply(log=logger.info)
        flash(f"Stream “{meta['name']}” deleted. “{meta['station_name']}” is still recorded for its other streams.", "success")
    return redirect(url_for("home"))


@auth_required
def stream_reset(stub: str):
    """Clear the recordings of the stream's station (every stream of the station plays them)."""
    meta = _meta_or_404(stub)
    logger.info("Clearing recordings of station %s", meta["station"])
    streams.clear_recordings(meta["station"])
    for m in streams.streams_of(meta["station"]):
        state.forget_index(m["stub"])
    flash(f"Recordings for “{meta['station_name']}” were cleared.", "success")
    return redirect(url_for("home"))


# ------------------------------------------------------------------ stations
def _station_or_404(slug: str) -> dict:
    station = streams.load_station(slug)
    if station is None:
        abort(404)
    return station


@auth_required
def stations_page():
    all_meta = streams.all_streams()
    rows = []
    for st in streams.all_stations():
        members = [m for m in all_meta if m["station"] == st["slug"]]
        owner = streams.owner_stub(st["slug"])
        owner_meta = next((m for m in members if m["stub"] == owner), None)
        rows.append({**st, "streams": members, "guide": guide.load_settings(st["slug"])["provider"],
                     "disk_mb": round(state.index_for(owner_meta).disk_bytes() / (1024 * 1024)) if owner_meta else 0,
                     "source_city": delay_mod.zone_label(st["timezone"])})
    return render_template("stations.html", stations=rows)


@auth_required
def station_edit(slug: str):
    station = _station_or_404(slug)
    members = streams.streams_of(slug)
    if request.method == "POST":
        fields, errors = _parse_station_form(request.form)
        settings = _parse_guide_form(request.form, fields["url"])
        if errors:
            _flash_all(errors)
            return render_template("stream_form.html", **_form_context(
                mode="station", station={**station, **fields}, siblings=members, guide=settings))
        bitrate_changed = fields["bitrate"] != station["bitrate"]
        station = streams.save_station({**station, **fields})
        guide.save_settings(slug, settings)
        logger.info("Updating station %s", slug)
        _fallbacks_in_background(slug, rebuild=bitrate_changed)
        backups.snapshot(f"edit-station-{slug}")
        engine.apply(log=logger.info)
        flash(f"Station “{station['name']}” updated.", "success")
        return redirect(url_for("stations_page"))
    return render_template("stream_form.html", **_form_context(mode="station", station=station, siblings=members,
                                                               guide=guide.load_settings(slug)))


@auth_required
def station_delete(slug: str):
    station = _station_or_404(slug)
    logger.info("Deleting station %s", slug)
    backups.snapshot(f"before-delete-station-{slug}")
    _remove_station(slug)
    flash(f"Station “{station['name']}”, its streams and its recordings were deleted.", "success")
    return redirect(url_for("stations_page"))


@auth_required
def station_power(slug: str, action: str):
    """Switch a station on or off: off stops its recording and every stream of it."""
    _station_or_404(slug)
    if action not in ("start", "stop"):
        abort(404)
    streams.update_station(slug, enabled=action == "start")
    engine.apply(log=logger.info)
    return redirect(url_for("stations_page"))


def _control(stub: str, action: str):
    meta = _meta_or_404(stub)
    streams.update_metadata(meta["stub"], enabled=action == "start")
    engine.apply(log=logger.info)
    if _wants_fragment():
        return stream_card(stub)
    return redirect(url_for("home"))


@auth_required
def stream_start(stub: str):
    return _control(stub, "start")


@auth_required
def stream_stop(stub: str):
    return _control(stub, "stop")


# ---------------------------------------------------------------- settings
@auth_required
def settings():
    cfg = load_server_config(Config.SERVER_CONFIG_FILE)
    if request.method == "POST":
        errors: list[str] = []
        form = request.form
        new = dict(cfg)
        new["enable_admin"] = "enable_admin" in form
        pw = form.get("admin_password") or ""
        if new["enable_admin"]:
            if pw:
                new["admin_password"] = hash_password(pw)
            elif not cfg.get("admin_password"):
                errors.append("Set an admin password to require admin login.")
        else:
            new["admin_password"] = ""
        for key in ("icecast_admin_password", "icecast_source_password"):
            val = (form.get(key) or "").strip()
            if not val:
                # Left blank: keep the current one, or generate one (nobody has to type these;
                # they are shown here afterwards).
                current = cfg.get(key) or ""
                val = current if current and current != PLACEHOLDER_PASSWORD else generate_password()
            elif any(c in val for c in "<>&\"'"):
                errors.append("Icecast passwords cannot contain < > & \" or '.")
            new[key] = val
        try:
            new["dvr_hours"] = max(1, min(int(form.get("dvr_hours") or 4), 24))
            new["retention_hours"] = max(new["dvr_hours"] + 25, min(int(form.get("retention_hours") or 30), 168))
        except ValueError:
            errors.append("Numeric settings must be whole numbers.")
        new["player_debug"] = "player_debug" in form
        for key in TUNABLE_BOUNDS:
            if form.get(key) not in (None, ""):
                try:
                    new[key] = clamp_tunable(key, float(form.get(key)))
                except ValueError:
                    errors.append(f"{key.replace('_', ' ')} must be a number.")
        if new["source_buffer_max_seconds"] < new["source_buffer_seconds"]:
            new["source_buffer_max_seconds"] = new["source_buffer_seconds"]
        if new["relay_buffer_max_seconds"] < new["relay_buffer_seconds"]:
            new["relay_buffer_max_seconds"] = new["relay_buffer_seconds"]
        public = (form.get("public_base_url") or "").strip().rstrip("/")
        if public and not public.lower().startswith(("http://", "https://")):
            errors.append("Public base URL must start with http:// or https://.")
        new["public_base_url"] = public
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("settings.html", config=new, first_use=first_use(), logs=SERVER_LOGS,
                                   tunable_defaults=SERVER_DEFAULTS, tunable_bounds=TUNABLE_BOUNDS)

        was_first_use = first_use()
        save_server_config(Config.SERVER_CONFIG_FILE, new)
        backups.snapshot("settings")
        icecast_keys = ("icecast_admin_password", "icecast_source_password", "icecast_max_sources", "public_base_url")
        if was_first_use or any(new[k] != cfg.get(k) for k in icecast_keys):
            icecast.write_icecast_config(new)
            supervisor.control("restart", "icecast")
        liq_changed = any(new[k] != cfg.get(k) for k in LIQUIDSOAP_TUNABLES)
        if new["icecast_source_password"] != cfg.get("icecast_source_password") or liq_changed:
            engine.restart(log=logger.info)
        Config.apply_server_config(current_app)
        if liq_changed:
            flash("Buffer settings changed: the streams restart in a moment to apply them.", "warning")
        if new["player_debug"] and not cfg.get("player_debug"):
            logger.info("Player diagnostics switched on")
        if not new["enable_admin"]:
            session.pop("logged_in", None)
        elif pw:
            session["logged_in"] = True
        logger.info("Server configuration updated")
        flash("Settings saved." if not was_first_use else "Welcome! Echo Radio is configured. Add your first stream.", "success")
        return redirect(url_for("home"))
    return render_template("settings.html", config=cfg, first_use=first_use(), logs=SERVER_LOGS,
                           backups=backups.list_backups(), disk=_disk_summary(cfg),
                           tunable_defaults=SERVER_DEFAULTS, tunable_bounds=TUNABLE_BOUNDS)


def _disk_summary(cfg: dict) -> dict:
    info = state.disk_status()
    all_meta = streams.all_streams()
    # One stream per station: every stream of a station reads the same recordings.
    owners = [m for m in all_meta if streams.owner_stub(m["station"]) == m["stub"]]
    used_by_recordings = sum(state.index_for(m).disk_bytes() for m in owners)
    projected = disk.projected_bytes(owners, int(cfg.get("retention_hours") or 30))
    return {**info, "recordings": used_by_recordings, "projected": projected, "human": disk.human,
            "streams": len(all_meta), "stations": len(owners)}


def _apply_imported(stubs: list[str]) -> None:
    """After definition files changed on disk (restore or import): rewrite what derives from them,
    restart Icecast and liquidsoap, and build missing fallback audio in the background."""
    cfg = load_server_config(Config.SERVER_CONFIG_FILE)
    icecast.write_icecast_config(cfg)
    supervisor.control("restart", "icecast")
    stations = set()
    for stub in stubs:
        meta = streams.load_metadata(stub)
        if meta:
            streams.link_stream(stub, meta["station"])
            stations.add(meta["station"])
        state.forget_index(stub)
    Config.apply_server_config(current_app)
    engine.restart(log=logger.info)
    for slug in sorted(stations):
        _fallbacks_in_background(slug)


@auth_required
def settings_restore(name: str):
    try:
        stubs = backups.restore(name)
    except (ValueError, OSError, KeyError) as exc:
        flash(f"Restore failed: {exc}", "danger")
        return redirect(url_for("settings"))
    _apply_imported(stubs)
    logger.info("Restored backup %s (%d streams)", name, len(stubs))
    flash(f"Restored backup {name} ({len(stubs)} streams). The streams restart in a moment.", "success")
    return redirect(url_for("settings"))


@auth_required
def settings_export():
    """The configuration zip (as the automatic backups), or with ?format=stations the stations file."""
    if request.args.get("format") == "stations":
        text = json.dumps(stationsfile.export(), indent=2, ensure_ascii=False) + "\n"
        return Response(text, mimetype="application/json",
                        headers={"Content-Disposition": 'attachment; filename="echoradio-stations.json"'})
    return send_file(backups.build_zip(), as_attachment=True, download_name="echoradio-config.zip",
                     mimetype="application/zip")


@auth_required
def settings_import():
    """Import an exported configuration zip, or a stations file (.json)."""
    file = request.files.get("config_file")
    name = (file.filename or "").lower() if file else ""
    if not name.endswith((".zip", ".json")):
        flash("Upload a configuration .zip exported from Settings, or a stations .json file.", "danger")
        return redirect(url_for("settings"))
    was_first_use = first_use()
    if not was_first_use:
        backups.snapshot("before-import")
    try:
        if name.endswith(".json"):
            doc = json.loads(file.stream.read().decode("utf-8"))
            result = stationsfile.apply(doc, log=logger.info, create_server_config=was_first_use)
            if result.errors:
                for e in result.errors[:8]:
                    flash(e, "danger")
                if len(result.errors) > 8:
                    flash(f"… and {len(result.errors) - 8} more problems.", "danger")
                return redirect(url_for("settings"))
            for w in result.warnings[:5]:
                flash(w, "warning")
            imported = result.stubs
        else:
            imported = backups.restore_zip(file.stream)
            if first_use():
                # An export without server settings: defaults, with generated Icecast passwords.
                save_server_config(Config.SERVER_CONFIG_FILE, new_server_config())
    except Exception as exc:  # noqa: BLE001
        flash(f"Import failed: {exc}", "danger")
        return redirect(url_for("settings"))
    _apply_imported(imported)
    backups.snapshot("import")
    logger.info("Configuration imported (%d streams)", len(imported))
    if was_first_use:
        flash(f"Welcome! Configuration imported ({len(imported)} streams). Check the passwords in Settings.", "success")
        return redirect(url_for("home"))
    flash(f"Configuration imported ({len(imported)} streams).", "success")
    return redirect(url_for("home"))
