import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import time  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture()
def root(tmp_path, monkeypatch):
    """An empty data directory."""
    from mods import streams
    from mods.config import Config
    monkeypatch.setattr(Config, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(Config, "STATIONS_ROOT", str(tmp_path / "stations"))
    monkeypatch.setattr(Config, "STREAMS_ROOT", str(tmp_path / "streams"))
    monkeypatch.setattr(Config, "LOGS_ROOT", str(tmp_path / "logs"))
    monkeypatch.setattr(Config, "SUPERVISOR_CONF_ROOT", str(tmp_path / "supervisor"))
    monkeypatch.setattr(Config, "SERVER_CONFIG_FILE", str(tmp_path / "server_config.json"))
    streams._invalidate()
    yield tmp_path
    streams._invalidate()


def make_station(slug, **kw):
    from mods import streams
    return streams.save_station({"slug": slug, "name": slug.upper(), "url": "https://example.com/r2.m3u8",
                                 "timezone": "Europe/London", "bitrate": "96k", "recording_mode": "aac",
                                 "created_at": time.time(), **kw})


def make_stream(stub, station, **kw):
    from mods import streams
    return streams.write_stream({"stub": stub, "name": stub.upper(), "station": station,
                                 "target_timezone": "America/Los_Angeles", "created_at": time.time(), **kw})
