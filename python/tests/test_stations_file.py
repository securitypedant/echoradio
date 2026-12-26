"""Stations file, fixed-offset zones, export/import, first-boot seed, inherited station properties."""
import io
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

import delay
from mods import backups, guide, stationsfile, streams
from mods import config as config_mod
from mods.config import Config


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(Config, "STREAMS_ROOT", str(tmp_path / "streams"))
    monkeypatch.setattr(Config, "SERVER_CONFIG_FILE", str(tmp_path / "server_config.json"))
    streams._invalidate()
    yield tmp_path
    streams._invalidate()


def doc(**station):
    base = {"name": "BBC Radio 6 Music", "url": "https://example.com/6music.m3u8", "timezone": "Europe/London",
            "description": "Alternative", "artwork_url": "https://example.com/6.png", "bitrate": "96k",
            "guide": {"provider": "bbc", "service": "bbc_6music"},
            "streams": [{"timezone": "America/Vancouver"}, {"timezone": "America/Toronto", "mp3_relay": False},
                        {"timezone": "Etc/GMT+8"}]}
    base.update(station)
    return {"version": 1, "stations": [base]}


# ---------------------------------------------------------------- fixed offsets (#33)
def test_fixed_offset_labels_flip_the_posix_sign():
    assert delay.zone_label("Etc/GMT+8") == "UTC-8"
    assert delay.zone_label("Etc/GMT-14") == "UTC+14"
    assert delay.zone_label("UTC") == "UTC"
    assert delay.zone_label("America/Los_Angeles") == "Los Angeles"
    assert delay.FIXED_ZONES[0] == "Etc/GMT+12" and delay.FIXED_ZONES[-1] == "Etc/GMT-14"
    assert len(delay.FIXED_ZONES) == 27


def test_fixed_offset_delay_ignores_daylight_saving():
    # London to a fixed UTC-8: 8 h in winter, 9 h in summer (London moves, the target does not).
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    summer = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    assert delay.delay(winter, "Europe/London", "Etc/GMT+8") == timedelta(hours=8)
    assert delay.delay(summer, "Europe/London", "Etc/GMT+8") == timedelta(hours=9)
    assert delay.zone_offset_label("Etc/GMT+8", summer) == "UTC-8"


def test_picker_offers_fixed_offsets():
    from mods.utils import FIXED_GROUP, grouped_timezones
    groups = grouped_timezones()
    assert list(groups)[-1] == FIXED_GROUP
    assert groups[FIXED_GROUP] == list(delay.FIXED_ZONES)
    assert "Europe/London" in groups["Europe"]
    assert not any(tz.startswith("Etc/") for name, zones in groups.items() if name != FIXED_GROUP for tz in zones)


# -------------------------------------------------------------------- stations file
def test_check_fills_in_names_slugs_and_sharing(root):
    result = stationsfile.check(doc())
    assert result.errors == []
    metas = [p["meta"] for p in result.plan]
    assert [m["name"] for m in metas] == ["BBC Radio 6 Music - Vancouver", "BBC Radio 6 Music - Toronto",
                                          "BBC Radio 6 Music - UTC-8"]
    assert [m["stub"] for m in metas] == ["bbcradio6musicvancouver", "bbcradio6musictoronto", "bbcradio6musicutc8"]
    assert [m["record_from"] for m in metas] == ["", "bbcradio6musicvancouver", "bbcradio6musicvancouver"]
    assert metas[0]["description"] == "Alternative" and metas[1]["description"] == ""
    assert metas[1]["mp3_relay"] is False and metas[0]["status"] == "RUNNING"
    assert result.plan[0]["guide"]["service"] == "bbc_6music" and result.plan[1]["guide"] is None


