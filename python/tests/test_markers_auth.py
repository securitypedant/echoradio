"""Issue #29: shared markers can be read by anyone but only changed by an admin."""
import json
import os
import re
import time

import pytest

from mods import streams
from mods.config import Config, load_server_config, save_server_config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHORADIO_AUTOSTART", "0")
    for attr, sub in (("DATA_ROOT", ""), ("STREAMS_ROOT", "streams"), ("LOGS_ROOT", "logs"),
                      ("SUPERVISOR_CONF_ROOT", "supervisor"), ("STATIONS_ROOT", "stations")):
        monkeypatch.setattr(Config, attr, str(tmp_path / sub) if sub else str(tmp_path))
    monkeypatch.setattr(Config, "SERVER_CONFIG_FILE", str(tmp_path / "server_config.json"))
    os.makedirs(tmp_path / "logs")
    from mods.auth import hash_password
    cfg = load_server_config(Config.SERVER_CONFIG_FILE)
    cfg.update({"enable_admin": True, "admin_password": hash_password("secret")})
    save_server_config(Config.SERVER_CONFIG_FILE, cfg)
    streams._invalidate()
    streams.save_station({"slug": "r2", "name": "R2", "url": "https://example.com/r2.m3u8",
                          "timezone": "Europe/London", "enabled": False, "created_at": time.time()})
    streams.write_stream({"name": "R2", "stub": "r2", "station": "r2", "target_timezone": "America/New_York",
                          "created_at": time.time()})
    from mods import create_app
    app = create_app()
    app.config["TESTING"] = True
    yield app.test_client()
    streams._invalidate()


def csrf(client, path="/player/r2"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'data-csrf="([^"]+)"', html).group(1)


def test_listener_cannot_change_shared_markers(client):
    tok = csrf(client)
    hdr = {"X-CSRF-Token": tok, "Content-Type": "application/json"}
    r = client.post("/api/streams/r2/markers", data=json.dumps({"aired_at": 1700000000}), headers=hdr)
    assert r.status_code == 401
    assert client.delete("/api/streams/r2/markers/abcd", headers=hdr).status_code == 401
    assert client.get("/api/streams/r2/markers").status_code == 200
    assert '"markersShared": false' in client.get("/player/r2").get_data(as_text=True)


def test_admin_can_add_and_delete(client):
    tok = csrf(client, "/login")
    client.post("/login", data={"admin_password": "secret", "csrf_token": tok})
    hdr = {"X-CSRF-Token": tok, "Content-Type": "application/json"}
    r = client.post("/api/streams/r2/markers", data=json.dumps({"aired_at": 1700000000, "label": "x"}), headers=hdr)
    assert r.status_code == 201
    mid = r.get_json()["id"]
    assert client.delete(f"/api/streams/r2/markers/{mid}", headers=hdr).get_json() == {"ok": True}
    assert '"markersShared": true' in client.get("/player/r2").get_data(as_text=True)
