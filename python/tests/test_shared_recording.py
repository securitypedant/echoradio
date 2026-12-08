"""Streams that share another stream's recording (same station, several timezones)."""
import os
import time

import pytest

import hls
from mods import streams
from mods.config import Config

SERVER = {"icecast_source_password": "pw"}


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "STREAMS_ROOT", str(tmp_path / "streams"))
    monkeypatch.setattr(Config, "SUPERVISOR_CONF_ROOT", str(tmp_path / "supervisor"))
    streams._invalidate()
    yield tmp_path
    streams._invalidate()


def make(stub, **kw):
    meta = {"name": stub.upper(), "stub": stub, "url": "https://example.com/r2.m3u8",
            "source_timezone": "Europe/London", "target_timezone": "America/Los_Angeles",
            "bitrate": "96k", "recording_mode": "copy", "created_at": time.time(), **kw}
    return streams.materialize(meta, SERVER, fallback=False)


def test_follower_links_recording_and_inherits_its_properties(root):
    make("r2la")
    f = make("r2ny", record_from="r2la", url="https://other", source_timezone="Asia/Tokyo",
             bitrate="192k", recording_mode="aac", target_timezone="America/New_York")
    assert f["url"] == "https://example.com/r2.m3u8"
    assert (f["source_timezone"], f["bitrate"], f["recording_mode"]) == ("Europe/London", "96k", "copy")
    assert f["target_timezone"] == "America/New_York"
    sdir = streams.stream_dir("r2ny")
    assert os.readlink(os.path.join(sdir, "hls")) == os.path.join("..", "r2la", "hls")
    assert os.readlink(os.path.join(sdir, "events.log")) == os.path.join("..", "r2la", "events.log")
    assert [m["stub"] for m in streams.followers_of("r2la")] == ["r2ny"]


def test_no_chains_and_unknown_leader(root):
    make("r2la")
    make("r2ny", record_from="r2la")
    chained = make("r2tok", record_from="r2ny")
    assert chained["record_from"] == ""
    orphan = make("r2chi", record_from="missing")
    assert orphan["record_from"] == ""
    assert os.path.isdir(os.path.join(streams.stream_dir("r2chi"), "hls"))
    assert not os.path.islink(os.path.join(streams.stream_dir("r2chi"), "hls"))


def test_switching_back_to_own_recording(root):
    make("r2la")
    make("r2ny", record_from="r2la")
    own = make("r2ny", record_from="")
    hdir = os.path.join(streams.stream_dir("r2ny"), "hls")
    assert own["record_from"] == "" and os.path.isdir(hdir) and not os.path.islink(hdir)


def test_follower_prune_never_deletes_shared_segments(root):
    make("r2la")
    make("r2ny", record_from="r2la")
    hdir = os.path.join(streams.stream_dir("r2la"), "hls")
    origin = 1_700_000_000.0
    for i in range(20):
        start = origin + 3600 + i * 10
        open(os.path.join(hdir, f"{int(start * 1000)}_10000_{i + 1}.ts"), "wb").close()
    follower = hls.SegmentIndex(streams.stream_dir("r2ny"), origin, owns_files=False)
    assert len(follower.scan()) == 20
    follower.prune(origin + 3600 + 150)
    assert len(os.listdir(hdir)) == 20
    leader = hls.SegmentIndex(streams.stream_dir("r2la"), origin)
    assert leader.prune(origin + 3600 + 150) > 0
    assert len(os.listdir(hdir)) < 20


def test_deleting_follower_keeps_leader_recording(root):
    make("r2la")
    make("r2ny", record_from="r2la")
    hdir = os.path.join(streams.stream_dir("r2la"), "hls")
    open(os.path.join(hdir, "1700003600000_10000_1.ts"), "wb").close()
    streams.delete_stream_files("r2ny")
    assert os.listdir(hdir) == ["1700003600000_10000_1.ts"]
    assert [m["stub"] for m in streams.all_streams()] == ["r2la"]


def test_song_log_prune_keeps_the_shared_link(root):
    from mods import songlog
    make("r2la")
    make("r2ny", record_from="r2la")
    with open(os.path.join(streams.stream_dir("r2la"), "events.log"), "w") as fh:
        fh.write("100\tA\tOld\n200\tB\tNew\n300\tC\tNewest\n")
    songlog.forget("r2ny")
    songlog.prune("r2ny", 250)
    assert os.path.islink(os.path.join(streams.stream_dir("r2ny"), "events.log"))
    songlog.forget("r2la")
    songlog.prune("r2la", 250)
    assert open(os.path.join(streams.stream_dir("r2la"), "events.log")).read().count("\n") == 2
