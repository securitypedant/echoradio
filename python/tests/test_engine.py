"""One liquidsoap process for all stations: the generated script and the per-stream log split."""
import os
import re
import time

from conftest import make_station, make_stream
from mods import engine, streams
from mods.config import Config

SERVER = {"icecast_source_password": "pw"}


def script():
    return streams.render_script(SERVER)


def section(text, slug):
    m = re.search(rf"^def station_{slug}\(\) =\n(.*?)^end\n", text, re.S | re.M)
    return m.group(1) if m else None


def test_one_section_per_station_with_unique_ids(root):
    make_station("r2")
    make_stream("r2la", "r2", backup_track="live")
    make_stream("r2ny", "r2", backup_track="live")
    make_station("kexp", recording_mode="copy")
    make_stream("kexp", "kexp", backup_track="live")     # a stream may share its station's slug
    text = script()
    assert text.count("settings.log.level") == 1
    r2 = section(text, "r2")
    assert r2.count("input.http") == 1 and r2.count("output.file.hls") == 1 and r2.count("output.icecast") == 2
    assert "bandwidth = 96000" in r2 and 'mount="/r2la"' in r2 and 'mount="/r2ny"' in r2
    assert os.path.join(streams.station_dir("r2"), "hls") in r2
    # One relay per station may fall back on the station's PCM source; the others get silence.
    assert r2.count("backup = mksafe(live)") == 1 and 'blank(id="r2ny_backup")' in r2
    assert 'blank(id="kexp_backup")' in section(text, "kexp")          # copy mode: no PCM source
    ids = [i for i in re.findall(r'id="([^"]+)"', text) if "#{" not in i]  # skip the guard's template
    assert len(ids) == len(set(ids))
    assert all(i.startswith(("S_r2_", "r2la_", "r2ny_", "S_kexp_", "kexp_")) for i in ids)
    assert "station_r2()\n" in text and "station_kexp()\n" in text
    assert 'guard("S_r2", rec)' in r2 and 'guard("r2la", ice)' in r2 and 'guard("r2ny", ice)' in r2


def test_switched_off_and_mp3_off(root):
    make_station("r2")
    make_stream("r2la", "r2", mp3_relay=False)
    make_stream("r2ny", "r2", enabled=False)
    make_station("r3", enabled=False)
    make_stream("r3", "r3")
    make_station("empty")                                  # no stream: nothing to record for
    text = script()
    r2 = section(text, "r2")
    assert "output.file.hls" in r2 and "output.icecast" not in r2
    assert section(text, "r3") is None and section(text, "empty") is None
    assert [st["slug"] for st in engine.active()] == ["r2"]
    assert streams.load_metadata("r3")["status"] == "STOPPED"      # its station is off
    assert streams.load_metadata("r2la")["status"] == "RUNNING"


def test_no_stations_on_means_nothing_to_run(root):
    make_station("r3", enabled=False)
    make_stream("r3", "r3")
    assert engine.active() == []
    assert "def station_" not in script()


def test_write_script_reports_changes(root):
    make_station("r2")
    make_stream("r2la", "r2")
    assert engine.write_script(SERVER) is True
    assert engine.write_script(SERVER) is False
    streams.update_metadata("r2la", enabled=False)
    assert engine.write_script(SERVER) is True
    assert os.path.exists(engine.script_path())


def test_stream_log_is_split_by_id_prefix(root):
    os.makedirs(Config.LOGS_ROOT)
    with open(engine.log_path(), "w") as fh:
        fh.write("2026/12/08 01:00:00 [r2la_delayed_raw:3] Connecting\n"
                 "2026/12/08 01:00:01 [r2_relay:3] other stream with a prefix of the name\n"
                 "2026/12/08 01:00:02 [clock.r2la_delayed.consumer:3] Switching\n"
                 "2026/12/08 01:00:03 [S_r2_live_raw:3] station recorder\n"
                 "2026/12/08 01:00:04 [main:3] Shutdown\n")
    lines = engine.stream_log("r2la").splitlines()
    assert len(lines) == 2 and "Connecting" in lines[0] and "Switching" in lines[1]
    assert engine.stream_log("r2").splitlines() == ["2026/12/08 01:00:01 [r2_relay:3] other stream with a prefix of the name"]
    with_station = engine.stream_log("r2la", station="r2").splitlines()
    assert len(with_station) == 3 and "station recorder" in with_station[2]


def test_legacy_per_stream_programs_are_removed(root):
    make_station("r2")
    make_stream("r2la", "r2")
    os.makedirs(Config.SUPERVISOR_CONF_ROOT, exist_ok=True)
    open(os.path.join(Config.SUPERVISOR_CONF_ROOT, "r2la.conf"), "w").close()
    open(os.path.join(streams.stream_dir("r2la"), "stream.liq"), "w").close()
    engine.write_supervisor_conf()
    engine.remove_legacy_files()
    assert os.listdir(Config.SUPERVISOR_CONF_ROOT) == ["liquidsoap.conf"]
    assert not os.path.exists(os.path.join(streams.stream_dir("r2la"), "stream.liq"))


def test_failures_and_watchdog_throttle(root, monkeypatch):
    make_station("r2")
    make_stream("r2la", "r2")
    make_stream("r2ny", "r2")
    os.makedirs(engine.failed_dir())
    with open(os.path.join(engine.failed_dir(), "r2la"), "w") as fh:
        fh.write("1796700000.0\terror(kind=\"output\",message=\"No such file\")\n")
    assert engine.failed_streams() == {"r2la": 'error(kind="output",message="No such file")'}
    la, ny = streams.load_metadata("r2la"), streams.load_metadata("r2ny")
    assert engine.failure_for(la) and engine.failure_for(ny) is None
    with open(os.path.join(engine.failed_dir(), "S_r2"), "w") as fh:
        fh.write("1796700000.0\trecorder broke\n")
    assert engine.failure_for(ny) == "recorder broke"        # the station's recorder: every stream of it
    calls = []
    monkeypatch.setattr(engine, "restart", lambda log=None: calls.append(1))
    now = time.time()
    monkeypatch.setattr(engine, "process", lambda: {"statename": "RUNNING", "start": now - 60, "now": now})
    assert engine.check_failures() is False and calls == []      # restarted a minute ago: wait
    monkeypatch.setattr(engine, "process", lambda: {"statename": "RUNNING", "start": now - 900, "now": now})
    assert engine.check_failures() is True and calls == [1]
    engine._clear_failures()
    assert engine.failed_streams() == {}
