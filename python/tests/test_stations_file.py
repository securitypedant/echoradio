"""Stations file, fixed-offset zones, first-boot seed."""
import json
import os
from datetime import datetime, timedelta, timezone


import delay
from mods import guide, stationsfile, streams
from mods import config as config_mod
from mods.config import Config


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
def test_check_fills_in_names_slugs_and_station(root):
    result = stationsfile.check(doc())
    assert result.errors == []
    assert len(result.plan) == 1 and result.plan[0]["station"]["slug"] == "bbcradio6music"
    assert result.plan[0]["station"]["description"] == "Alternative" and result.plan[0]["new"]
    metas = [p["meta"] for p in result.planned_streams]
    assert [m["name"] for m in metas] == ["BBC Radio 6 Music - Vancouver", "BBC Radio 6 Music - Toronto",
                                          "BBC Radio 6 Music - UTC-8"]
    assert [m["stub"] for m in metas] == ["bbcradio6musicvancouver", "bbcradio6musictoronto", "bbcradio6musicutc8"]
    assert {m["station"] for m in metas} == {"bbcradio6music"}
    assert metas[1]["mp3_relay"] is False and metas[0]["enabled"] is True
    assert result.plan[0]["guide"]["service"] == "bbc_6music"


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
    two = {"stations": [doc()["stations"][0], {**doc()["stations"][0], "streams": [{"timezone": "Asia/Tokyo"}]}]}
    assert any("stations[1].slug" in e for e in stationsfile.check(two).errors)     # same derived station slug
    # 2.3 allowed a description on a stream; it is accepted and ignored.
    old = doc(streams=[{"timezone": "America/Vancouver"}, {"timezone": "Asia/Tokyo", "description": "x"}])
    result = stationsfile.check(old)
    assert result.ok and any("ignored" in w for w in result.warnings)


def test_apply_writes_stations_and_streams_and_is_repeatable(root):
    result = stationsfile.apply(doc(), create_server_config=True)
    assert result.ok and len(result.created) == 3 and result.stations == ["bbcradio6music"]
    cfg = json.load(open(Config.SERVER_CONFIG_FILE))
    assert cfg["icecast_source_password"] not in ("", config_mod.PLACEHOLDER_PASSWORD)
    assert cfg["icecast_source_password"] != cfg["icecast_admin_password"]
    names = [m["stub"] for m in streams.all_streams()]
    assert names == ["bbcradio6musicvancouver", "bbcradio6musictoronto", "bbcradio6musicutc8"]
    station = streams.load_station("bbcradio6music")
    assert station["bitrate"] == "96k" and station["artwork_url"] == "https://example.com/6.png"
    toronto = streams.load_metadata("bbcradio6musictoronto")
    assert toronto["station"] == "bbcradio6music" and toronto["bitrate"] == "96k"
    assert os.path.islink(os.path.join(streams.stream_dir("bbcradio6musictoronto"), "hls"))
    assert guide.load_settings("bbcradio6music")["provider"] == "bbc"
    origin = toronto["timeline_origin"]

    # Export and apply again: nothing new, nothing lost.
    exported = stationsfile.export()
    assert exported["stations"][0]["name"] == "BBC Radio 6 Music" and exported["stations"][0]["slug"] == "bbcradio6music"
    assert [s["slug"] for s in exported["stations"][0]["streams"]] == names
    again = stationsfile.apply(exported)
    assert again.ok and again.created == [] and again.unlisted == [] and again.unlisted_stations == []
    assert streams.load_metadata("bbcradio6musictoronto")["timeline_origin"] == origin
    assert stationsfile.export() == exported


def test_station_without_a_slug_is_the_one_its_streams_belong_to(root):
    # After the upgrade from 2.x a station carries its first stream's old name; a file written
    # for 2.3 (no station slug) must still land on it instead of creating a second station.
    streams.save_station({"slug": "oldname", "name": "Six", "url": "https://x/y", "timezone": "Europe/London"})
    streams.write_stream({"stub": "bbcradio6musicvancouver", "name": "Old", "station": "oldname",
                          "target_timezone": "America/Vancouver"})
    result = stationsfile.apply(doc(), create_server_config=True)
    assert result.ok and result.stations == ["oldname"] and [st["slug"] for st in streams.all_stations()] == ["oldname"]
    assert streams.load_station("oldname")["name"] == "BBC Radio 6 Music"
    assert {m["station"] for m in streams.all_streams()} == {"oldname"}
    assert result.created == ["bbcradio6musictoronto", "bbcradio6musicutc8"]


def test_apply_writes_nothing_when_invalid(root):
    result = stationsfile.apply(doc(url="nope"), create_server_config=True)
    assert not result.ok
    assert streams.all_streams() == [] and streams.all_stations() == [] and not os.path.exists(Config.SERVER_CONFIG_FILE)


def test_enabled_flags_and_server_section(root):
    d = doc(streams=[{"timezone": "America/Vancouver", "enabled": False}, {"timezone": "America/Toronto"}])
    d["server"] = {"admin_password": "secret", "retention_hours": 500, "public_base_url": "https://radio.example.com/"}
    result = stationsfile.apply(d)
    assert result.ok and result.warnings == []
    assert streams.load_metadata("bbcradio6musicvancouver")["status"] == "STOPPED"
    assert streams.load_metadata("bbcradio6musictoronto")["status"] == "RUNNING"
    assert streams.records(streams.load_station("bbcradio6music"))       # still recorded for Toronto
    cfg = json.load(open(Config.SERVER_CONFIG_FILE))
    assert cfg["enable_admin"] is True and cfg["admin_password"].startswith("$2")
    assert cfg["retention_hours"] == 168 and cfg["public_base_url"] == "https://radio.example.com"
    off = stationsfile.apply(doc(enabled=False))
    assert off.ok and all(m["status"] == "STOPPED" for m in streams.all_streams())
    assert all(m["enabled"] for m in streams.all_streams())               # their own switches are untouched
    assert stationsfile.check({"stations": [], "server": {"bogus": 1, "icecast_source_password": "a<b"}}).errors


def test_streams_and_stations_outside_the_file(root):
    streams.save_station({"slug": "other", "name": "Other", "url": "https://x/y", "timezone": "UTC"})
    streams.write_stream({"name": "Other", "stub": "other", "station": "other", "mount": "taken", "target_timezone": "UTC"})
    d = doc(streams=[{"timezone": "America/Vancouver", "mount": "taken"}])
    assert any("already used" in e for e in stationsfile.check(d).errors)
    ok = stationsfile.check(doc())
    assert ok.ok and ok.unlisted == ["other"] and ok.unlisted_stations == ["other"]
    # Moving the only stream away leaves a station without streams.
    moved = doc(slug="six", streams=[{"timezone": "UTC", "slug": "other", "mount": "taken"}])
    assert stationsfile.apply(moved, create_server_config=True).ok
    assert streams.load_metadata("other")["station"] == "six"
    assert stationsfile.empty_stations() == ["other"]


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
    assert [st["slug"] for st in streams.all_stations()] == ["bbcradio6music"]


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
