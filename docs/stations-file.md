# The stations file

One JSON document that describes every station and the timezones to play it in. It is the
supported way to create or change streams from code: the server validates the file, fills in the
defaults and writes the stream definitions, so a generator does not have to know the rules of the
web form or the layout of the data directory.

- A **station** is what gets recorded: the stream URL, the station's timezone, the recording
  quality, artwork, description and programme guide.
- A **stream** plays a station in one timezone. It has a name, a slug, a URL name and the
  listener-side choices (MP3 stream on or off, backup audio).

Each station is recorded once, however many streams it has.

## Example

```json
{
  "version": 1,
  "stations": [
    {
      "name": "BBC Radio 6 Music",
      "slug": "bbc6music",
      "url": "https://example.com/bbc_6music.m3u8",
      "timezone": "Europe/London",
      "description": "Alternative music from the BBC",
      "artwork_url": "https://example.com/6music.png",
      "bitrate": "128k",
      "guide": { "provider": "bbc", "service": "bbc_6music" },
      "streams": [
        { "timezone": "America/Vancouver" },
        { "timezone": "America/Toronto", "mp3_relay": false },
        { "timezone": "Etc/GMT+8", "name": "6 Music, fixed UTC-8", "mount": "6music-utc8" }
      ]
    }
  ]
}
```

This creates one station and three streams of it. Only `name`, `url`, `timezone` and one stream with a `timezone` are
required; everything else has a default.

## Using it

| Where | How |
|---|---|
| Check a file | `docker exec -i echoradio python -m echoconfig validate - < stations.json` |
| Apply a file | `docker exec -i echoradio python -m echoconfig apply - < stations.json` |
| Apply and delete what the file leaves out | `... python -m echoconfig apply --prune - < stations.json` |
| Export the current streams | `docker exec echoradio python -m echoconfig export > stations.json` |
| Web | Settings > Backup and restore: **Export stations file**, **Import configuration** |
| First start | `ECHORADIO_SEED_CONFIG=/seed/stations.json` (see below) |

`validate` writes nothing and exits 1 when the file has problems, each printed with its place:

```
error: stations[0].streams[2].timezone: unknown timezone 'America/Vancuver' (an IANA name such as Europe/London, or Etc/GMT+8 for a fixed UTC-8)
```

`apply` validates first and writes nothing when there are errors. Otherwise it writes the streams,
restarts liquidsoap (a gap of a few seconds on every stream) and generates missing fallback audio.
If stations are left without a stream it says so; they are not recorded but keep their recordings
until you delete them (Stations page, or `--prune`).
A configuration backup is taken before and after.

**Stations and streams are matched by slug.** A stream whose slug already exists is updated; a new
slug creates a stream. A station is matched by its `slug`; when the file gives none, it is the
station its listed streams already belong to, and otherwise a new station named after it. Stations
and streams the file does not mention are left alone, unless you pass `--prune`, which deletes those
streams and then every station left without a stream, with its recordings. An exported file names
every slug, so export, edit, apply is always safe. In a file you write yourself, set `slug` when you
may later rename a station or stream, because the default slug is derived from the name.

Moving a stream to another station (listing its slug under a different station) keeps the stream
and its addresses; it then plays the other station's recordings.

## Reference

### Top level

| Key | | |
|---|---|---|
| `version` | optional | `1` |
| `stations` | required | list of stations |
| `server` | optional | server settings, see below |

Unknown keys are errors everywhere, so a typo is reported instead of ignored.

### Station

| Key | Default | |
|---|---|---|
| `name` | required | Station name, up to 80 characters. |
| `url` | required | The station's stream, `http://` or `https://`. |
| `timezone` | required | The station's own timezone, an IANA name such as `Europe/London`. |
| `streams` | required | At least one stream. |
| `description` | `""` | Up to 200 characters. |
| `artwork_url` | `""` | Image URL for cards, the player and the lock screen. |
| `recording_mode` | `"aac"` | `"aac"` re-encodes; `"copy"` stores the station's own audio without re-encoding. |
| `bitrate` | `"128k"` | `"64k"`, `"96k"`, `"128k"` or `"192k"`. |
| `backup` | `"birdsong"` | Audio while there is no recording: `"birdsong"`, `"voice"`, `"silence"` or `"live"`. Default for the station's streams. |
| `guide` | none | Programme guide, see below. |
| `enabled` | `true` | `false` stops the recording and switches all of the station's streams off. |
| `slug` | from the name | Lowercase letters and digits, up to 40. Identifies the station and names its directory. May be the same as a stream's slug. |

