"""Stations and their streams: storage, the merged view, shared recordings, migration from 2.x."""
import io
import json
import os
import zipfile

import hls
from conftest import make_station, make_stream
from mods import backups, guide, markers, migrate, songlog, streams
from mods.config import Config


def test_stream_view_merges_its_station(root):
    make_station("r2", description="Radio 2", artwork_url="https://example.com/2.png")
    la = make_stream("r2la", "r2", target_timezone="America/Los_Angeles")
    assert (la["url"], la["source_timezone"], la["bitrate"], la["recording_mode"]) == (
        "https://example.com/r2.m3u8", "Europe/London", "96k", "aac")
    assert la["description"] == "Radio 2" and la["station_name"] == "R2" and la["status"] == "RUNNING"
    # Only the stream's own fields are stored.
    stored = json.load(open(streams.metadata_path("r2la")))
    assert set(stored) == set(streams.STREAM_FIELDS) and "url" not in stored
    # A change to the station reaches every stream of it.
    make_stream("r2ny", "r2")
    streams.update_station("r2", artwork_url="https://example.com/new.png", enabled=False)
    views = streams.all_streams()
    assert {m["artwork_url"] for m in views} == {"https://example.com/new.png"}
    assert {m["status"] for m in views} == {"STOPPED"} and all(m["enabled"] for m in views)
    assert streams.resolve("r2ny")["stub"] == "r2ny" and streams.load_metadata("nope") is None


def test_streams_link_to_the_station_recordings(root):
    make_station("r2")
    make_stream("r2la", "r2")
    make_stream("r2ny", "r2")
    for stub in ("r2la", "r2ny"):
        for name in ("hls", "fallback"):
            assert os.readlink(os.path.join(streams.stream_dir(stub), name)) == os.path.join("..", "..", "stations", "r2", name)
    hdir = os.path.join(streams.station_dir("r2"), "hls")
    origin = 1_700_000_000.0
    for i in range(20):
        start = origin + 3600 + i * 10
        open(os.path.join(hdir, f"{int(start * 1000)}_10000_{i + 1}.ts"), "wb").close()
    # Every stream's index reads the station's segments; only the owner (the oldest stream) deletes.
    assert streams.owner_stub("r2") == "r2la"
    other = hls.SegmentIndex(streams.stream_dir("r2ny"), origin, owns_files=False)
    assert len(other.scan()) == 20
    other.prune(origin + 3600 + 150)
    assert len(os.listdir(hdir)) == 20
    owner = hls.SegmentIndex(streams.stream_dir("r2la"), origin)
    assert owner.prune(origin + 3600 + 150) > 0 and len(os.listdir(hdir)) < 20
    # Deleting a stream leaves the recordings; the next stream becomes the owner.
    left = len(os.listdir(hdir))
    streams.delete_stream_files("r2la")
    assert len(os.listdir(hdir)) == left and streams.owner_stub("r2") == "r2ny"
    # Moving a stream to another station relinks it.
    make_station("r3")
    make_stream("r2ny", "r3")
    assert os.readlink(os.path.join(streams.stream_dir("r2ny"), "hls")).endswith(os.path.join("r3", "hls"))


def test_guide_markers_and_song_log_belong_to_the_station(root):
    make_station("r2")
    la, ny = make_stream("r2la", "r2"), make_stream("r2ny", "r2")
    guide.save_settings("r2", {"provider": "bbc", "service": "bbc_radio_two", "manual": []})
    assert guide.settings_for(la) == guide.settings_for(ny) and guide.settings_for(ny)["provider"] == "bbc"
    item = markers.add(la["station"], 1000.0, "nice song")
    assert [m["id"] for m in markers.load(ny["station"])] == [item["id"]]
    with open(os.path.join(streams.station_dir("r2"), "events.log"), "w") as fh:
        fh.write("100\tA\tOld\n200\tB\tNew\n300\tC\tNewest\n")
    songlog.forget("r2")
    assert songlog.song_at(ny["station"], 250)
    songlog.prune("r2", 250)
    assert open(os.path.join(streams.station_dir("r2"), "events.log")).read().count("\n") == 2


def test_fallback_sets_are_the_stations(root):
    make_station("r2")
    make_stream("r2la", "r2", backup_track="voice")
    make_stream("r2ny", "r2", backup_track="live")
    assert streams.fallback_kinds("r2") == {"silence", "voice"}
    assert streams.fallback_dir("r2", "voice") == os.path.join(streams.station_dir("r2"), "fallback", "voice")


