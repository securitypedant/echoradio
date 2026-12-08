"""One liquidsoap process for all streams: the generated script and the per-stream log split."""
import os
import re
import time

import pytest

from mods import engine, streams
from mods.config import Config

SERVER = {"icecast_source_password": "pw"}


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(Config, "STREAMS_ROOT", str(tmp_path / "streams"))
    monkeypatch.setattr(Config, "LOGS_ROOT", str(tmp_path / "logs"))
    monkeypatch.setattr(Config, "SUPERVISOR_CONF_ROOT", str(tmp_path / "supervisor"))
    streams._invalidate()
    yield tmp_path
    streams._invalidate()


def make(stub, **kw):
    meta = {"name": stub.upper(), "stub": stub, "url": "https://example.com/r2.m3u8",
            "source_timezone": "Europe/London", "target_timezone": "America/Los_Angeles",
            "bitrate": "96k", "recording_mode": "aac", "status": "RUNNING", "created_at": time.time(), **kw}
    return streams.materialize(meta, SERVER, fallback=False)


def script():
    return streams.render_script(streams.all_streams(), SERVER)


def section(text, stub):
    m = re.search(rf"^def stream_{stub}\(\) =\n(.*?)^end\n", text, re.S | re.M)
    return m.group(1) if m else None


def test_one_section_per_stream_with_unique_ids(root):
    make("r2la")
    make("r2ny", record_from="r2la", backup_track="live")
    text = script()
    assert text.count("settings.log.level") == 1
    la, ny = section(text, "r2la"), section(text, "r2ny")
    assert "input.http" in la and "output.file.hls" in la and "output.icecast" in la
    assert "bandwidth = 96000" in la and 'mount="/r2la"' in la
    assert "input.http" not in ny and "output.file.hls" not in ny and 'mount="/r2ny"' in ny
    assert 'blank(id="r2ny_backup")' in ny  # a sharing stream has no "live" source to fall back on
    ids = [i for i in re.findall(r'id="([^"]+)"', text) if "#{" not in i]  # skip the guard's template
    assert len(ids) == len(set(ids))
    assert all(i.startswith(("r2la_", "r2ny_")) for i in ids)
    assert "stream_r2la()\n" in text and "stream_r2ny()\n" in text
    assert 'guard("r2la", rec)' in la and 'guard("r2la", ice)' in la and 'guard("r2ny", ice)' in ny


def test_stopped_and_mp3_off_streams(root):
    make("r2la", mp3_relay=False)
    make("r2ny", record_from="r2la", mp3_relay=False)  # nothing left for liquidsoap to do
    make("r3", status="STOPPED")
    text = script()
    la = section(text, "r2la")
    assert "output.file.hls" in la and "output.icecast" not in la
    assert section(text, "r2ny") is None and section(text, "r3") is None
    assert [m["stub"] for m in engine.active()] == ["r2la"]


def test_no_streams_means_nothing_to_run(root):
    make("r3", status="STOPPED")
    assert engine.active() == []
    assert "def stream_" not in script()


def test_write_script_reports_changes(root):
    make("r2la")
    assert engine.write_script(SERVER) is True
    assert engine.write_script(SERVER) is False
    streams.update_metadata("r2la", status="STOPPED")
    streams._invalidate()
    assert engine.write_script(SERVER) is True
    assert os.path.exists(engine.script_path())


def test_stream_log_is_split_by_id_prefix(root):
    os.makedirs(Config.LOGS_ROOT)
    with open(engine.log_path(), "w") as fh:
        fh.write("2026/12/08 01:00:00 [r2la_live_raw:3] Connecting\n"
                 "2026/12/08 01:00:01 [r2_live_raw:3] other stream with a prefix of the name\n"
                 "2026/12/08 01:00:02 [clock.r2la_live.consumer:3] Switching\n"
                 "2026/12/08 01:00:03 [main:3] Shutdown\n")
    lines = engine.stream_log("r2la").splitlines()
    assert len(lines) == 2 and "Connecting" in lines[0] and "Switching" in lines[1]
    assert "other stream" in engine.stream_log("r2")


def test_legacy_per_stream_programs_are_removed(root):
    make("r2la")
    os.makedirs(Config.SUPERVISOR_CONF_ROOT, exist_ok=True)
    open(os.path.join(Config.SUPERVISOR_CONF_ROOT, "r2la.conf"), "w").close()
    open(os.path.join(streams.stream_dir("r2la"), "stream.liq"), "w").close()
    engine.write_supervisor_conf()
    engine.remove_legacy_files()
    assert os.listdir(Config.SUPERVISOR_CONF_ROOT) == ["liquidsoap.conf"]
    assert not os.path.exists(os.path.join(streams.stream_dir("r2la"), "stream.liq"))


def test_failed_streams_and_watchdog_throttle(root, monkeypatch):
    os.makedirs(engine.failed_dir())
    with open(os.path.join(engine.failed_dir(), "r2la"), "w") as fh:
        fh.write("1796700000.0\terror(kind=\"output\",message=\"No such file\")\n")
    assert engine.failed_streams() == {"r2la": 'error(kind="output",message="No such file")'}
    calls = []
    monkeypatch.setattr(engine, "restart", lambda log=None: calls.append(1))
    now = time.time()
    monkeypatch.setattr(engine, "process", lambda: {"statename": "RUNNING", "start": now - 60, "now": now})
    assert engine.check_failures() is False and calls == []      # restarted a minute ago: wait
    monkeypatch.setattr(engine, "process", lambda: {"statename": "RUNNING", "start": now - 900, "now": now})
    assert engine.check_failures() is True and calls == [1]
    engine._clear_failures()
    assert engine.failed_streams() == {}