def test_check_reports_every_problem_with_its_place(root):
    bad = doc(url="ftp://x", timezone="Mars/Olympus", bitrate="1k", colour="red",
              guide={"provider": "bbc", "service": "NOT VALID"},
              streams=[{"timezone": "America/Vancouver", "slug": "Bad Slug"},
                       {"timezone": "America/Vancouver"}, {"timezone": "Nowhere", "mount": "UPPER"}])
    errors = "\n".join(stationsfile.check(bad).errors)
    for needle in ("stations[0].url", "stations[0].timezone", "stations[0].bitrate", "stations[0].colour: unknown key",
                   "stations[0].guide.service", "stations[0].streams[0].slug", "stations[0].streams[1].slug",
                   "stations[0].streams[2].timezone", "stations[0].streams[2].mount"):
        assert needle in errors, needle
    assert stationsfile.check({"stations": [{"name": "x", "url": "https://x", "timezone": "UTC"}]}).errors
    assert stationsfile.check([]).errors and stationsfile.check({}).errors


def test_apply_writes_streams_and_is_repeatable(root):
    result = stationsfile.apply(doc(), create_server_config=True)
    assert result.ok and len(result.created) == 3
    cfg = json.load(open(Config.SERVER_CONFIG_FILE))
    assert cfg["icecast_source_password"] not in ("", config_mod.PLACEHOLDER_PASSWORD)
    assert cfg["icecast_source_password"] != cfg["icecast_admin_password"]
    names = [m["stub"] for m in streams.all_streams()]
    assert names == ["bbcradio6musicvancouver", "bbcradio6musictoronto", "bbcradio6musicutc8"]
    follower = streams.load_metadata("bbcradio6musictoronto")
    assert follower["record_from"] == "bbcradio6musicvancouver" and follower["bitrate"] == "96k"
    assert os.path.islink(os.path.join(streams.stream_dir("bbcradio6musictoronto"), "hls"))
    assert guide.load_settings("bbcradio6musicvancouver")["provider"] == "bbc"
    origin = follower["timeline_origin"]

    # Export and apply again: nothing new, nothing lost.
    exported = stationsfile.export()
    assert exported["stations"][0]["name"] == "BBC Radio 6 Music"
    assert [s["slug"] for s in exported["stations"][0]["streams"]] == names
    again = stationsfile.apply(exported)
    assert again.ok and again.created == [] and again.unlisted == []
    assert streams.load_metadata("bbcradio6musictoronto")["timeline_origin"] == origin
    assert stationsfile.export() == exported


def test_apply_writes_nothing_when_invalid(root):
    result = stationsfile.apply(doc(url="nope"), create_server_config=True)
    assert not result.ok
    assert streams.all_streams() == [] and not os.path.exists(Config.SERVER_CONFIG_FILE)


def test_enabled_flags_and_server_section(root):
    d = doc(streams=[{"timezone": "America/Vancouver", "enabled": False}, {"timezone": "America/Toronto"}])
    d["server"] = {"admin_password": "secret", "retention_hours": 500, "public_base_url": "https://radio.example.com/"}
    result = stationsfile.apply(d)
    assert result.ok and any("not recorded" in w for w in result.warnings)
    assert streams.load_metadata("bbcradio6musicvancouver")["status"] == "STOPPED"
    assert streams.load_metadata("bbcradio6musictoronto")["status"] == "RUNNING"
    cfg = json.load(open(Config.SERVER_CONFIG_FILE))
    assert cfg["enable_admin"] is True and cfg["admin_password"].startswith("$2")
    assert cfg["retention_hours"] == 168 and cfg["public_base_url"] == "https://radio.example.com"
    off = stationsfile.apply(doc(enabled=False))
    assert off.ok and all(m["status"] == "STOPPED" for m in streams.all_streams())
    assert stationsfile.check({"stations": [], "server": {"bogus": 1, "icecast_source_password": "a<b"}}).errors


def test_conflicts_with_streams_outside_the_file(root):
    streams.materialize({"name": "Other", "stub": "other", "mount": "taken", "url": "https://x/y",
                         "source_timezone": "UTC", "target_timezone": "UTC"}, {}, fallback=False)
    d = doc(streams=[{"timezone": "America/Vancouver", "mount": "taken"}])
    assert any("already used" in e for e in stationsfile.check(d).errors)
    ok = stationsfile.check(doc())
    assert ok.ok and ok.unlisted == ["other"]