### Stream

| Key | Default | |
|---|---|---|
| `timezone` | required | Where the listener is. An IANA name, or a fixed offset (below). |
| `name` | `<station name> - <city>` | Display name, for example `BBC Radio 6 Music - Vancouver`. |
| `slug` | from the name | Lowercase letters and digits, up to 40. Identifies the stream and names its directory. |
| `mount` | the slug | The URL name: `/listen/<mount>`, `/player/<mount>`, `/hls/<mount>/live.m3u8`. Lowercase letters, digits, `-` and `_`. |
| `mp3_relay` | `true` | The MP3 address for radios and smart speakers. Off costs nothing for a stream that only plays in the web player or over HLS. |
| `backup` | the station's | As the station's `backup`. |
| `enabled` | `true` | The stream's own switch. The station is recorded while it is on and has a stream, whichever streams are on. |

A stream has no description or artwork of its own: they are the station's. (2.3 accepted
`description` and `artwork_url` on a stream; they are still accepted, and ignored with a warning.)

**Fixed UTC offsets.** For a delay that does not move with daylight saving, use the IANA `Etc`
zones. Their sign is the reverse of everyday use: `Etc/GMT+8` is UTC-8, `Etc/GMT-2` is UTC+2. They
run from `Etc/GMT+12` to `Etc/GMT-14`, whole hours only; plain UTC is `UTC`.

### Guide

| Key | |
|---|---|
| `provider` | `"none"`, `"bbc"`, `"kexp"`, `"bauer"`, `"radiodns"`, `"orf"`, `"abc"`, `"rte"` or `"manual"` |
| `service` | The provider's station id (for example `bbc_6music`). Left out, it is looked up from the stream URL when the file is applied. |
| `manual` | For `"manual"`: up to 60 entries `{"days": [0-6], "start": "06:30", "end": "09:30", "title": "...", "subtitle": "..."}`, days counted from Monday = 0, times in the station's timezone. |

A station without a `guide` key keeps the guide it has.

### Server

Optional. Without it an existing installation's settings are untouched, and a new one gets
defaults with random Icecast passwords.

| Key | |
|---|---|
| `admin_password` | Plain text; stored hashed, and switches "require an admin password" on. `""` switches it off. |
| `icecast_source_password`, `icecast_admin_password` | Plain text, without `< > & " '`. |
| `public_base_url` | For example `https://radio.example.com`. |
| `retention_hours`, `dvr_hours` | Hours of recordings kept, and the seekable window in the player. |
| the tuning settings | `min_delay_seconds`, `player_lead_seconds` and the others on the Settings page, by the same names as in `server_config.json`. |

A file with an `admin_password` holds a secret: keep it out of version control or leave the key
out and set the password in Settings. The exported stations file never contains server settings.

## First start from a file

```yaml
services:
  echoradio:
    image: simonsecuritypedant/echoradio:latest
    environment:
      - ECHORADIO_SEED_CONFIG=/seed/stations.json
    volumes:
      - echoradio_data:/app/data
      - ./stations.json:/seed/stations.json:ro
```

On the first start (while the data volume has no `server_config.json`) the file is imported and
the setup page is skipped. The value can also point at an exported configuration `.zip`, which
carries the server settings, programme guides and markers of another installation. Once the server
is configured the seed is never read again; apply later changes with `echoconfig apply` or the
Settings page. If the seed is invalid the problems are printed in the container log and the setup
page is shown.

## Where it is stored

```
data/stations/<station slug>/station.json     the station
                             schedule.json    its programme guide settings
                             markers.json     its markers
                             hls/             its recordings
data/streams/<stream slug>/stream.json        the stream (names its station)
```

These files are written by the server; change them through the stations file, the command or the
web pages, not by hand. Station and stream slugs are separate namespaces.
