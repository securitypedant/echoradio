"""Prepare the data directory before supervisord starts.

Runs as ``python -m bootstrap`` from the container entrypoint. Idempotent.
Standard library plus the ``mods`` package (no Flask app needed).
"""
from __future__ import annotations

import json
import os
import sys

from mods import backups, engine, icecast, stationsfile, streams
from mods.config import Config, load_server_config, new_server_config, read_secret_key, save_server_config

def log(msg: str) -> None:
    print(f"[bootstrap] {msg}", flush=True)


def ensure_dirs() -> None:
    for d in (Config.DATA_ROOT, Config.STREAMS_ROOT, Config.LOGS_ROOT, Config.SUPERVISOR_CONF_ROOT):
        os.makedirs(d, exist_ok=True)


def ensure_icecast_config(server_cfg: dict) -> None:
    """Render icecast.xml from the template and server config; rewrite it when it differs.

    The file is derived entirely from server_config.json, so regenerating on every start is
    what lets template changes (e.g. the UTF-8 metadata charset) reach existing installs.
    """
    wanted = icecast.render_icecast_config(server_cfg)
    current = None
    if os.path.exists(Config.ICECAST_CONFIG_FILE):
        with open(Config.ICECAST_CONFIG_FILE, encoding="utf-8") as fh:
            current = fh.read()
    if current != wanted:
        icecast.write_icecast_config(server_cfg)
        log("wrote icecast.xml" if current is None else "updated icecast.xml")


def seed() -> None:
    """First start only (no server_config.json yet): import the configuration ECHORADIO_SEED_CONFIG
    points at, an exported configuration .zip or a stations .json file, and skip the setup page.
    Missing server settings are filled in with defaults and random Icecast passwords."""
    path = os.environ.get("ECHORADIO_SEED_CONFIG", "").strip()
    if not path or os.path.exists(Config.SERVER_CONFIG_FILE):
        return
    try:
        if path.lower().endswith(".json"):
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            result = stationsfile.apply(doc, log=log, create_server_config=True)
            for w in result.warnings:
                log(f"seed warning: {w}")
            if result.errors:
                for e in result.errors:
                    log(f"seed error: {e}")
                log(f"{path} was not imported; the setup page is shown instead")
                return
            n = len(result.stubs)
        else:
            n = len(backups.restore_zip(path))
            if not os.path.exists(Config.SERVER_CONFIG_FILE):
                save_server_config(Config.SERVER_CONFIG_FILE, new_server_config())
    except (OSError, ValueError) as exc:
        log(f"cannot import seed configuration {path}: {exc}; the setup page is shown instead")
        return
    log(f"imported seed configuration {path} ({n} streams)")


def refresh_streams(server_cfg: dict) -> None:
    # Recording streams first: a sharing stream looks its recording stream up.
    for meta in sorted(streams.all_streams(), key=streams.is_shared):
        # Fast only: metadata and shared-recording links. Fallback sets and legacy conversion run
        # in the background (maintenance.py) once the services are up.
        streams.materialize(meta, server_cfg, fallback=False, log=log)
    # One liquidsoap process for all streams (2.2.0); per-stream programs from older versions go.
    engine.remove_legacy_files(log=log)
    engine.write_script(server_cfg)
    engine.write_supervisor_conf()


def main() -> int:
    ensure_dirs()
    read_secret_key()
    seed()
    server_cfg = load_server_config(Config.SERVER_CONFIG_FILE)
    ensure_icecast_config(server_cfg)
    refresh_streams(server_cfg)
    log("ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