# ------------------------------------------------------------------ migration from 2.x
def legacy(stub, **kw):
    """A stream directory as 2.3 left it."""
    sdir = os.path.join(Config.STREAMS_ROOT, stub)
    os.makedirs(sdir, exist_ok=True)
    meta = {"name": stub.upper(), "stub": stub, "url": "https://example.com/r2.m3u8", "mount": stub,
            "source_timezone": "Europe/London", "target_timezone": "America/Los_Angeles", "bitrate": "96k",
            "recording_mode": "copy", "status": "RUNNING", "backup_track": "birdsong", "mp3_relay": True,
            "description": "Radio 2", "artwork_url": "https://example.com/2.png", "record_from": "",
            "created_at": 1_790_000_000.0, "sort_order": 3.0, "timeline_origin": 1_789_827_200.0, **kw}
    with open(os.path.join(sdir, "metadata.json"), "w") as fh:
        json.dump(meta, fh)
    if meta["record_from"]:
        os.symlink(os.path.join("..", meta["record_from"], "hls"), os.path.join(sdir, "hls"))
        os.symlink(os.path.join("..", meta["record_from"], "events.log"), os.path.join(sdir, "events.log"))
    else:
        os.makedirs(os.path.join(sdir, "hls"))
        open(os.path.join(sdir, "hls", "1790000100000_10000_1.ts"), "wb").close()
        with open(os.path.join(sdir, "events.log"), "w") as fh:
            fh.write("1790000100\tA\tSong\n")
    os.makedirs(os.path.join(sdir, "fallback", "silence"))
    open(os.path.join(sdir, "fallback", "silence", "1_10000.ts"), "wb").close()
    with open(os.path.join(sdir, "hls_index.json"), "w") as fh:
        json.dump({"time": 1_790_000_000.0, "seq": 7, "disc": 1}, fh)
    return sdir


def test_migration_turns_recordings_into_stations(root):
    legacy("r2la", station_name="BBC Radio 2", mount="radio2")
    with open(os.path.join(Config.STREAMS_ROOT, "r2la", "schedule.json"), "w") as fh:
        json.dump({"provider": "bbc", "service": "bbc_radio_two"}, fh)
    with open(os.path.join(Config.STREAMS_ROOT, "r2la", "markers.json"), "w") as fh:
        json.dump([{"id": "a", "aired_at": 5}], fh)
    ny = legacy("r2ny", record_from="r2la", target_timezone="America/New_York", status="STOPPED",
                mp3_relay=False, description="", artwork_url="")
    with open(os.path.join(ny, "markers.json"), "w") as fh:
        json.dump([{"id": "b", "aired_at": 3}, {"id": "a", "aired_at": 5}], fh)
    legacy("solo", url="https://example.com/solo", recording_mode="aac")
    legacy("orphan", record_from="gone")

    assert migrate.pending() == ["orphan", "r2la", "r2ny", "solo"]
    assert sorted(migrate.run()) == ["orphan", "r2la", "r2ny", "solo"]
    assert migrate.pending() == [] and migrate.run() == []

    assert sorted(st["slug"] for st in streams.all_stations()) == ["orphan", "r2la", "solo"]
    st = streams.load_station("r2la")
    assert (st["name"], st["url"], st["timezone"], st["bitrate"], st["recording_mode"], st["description"]) == (
        "BBC Radio 2", "https://example.com/r2.m3u8", "Europe/London", "96k", "copy", "Radio 2")
    # Recordings, song log, fallback audio, guide and markers moved to the station.
    st_dir = streams.station_dir("r2la")
    assert os.listdir(os.path.join(st_dir, "hls")) == ["1790000100000_10000_1.ts"]
    assert os.path.exists(os.path.join(st_dir, "events.log"))
    assert os.path.exists(os.path.join(st_dir, "fallback", "silence", "1_10000.ts"))
    assert guide.load_settings("r2la")["service"] == "bbc_radio_two"
    assert [m["id"] for m in markers.load("r2la")] == ["b", "a"]          # merged, by time
    # Streams keep their stub, URL name, switches, order and timeline.
    la, ny_meta = streams.load_metadata("r2la"), streams.load_metadata("r2ny")
    assert la["station"] == ny_meta["station"] == "r2la" and la["mount"] == "radio2"
    assert (ny_meta["target_timezone"], ny_meta["enabled"], ny_meta["mp3_relay"]) == ("America/New_York", False, False)
    assert ny_meta["artwork_url"] == "https://example.com/2.png"            # the station's
    assert la["timeline_origin"] == 1_789_827_200.0 and la["sort_order"] == 3.0 and la["created_at"] == 1_790_000_000.0
    for stub in ("r2la", "r2ny"):
        sdir = streams.stream_dir(stub)
        assert sorted(os.listdir(sdir)) == ["fallback", "hls", "hls_index.json", "stream.json"]
        assert os.path.islink(os.path.join(sdir, "hls")) and os.path.islink(os.path.join(sdir, "fallback"))
        assert os.listdir(os.path.join(sdir, "hls")) == ["1790000100000_10000_1.ts"]
        assert json.load(open(os.path.join(sdir, "hls_index.json")))["seq"] == 7
    # A stream whose recording stream is gone records for itself.
    assert streams.load_metadata("orphan")["station"] == "orphan"
    assert streams.owner_stub("r2la") == "r2la"


