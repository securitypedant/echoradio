"""Small helpers: timezone lists, URL helpers."""
from __future__ import annotations

from zoneinfo import available_timezones

from flask import current_app, request

import delay as delay_mod

_SKIP_TZ_PREFIXES = ("Etc/", "SystemV/", "US/", "posix/", "right/")
FIXED_GROUP = "Fixed offset (no daylight saving)"


def grouped_timezones() -> dict[str, list[str]]:
    """Zones for the pickers by region, then the fixed UTC offsets (label them with zone_label)."""
    zones = available_timezones()
    grouped: dict[str, list[str]] = {}
    for tz in sorted(zones):
        if tz.startswith(_SKIP_TZ_PREFIXES) or "/" not in tz:
            continue
        grouped.setdefault(tz.split("/", 1)[0], []).append(tz)
    grouped = dict(sorted(grouped.items()))
    grouped[FIXED_GROUP] = [tz for tz in delay_mod.FIXED_ZONES if tz in zones]
    return grouped


def public_base_url() -> str:
    """Configured public base URL, else the origin the current request arrived on."""
    configured = (current_app.config.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return request.url_root.rstrip("/")


def stream_urls(meta: dict) -> dict[str, str | None]:
    """Public URLs for a stream, using its URL name (mount)."""
    base = public_base_url()
    name = meta.get("mount") or meta["stub"]
    return {
        # None when the stream's MP3 relay is switched off (HLS / web player only).
        "mp3": f"{base}/listen/{name}" if meta.get("mp3_relay", True) else None,
        "hls": f"{base}/hls/{name}/live.m3u8",
        "player": f"{base}/player/{name}",
    }
