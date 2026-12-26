"""Configuration backups: a zip of server_config.json and every station's and stream's definition files,
written to <DATA_ROOT>/backups on every change (and on demand). Recordings are never included."""
from __future__ import annotations

import io
import os
import re
import time
import zipfile

from mods.config import Config

KEEP = 30
NAME_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9_-]{1,40}\.zip$")
STATION_FILES = ("station.json", "schedule.json", "markers.json")
STREAM_FILES = ("stream.json",)
# 2.x exports and backups (one directory per stream) can still be restored: mods/migrate.py
# converts them afterwards.
LEGACY_STREAM_FILES = ("metadata.json", "schedule.json", "markers.json")
STUB_RE = re.compile(r"^[a-z0-9]{1,40}$")


def backups_dir() -> str:
    return os.path.join(Config.DATA_ROOT, "backups")


def build_zip() -> io.BytesIO:
    """The export / backup zip: server_config.json, each station's definition, guide and markers,
    and each stream's definition."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if os.path.exists(Config.SERVER_CONFIG_FILE):
            zf.write(Config.SERVER_CONFIG_FILE, "server_config.json")
        for folder, root, names in (("stations", Config.STATIONS_ROOT, STATION_FILES),
                                    ("streams", Config.STREAMS_ROOT, STREAM_FILES)):
            if not os.path.isdir(root):
                continue
            for slug in sorted(os.listdir(root)):
                for name in names:
                    path = os.path.join(root, slug, name)
                    if os.path.exists(path):
                        zf.write(path, f"{folder}/{slug}/{name}")
    buf.seek(0)
    return buf


def snapshot(reason: str = "change") -> str | None:
    """Write a backup zip and prune old ones. Returns the file name."""
    reason = re.sub(r"[^a-z0-9_-]", "", reason.lower())[:40] or "change"
    try:
        os.makedirs(backups_dir(), exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{reason}.zip"
        path = os.path.join(backups_dir(), name)
        with open(path, "wb") as fh:
            fh.write(build_zip().getvalue())
        prune()
        return name
    except OSError:
        return None


def snapshot_legacy(reason: str) -> str | None:
    """Backup of 2.x definition files (before they are converted), restorable like any other."""
    reason = re.sub(r"[^a-z0-9_-]", "", reason.lower())[:40] or "legacy"
    try:
        os.makedirs(backups_dir(), exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{reason}.zip"
        with zipfile.ZipFile(os.path.join(backups_dir(), name), "w", zipfile.ZIP_DEFLATED) as zf:
            if os.path.exists(Config.SERVER_CONFIG_FILE):
                zf.write(Config.SERVER_CONFIG_FILE, "server_config.json")
            if os.path.isdir(Config.STREAMS_ROOT):
                for stub in sorted(os.listdir(Config.STREAMS_ROOT)):
                    for fname in LEGACY_STREAM_FILES:
                        path = os.path.join(Config.STREAMS_ROOT, stub, fname)
                        if os.path.exists(path):
                            zf.write(path, f"streams/{stub}/{fname}")
        return name
    except OSError:
        return None


def list_backups() -> list[dict]:
    out = []
    try:
        for name in os.listdir(backups_dir()):
            if NAME_RE.match(name):
                st = os.stat(os.path.join(backups_dir(), name))
                out.append({"name": name, "size": st.st_size, "mtime": st.st_mtime,
                            "reason": name[16:-4], "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
    except FileNotFoundError:
        pass
    out.sort(key=lambda b: b["name"], reverse=True)
    return out


def prune(keep: int = KEEP) -> None:
    for b in list_backups()[keep:]:
        try:
            os.remove(os.path.join(backups_dir(), b["name"]))
        except OSError:
            pass


def restore_zip(fileobj) -> list[str]:
    """Write server_config.json and the definition files from a backup or export zip (a path or a
    file object) into the data directory; anything else in the zip is ignored. A 2.x zip is
    converted to stations and streams. Returns the stubs of the streams restored.

    The caller makes the running services follow (links, liquidsoap, fallback audio)."""
    from mods import migrate, streams
    data_root = os.path.abspath(Config.DATA_ROOT)
    stubs: list[str] = []
    with zipfile.ZipFile(fileobj) as zf:
        members = zf.namelist()
        legacy = not any(m.startswith("stations/") for m in members)
        for member in members:
            parts = member.split("/")
            ok = member == "server_config.json"
            if len(parts) == 3 and STUB_RE.match(parts[1]):
                ok = ((parts[0] == "stations" and parts[2] in STATION_FILES)
                      or (parts[0] == "streams" and parts[2] in (LEGACY_STREAM_FILES if legacy else STREAM_FILES)))
            if not ok:
                continue
            target = os.path.abspath(os.path.join(data_root, member))
            if not target.startswith(data_root + os.sep):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(member) as src, open(target, "wb") as dst:
                dst.write(src.read())
            if parts[0] == "streams":
                stubs.append(parts[1])
    if legacy:
        migrate.run()
    streams._invalidate()
    return sorted(set(stubs))


def restore(name: str) -> list[str]:
    """Restore server_config.json and stream definition files from a backup. Returns stream stubs."""
    if not NAME_RE.match(name):
        raise ValueError("bad backup name")
    return restore_zip(os.path.join(backups_dir(), name))