# ------------------------------------------------------- inherited station properties
def test_sharing_stream_inherits_description_artwork_and_guide(root):
    stationsfile.apply(doc(), create_server_config=True)
    follower = streams.load_metadata("bbcradio6musictoronto")
    assert follower["description"] == "" and follower["artwork_url"] == ""
    shown = streams.with_station(follower)
    assert shown["description"] == "Alternative" and shown["artwork_url"] == "https://example.com/6.png"
    assert streams.load_metadata("bbcradio6musictoronto")["description"] == ""   # not saved
    assert guide.settings_for(follower)["service"] == "bbc_6music"
    # Its own values win for description/artwork; its own guide only counts when the station has none.
    streams.update_metadata("bbcradio6musictoronto", description="For Toronto")
    assert streams.with_station(streams.load_metadata("bbcradio6musictoronto"))["description"] == "For Toronto"
    guide.save_settings("bbcradio6musictoronto", {"provider": "manual", "service": "", "manual": []})
    assert guide.settings_for(follower)["provider"] == "bbc"
    guide.save_settings("bbcradio6musicvancouver", {"provider": "none", "service": "", "manual": []})
    assert guide.settings_for(follower)["provider"] == "manual"


# ------------------------------------------------------------- export / import (#32)
def test_export_zip_has_guide_and_markers_and_import_ignores_strays(root):
    stationsfile.apply(doc(), create_server_config=True)
    stub = "bbcradio6musicvancouver"
    with open(os.path.join(streams.stream_dir(stub), "markers.json"), "w") as fh:
        json.dump([{"id": "a", "aired_at": 1}], fh)
    data = backups.build_zip().getvalue()
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert {"server_config.json", f"streams/{stub}/metadata.json", f"streams/{stub}/schedule.json",
            f"streams/{stub}/markers.json"} <= set(names)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, zipfile.ZipFile(io.BytesIO(data)).read(name))
        zf.writestr("../evil.txt", "x")
        zf.writestr("streams/Bad Name/metadata.json", "{}")
        zf.writestr(f"streams/{stub}/hls/x.ts", "x")
    for stream in list(streams.all_streams()):
        streams.delete_stream_files(stream["stub"])
    os.remove(Config.SERVER_CONFIG_FILE)
    buf.seek(0)
    stubs = backups.restore_zip(buf)
    assert len(stubs) == 3 and os.path.exists(Config.SERVER_CONFIG_FILE)
    assert guide.load_settings(stub)["provider"] == "bbc"
    assert not os.path.exists(os.path.join(os.path.dirname(str(root)), "evil.txt"))
    assert not os.path.exists(os.path.join(Config.STREAMS_ROOT, "Bad Name"))
    assert not os.path.exists(os.path.join(streams.stream_dir(stub), "hls", "x.ts"))


def test_seed_on_first_boot_only(root, monkeypatch, tmp_path_factory):
    import bootstrap
    seed = tmp_path_factory.mktemp("seed") / "stations.json"
    seed.write_text(json.dumps(doc()))
    monkeypatch.setenv("ECHORADIO_SEED_CONFIG", str(seed))
    bootstrap.seed()
    assert len(streams.all_streams()) == 3 and os.path.exists(Config.SERVER_CONFIG_FILE)
    # Not again once the server is configured.
    seed.write_text(json.dumps(doc(name="Changed")))
    bootstrap.seed()
    assert all(m["station_name"] == "BBC Radio 6 Music" for m in streams.all_streams())


def test_seed_with_a_broken_file_leaves_the_setup_page(root, monkeypatch, tmp_path_factory):
    import bootstrap
    seed = tmp_path_factory.mktemp("seed") / "stations.json"
    seed.write_text("{not json")
    monkeypatch.setenv("ECHORADIO_SEED_CONFIG", str(seed))
    bootstrap.seed()
    assert not os.path.exists(Config.SERVER_CONFIG_FILE)
    seed.write_text(json.dumps(doc(url="nope")))
    bootstrap.seed()
    assert not os.path.exists(Config.SERVER_CONFIG_FILE) and streams.all_streams() == []