def test_restoring_a_2x_backup_converts_it(root):
    buf = io.BytesIO()
    meta = {"name": "KEXP", "stub": "kexp", "url": "https://example.com/kexp", "source_timezone": "America/Los_Angeles",
            "target_timezone": "Europe/London", "bitrate": "128k", "status": "RUNNING", "mount": "kexp"}
    follower = {**meta, "name": "KEXP NY", "stub": "kexpny", "mount": "kexpny", "record_from": "kexp",
                "target_timezone": "America/New_York"}
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("server_config.json", "{}")
        zf.writestr("streams/kexp/metadata.json", json.dumps(meta))
        zf.writestr("streams/kexp/schedule.json", json.dumps({"provider": "kexp"}))
        zf.writestr("streams/kexpny/metadata.json", json.dumps(follower))
        zf.writestr("streams/kexp/hls/x.ts", "x")
    buf.seek(0)
    assert backups.restore_zip(buf) == ["kexp", "kexpny"]
    assert [st["slug"] for st in streams.all_stations()] == ["kexp"]
    assert {m["stub"]: m["station"] for m in streams.all_streams()} == {"kexp": "kexp", "kexpny": "kexp"}
    assert guide.load_settings("kexp")["provider"] == "kexp"
    # Restoring it again over the converted streams updates them in place: no second station.
    streams.update_station("kexp", name="Changed")
    buf.seek(0)
    backups.restore_zip(buf)
    assert [st["slug"] for st in streams.all_stations()] == ["kexp"] and streams.load_station("kexp")["name"] == "KEXP"


def test_backup_zip_round_trip(root):
    make_station("r2")
    make_stream("r2la", "r2")
    guide.save_settings("r2", {"provider": "bbc", "service": "bbc_radio_two", "manual": []})
    markers.add("r2", 10.0, "x")
    open(Config.SERVER_CONFIG_FILE, "w").write("{}")
    data = backups.build_zip().getvalue()
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert names == {"server_config.json", "stations/r2/station.json", "stations/r2/schedule.json",
                     "stations/r2/markers.json", "streams/r2la/stream.json"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, zipfile.ZipFile(io.BytesIO(data)).read(name))
        zf.writestr("../evil.txt", "x")
        zf.writestr("stations/Bad Name/station.json", "{}")
        zf.writestr("stations/r2/hls/x.ts", "x")
        zf.writestr("streams/r2la/metadata.json", "{}")          # not a 3.0 file: ignored
    streams.delete_stream_files("r2la")
    streams.delete_station_files("r2")
    buf.seek(0)
    assert backups.restore_zip(buf) == ["r2la"]
    assert streams.load_station("r2") and guide.load_settings("r2")["provider"] == "bbc"
    assert not os.path.exists(os.path.join(os.path.dirname(str(root)), "evil.txt"))
    assert not os.path.exists(os.path.join(Config.STATIONS_ROOT, "Bad Name"))
    assert not os.path.exists(os.path.join(streams.station_dir("r2"), "hls", "x.ts"))
    assert not os.path.exists(os.path.join(streams.stream_dir("r2la"), "metadata.json"))
