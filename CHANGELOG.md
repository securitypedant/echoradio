# Changelog

## 3.0.0 — 2026-12-25

Stations and streams. A station is what gets recorded; a stream plays it in one timezone. Until now every stream was its own station, and playing a station in a second timezone meant one stream "sharing the recording" of another. The data directory, the forms and the stations file now follow the model proposed in discussion #31.

**New**

- **Stations.** A station owns the address, its timezone, the recording quality and mode, the description, the artwork, the programme guide, the markers and the recordings. A stream owns its timezone, name, URL name, backup audio, MP3 switch and on/off switch. Change a station once and every stream of it follows.
- **Stations page** (menu): every station with its streams, what it has recorded, and Edit, Switch off, Delete and "Add a timezone". Switching a station off stops its recording and all of its streams; switching it on again restores each stream's own switch.
- **Add stream** asks for the station first: a new one (the form shows the station's settings and the stream's), or one that is already recorded (only the stream's settings). Entering an address that is already recorded suggests that station.
- **Any stream can be deleted.** Deleting a stream removes only that timezone; the station keeps recording for the others. Deleting a station's last stream deletes the station and its recordings, as before. The rule that a recording stream could not be deleted while others shared it is gone.
- A stream left without a name is called after its station and timezone ("BBC Radio 6 Music - Vancouver").
- Markers belong to the station: a moment marked in one timezone shows in the others.
- **Stations file**: a station's `slug` now names its directory, and the station is recorded while any of its streams is on (in 2.3 only while the first one was). `echoconfig apply --prune` also deletes stations left without a stream. `echoconfig export` and the Settings export include each station's slug.

**Changed**

- Data layout: `data/stations/<slug>/` holds `station.json`, `schedule.json`, `markers.json`, the recordings (`hls/`), the song log and the fallback audio; `data/streams/<slug>/` holds `stream.json`, the stream's timeline state and health history, and links to its station's recordings.
- The configuration export and the automatic backups contain `stations/<slug>/…` and `streams/<slug>/stream.json`. Exports and backups from 2.x can still be imported and restored; they are converted.
- A stream no longer has its own description or artwork (2.3 let a sharing stream override them). A stations file that sets them on a stream is accepted and the values are ignored, with a warning.
- Liquidsoap: one section per station (recorder plus its streams' MP3 relays). When several streams of a station use the "Live stream" backup, one MP3 relay falls back on the live source and the others on silence, as sharing streams did before.
- `/api/streams` and `/api/stats` report each stream's `station`; `record_from` and the `shared` recording mode are gone.

**Upgrading**

- Automatic at the first start, before any service runs. Each recording becomes a station named after it (its directory keeps the old stream's slug), and each stream keeps its slug, URL name, addresses, switches, order and timeline. Recordings are moved inside the volume, not copied, so it takes a moment and no extra space. A backup of the 2.x definitions is written first (Settings > Backup and restore, "before-3-0").
- A sharing stream's own description and artwork are dropped in favour of the station's. Its programme guide is kept only if the station had none; its markers are merged into the station's.
- A stations file written for 2.3 applies unchanged: a station without a `slug` is matched to the station its streams already belong to.
- **Downgrading to 2.x is not supported** once the data directory is converted. To go back, start 2.3 on an empty volume and import the "before-3-0" backup; recordings do not come along.

## 2.3.0 — 2026-12-25

Configuration from code, and fixed UTC offsets. Stations and their streams can now be described in one JSON file that the server checks and applies, an installation can start fully configured without the setup page, and exports are complete.

**New**

- **Stations file** (discussion #31): one JSON document lists each station (URL, timezone, quality, artwork, programme guide) with the timezones to play it in. The server validates it, derives names, slugs and URL names, records each station once and reports every problem with its place in the file. Use it from Settings (Export stations file, Import configuration), from the command line (`docker exec echoradio python -m echoconfig validate|apply|export`), or as the first-boot seed. Format and examples: [docs/stations-file.md](docs/stations-file.md). Existing streams are matched by slug and keep their recordings; streams the file does not mention are left alone unless you apply with `--prune`.
- **Start without the setup page** (#32): set `ECHORADIO_SEED_CONFIG` to a mounted stations file (.json) or exported configuration (.zip) and the first start imports it. Missing server settings get defaults and random Icecast passwords. The seed is read only while the server has never been configured.
- **Import on the setup page** (#32): the first screen takes an exported configuration or a stations file instead of the form.
- **Icecast passwords are optional**: leave them blank on the setup page and they are generated (they are shown in Settings afterwards). Finishing setup needs no typing.
- **Fixed UTC offsets as timezones** (#33): the timezone pickers end with "Fixed offset (no daylight saving)", UTC-12 to UTC+14, for a stream whose delay should not move when a city changes its clocks. They are stored as the IANA `Etc/GMT` zones, whose sign is reversed (UTC-8 is `Etc/GMT+8`); cards and the player show "UTC-8". Whole hours only, as IANA defines no fixed half-hour zones.
- **Streams that share a recording follow their station**: they use the recording stream's programme guide, and its description and artwork where their own are blank (cards, player, lock screen, MP3 stream description). Change the artwork or guide once and every timezone follows.

**Fixed**

- Export configuration (#32) left out each stream's programme guide settings (`schedule.json`) and markers. The export is now the same file as the automatic backups. Import accepts only the definition files of validly named streams and ignores anything else in the zip.
- Importing or restoring a configuration no longer holds the page while fallback audio is generated for every stream; that runs in the background.

**Upgrading**

- Nothing to do. A sharing stream that had its own programme guide while its recording stream had none keeps it; once the recording stream has a guide, that one is used.
- Downgrading to 2.2.0 works; fixed-offset timezones keep working there (they just are not in the picker), and sharing streams lose the inherited artwork, description and guide.

## 2.2.0 — 2026-12-08

Running many streams. A 30-stream setup (six stations in five timezones) now needs about 1.1 GB of memory instead of about 5 GB, records each station once, and starts reliably.

**New**

- **One liquidsoap process for all streams.** Each stream used to be its own liquidsoap process, and each one costs about 95 MB before doing any work. All recorders and MP3 relays now run in one process. Adding, removing, switching on or off or editing a stream restarts that process, a gap of a few seconds on every stream (changes made in quick succession are applied together). An error in one stream stops only that stream; it shows on the System page and `/healthz/<stream>`, and liquidsoap is restarted to bring it back (at most every 10 minutes, so one broken stream cannot keep interrupting the others). Each stream's liquidsoap log (details page, log viewer) is its share of the shared `liquidsoap.log`.
- **Shared recordings.** A stream can play another stream's recording instead of recording the same station again, so one station in five timezones is downloaded, encoded and stored once. In the stream form, under Recording, pick "Share the recording of …" (it is suggested when you enter a URL another stream already records). The station URL, station timezone, quality and mode then follow that stream; the timezone, URL name, backup audio, markers and guide stay its own. A recording stream can't be deleted while others share it, and disk figures count each recording once.
- **MP3 stream switch** per stream. The MP3 address (`/listen/…`) for radios and smart speakers is re-encoded around the clock; switch it off for streams you only play in the web player or through the HLS link. A sharing stream with its MP3 stream off costs nothing in liquidsoap.
- **System page** (menu, and Settings > Logs): CPU and memory of the container and each service (liquidsoap, web app, nginx, Icecast) every 30 s with 24 hours of history and restart counts, each stream's health, newest segment and MP3 relay connection, the web app's busiest requests, and **Copy diagnostics** for bug reports. JSON at `/api/stats`.
- **Per-stream health checks** for monitors such as Uptime Kuma: `/healthz/<stream>` answers 200 while the stream records and (when its MP3 stream is on) relays, 503 with the problems otherwise.

**Fixed**

- Markers (#29): anyone who could open the player could add and delete a stream's markers, even with the admin password on. Shared markers can now only be changed by an admin (everyone, when the admin password is off); other listeners can still mark moments, kept in their own browser.
- Copy recording mode, broken since 2.1.0: every copy-mode stream crashed after its first segment and restarted every 15-20 s, recording about 10 s per cycle and burning CPU on restarts. (Liquidsoap needs a declared bandwidth for a packet copy.)
- Icecast refused the MP3 stream of every stream past the fifth (403 Forbidden) because its source limit came from the "Maximum streams" setting, default 5. The limit is now at least 100 and the setting is gone, as is the "stream limit reached" button.
- Start-up with many streams: 30 liquidsoap processes starting together needed about 7 cores and 5.6 GB for a few seconds, and the kernel killed some of them. The single process starts in about 6 seconds, in the background.
- Web app CPU with many streams: segment directories are rescanned only when they change, one timeline build serves the MP3 relay, the player and the status cards, and disk totals are cached.

**Upgrading**

- Existing streams carry on recording where they left off; the old per-stream supervisor programs are removed automatically. New settings default to the old behaviour (MP3 stream on, each stream records for itself).
- Downgrading to 2.1.x works, except for streams that share a recording: 2.1.x would start a recorder for each of them, all writing into the shared directory. Switch them to record for themselves (or delete them) first.

## 2.1.4 — 2026-10-29

- Stream details: the Recordings card shows gigabytes once the recordings pass 1000 MB ("3.1 GB on disk").
- Player: the skip buttons read "30 s" under their direction arrows, and the programme-start button reads "Show start" (it was "Start of show").
- MP3 relay: ICY "now playing" titles are now sent in UTF-8. Icecast re-encoded them to ISO-8859-1 on the way into the stream, so any non-ASCII character (accented song titles, the middle dot) reached VLC, iOS and ReAmp as a replacement character. The Icecast config gains a default mount with `<charset>UTF-8</charset>`, and bootstrap now regenerates icecast.xml on every start so existing installs pick it up.
- MP3 relay: the ICY "now playing" title uses plain ASCII separators ("The Country Show - 21:27 London time"). ICY metadata has no declared character set and players of the Winamp family (ReAmp on macOS, for one) decode it as Latin-1, so the middle dot showed as a replacement character.

## 2.1.3 — 2026-10-29

- Stream cards: the header band (artwork, name, description, On switch and status pill) is now the drag handle for reordering; the grip icon is gone. On touch, hold the header briefly to drag so scrolling still works. The On/Off switch moved up into the header next to the status pill, and Listen, the MP3 and HLS copy buttons and the Manage menu share one row at the bottom.
- Stream cards: the clock line ("07:20 London time · aired 7h ago") is gone, since every card showed the same wall-clock time and the timezones are already in the pills above. The line now reads "Now playing · aired 7h ago".
- Stream cards on phones: the MP3/HLS copy buttons are hidden (they are on the player), and the action row disappears entirely when there is nothing to show.
- Home page: removed the "N of M configured" subtitle.
- Navigation on phones: the menu opens with the links on the left and the theme and GitHub buttons on the right.
- Player on phones: the card fills the screen with no footer and nothing to scroll; spare space is shared between the header, clocks, timeline and controls, and the play button shrinks a little on short screens (Safari with its toolbars). The clocks, city names and labels are larger (nothing under 12 px), and the play button sits centred between the timeline and the control row. The sleep timer button is icon-only until a timer is running (desktop too), and the pause button has a thin accent ring so it stands out on the dark card.
- Player buttons are solid, high-contrast fills instead of grey outlines, so they are readable in sunlight.
- Player: the "Listen in another app" section is replaced by MP3 and HLS copy buttons beside Cast/AirPlay.

## 2.1.2 — 2026-10-28

- Player: "Rewound 3h 36m" now replaces the "Drag to rewind up to N h" hint under the timeline while rewound; the badge by the clocks only shows "On time" when you are at the delayed position.
- Player header: the city names sit above the two clocks (labelled "Playback time" and "Your local time") with the delay ("-7h") and the "On time" pill between them, and the station description has the full width under the name instead of being truncated with the timezone line.
- Removed the favourites star from the stream cards: it only stored a per-browser star and did nothing else once drag-to-reorder existed.
- Notices (toasts) dismiss on a tap anywhere, and on phones they appear at the top of the screen, clear of Safari's bottom toolbar where the close button could not be hit.
- MP3 relay: while playing the "live station" fill it ran only 20 s behind the newest segment and emptied its buffer every 10 s (switching to the backup and back, audible as stutter on radios). The live fill now runs 90 s behind real time, leaving the relay a safe margin.
- Safari/iOS: fixed the repeated stall-nudge-reload cycle that caused a short gap and a skip to the live point every minute or so. Safari fires the `stalled` event whenever the network is idle for 3 s, which the watchdog took as a buffering stall; stalls are now detected only when the playhead stops advancing.
- Player diagnostics (Settings > Diagnostics): while on, every web player keeps a session log of media events, playlist and segment loads with timings, buffering, stalls, retries, position jumps and a ten-second buffer snapshot, shown in a panel on the player with a **Copy report** button. The server logs the same session's playlist builds (`player.log`) and segment downloads (`segments.log`, via nginx) under the player's session id, the merged view is at `/api/streams/<stub>/player-log?c=<id>`, and the copied report contains both sides.
- Tunables moved into Settings > "Player and buffer tuning": player start offset, buffer ahead, back buffer, gap tolerance, stall patience, minimum delay, MP3 relay lead, and the liquidsoap recorder/relay buffers and station timeout. Environment variables still set the defaults; changing a liquidsoap buffer restarts running streams.
- Logs page: new "Player diagnostics" group, `?q=` prefill for the search box, and a copy button that copies exactly the lines shown after filtering.

## 2.1.1 — 2026-10-27

- Rewinding on desktop no longer jumps: segment timestamps jitter by a few seconds when the source bursts, which the playlist used to pass on as timing breaks; the timeline is now rebuilt from the exact segment durations and only re-anchored on a real break (recorder restart or a hole).
- Guide strip: very short items (a two-minute news bulletin) no longer show a stray first letter.
- A stream whose station and listener zones share an offset now plays near-live (two minutes behind, with the full rewind buffer) instead of a day late, so its card no longer shows "No recording · live station" while it is recording.
- Player on phones: the time row wraps (two clocks side by side, badges below) and the station clock drops seconds, so nothing overlaps.
- Safari/iOS: stall recovery first nudges the buffer and, if it must reload, resumes at the rewound position instead of jumping to the live point.

## 2.1.0 — 2026-10-27

### Player
- **Programme guide** on the timeline, filled automatically for stations with a public schedule
  feed: BBC, KEXP (with song titles), Bauer UK (Absolute, Magic, KISS, Greatest Hits …), RadioDNS
  EPG (Classic FM, LBC, Heart, Capital, Virgin, Times Radio, Deutschlandfunk, ARD stations …), ORF
  (Ö1, Ö3, FM4), ABC Australia (RN, triple j, local stations) and RTÉ (Radio 1, 2FM, lyric fm,
  RnaG); the provider and station id are detected from the stream URL. Any other station can have
  a weekly schedule entered in the stream form. Research notes: `docs/schedule-feeds.md`. Shows appear as blocks under the timeline (click to jump), the current show is
  named in the player, on the cards and in the Icecast title, and "Top of hour" becomes
  "Start of show" (press again for the previous show).
- **Markers**: "Mark this moment" saves the aired time with the song or show name; markers appear as
  ticks on the timeline and in a list under the player, and seek on click.
- **Playback speed** 1×, 1.25×, 1.5×, 2× with pitch preserved; returns to 1× on reaching live.
- **Spectrum analyser** (Winamp-style bars with peak caps), toggled from the controls. Not available
  with Safari's built-in HLS player, which does not expose audio data.
- **AirPlay** (Safari) and **Chromecast** (Chrome, https) buttons.
- "Top of hour" steps back an hour per press; time row shows labelled station/now clocks; sleep
  timer button is highlighted while running.

### Home page
- **Drag to reorder** stream cards (admin); the order is saved for everyone. Favourite star per card.
- Cards show the current show; the now-playing line reads "19:58 London time · aired 7h ago".

### Recording and operations
- **Copy recording mode** (opt-in, per stream): record the source's AAC packets without
  re-encoding. Experimental; AAC sources only.
- **Source health history**: hourly recording coverage kept for 14 days, shown as a 7-day grid with
  uptime and gap counts on the details page (`/api/streams/<name>/health`).
- **Automatic configuration backups** on every change (last 30 kept in the data volume) with
  one-click restore from Settings.
- **Disk guardrails**: Settings shows volume usage and projected size; when free space drops below
  2 GB or 5 %, recordings are trimmed automatically and a warning is shown.
- **Automated image builds**: a GitHub Actions workflow builds and pushes the multi-arch image and
  creates the GitHub release when a version tag is pushed (needs `DOCKERHUB_USERNAME` and
  `DOCKERHUB_TOKEN` repository secrets).
- Relay stall fixes from 2.0.7 are included.

### Also
- Stream cards: the now-playing line reads "19:58 London time · aired 7h ago" (with "yesterday" or the date when it differs) instead of two always-identical times.
- Player: "Top of hour" steps back an hour per press once at the top of an hour, and stops at the start of the buffer.
- Player: the time line is now one row with labelled values ("London time 07:20:15 PM | Now in Los Angeles 07:57 PM | Rewound 33m"); the sleep-timer button is highlighted while a timer is running.

## 2.0.7 — 2026-10-27

- Fix relay stalls in production ("Latency is too high: we must catchup N seconds" on
  `clock.icecast`, Icecast EPIPE drops): the relay now reads playlists and segments through nginx
  (gunicorn closed idle keep-alive connections after 2 s, making ffmpeg report
  "Error reading HTTP response: End of file" and stall), gunicorn keep-alive raised to 75 s, and
  both the source input and the relay input run in their own clocks behind `buffer()` so a slow
  fetch can never stall the recorder or the Icecast output.

## 2.0.6 — 2026-10-26

- Recorder runs on the steady CPU clock with a 30 s input buffer, so stalls and bursts from flaky
  HLS/Icecast sources no longer leave holes in the recording (previously dozens per hour on the
  BBC relay, each one a jump during playback).
- The "live stream" backup only covers holes of two minutes or more; shorter holes get silence
  instead of a jarring jump to live audio.
- Player: rewinding no longer snaps back to the live point after a couple of minutes; the second
  clock shows your current time so the station/you difference is visible while rewound.

## 2.0.5 — 2026-10-26

- URL test reports redirects and warns when the target is a geo-restriction message or a fixed-length file rather than a live stream.
- Stream cards and the player say "starting (about a minute)" while the live-stream backup waits for its first minute of recording.

## 2.0.4 — 2026-10-26

- MP3 relay sends a meaningful ICY title ("11:21 London time", or the fallback state) instead of
  garbled segment metadata; song titles announced in-band by the source are recorded with
  timestamps and replayed time-shifted in the ICY title, the cards, the player and the lock screen.
- Optional artwork URL per stream (auto-filled from the directory), shown on cards, the player and
  the phone lock screen; the Icecast mount advertises the player page as the stream URL.
- Player: compact header (small artwork, title, route and delay on one row) and tighter spacing so all
  controls fit on a phone screen without scrolling.

## 2.0.3 — 2026-10-25

- Streams have an editable **URL name** (Icecast mount), used for the `/listen/`, HLS and player
  links; defaults to the name-derived value and must be unique.
- **Browse stations** in the add/edit form: searches a curated BBC list and the community
  Radio Browser index, fills in name, URL and description, and pre-selects the station timezone
  when the country has a single one.
- Player: much larger play button and a four-button grid (top of hour, back/ahead 30 s, live) sized
  for use in a car; volume slider hidden on touch devices. Safari and iOS use the built-in HLS
  player; playback errors now say what failed.
- Listener count includes web-player (HLS) listeners, not just Icecast MP3 listeners.
- The "Live stream" backup now plays the station continuously (about a minute behind real time)
  while the buffer fills, instead of jumping between recent segments.
- Sleep timer shows the remaining time counting down.
- Manage menu on stream cards no longer renders behind neighbouring cards.
- Copyable stream links keep the port when the UI is served on a non-standard port.
- Dropdowns on the player page (sleep timer) work after arriving via a Listen button: global
  scripts moved to the document head so the same-document navigation does not load them twice.

## 2.0.2 — 2026-10-25

- Start-up no longer blocks on slow work. Fallback audio generation and the conversion of v1 hourly
  recordings now run in a background maintenance task after nginx, Icecast and the web app are up,
  so health checks pass and Swarm no longer restarts the task mid-conversion. Each converted hour is
  removed as soon as it is done, so an interrupted conversion resumes instead of starting over.
- Health check start period raised to two minutes.

## 2.0.1 — 2026-10-25

- Fix start-up failure (`PermissionError: /app/data/secret_key`) when the data volume is owned by
  root, as is typical for bind mounts and Docker Swarm volumes. The container now starts as root,
  fixes ownership of the data directory, then drops privileges to the `streamer` user before
  running anything. A missing or unwritable data directory produces a clear error instead of a
  traceback.

## 2.0.0 — 2026-10-25

A ground-up rework of the recording engine, the container and the web UI.

### Recording and playback
- Stations are now recorded as 10-second AAC/MPEG-TS HLS segments instead of 24 hourly MP3 files.
- The time shift is computed on every request from the station and listener timezones. Half-hour
  zones and daylight-saving changes on either side are handled exactly; the old whole-hour,
  computed-once model is gone.
- Gaps in the recording (station offline, buffer still filling) are filled with codec-matched
  fallback audio (bird song, voice, silence) or the live station, spliced with HLS discontinuities.
- New web player with a scrubbable timeline across the recent buffer, catch-up from the start of
  the hour, lock-screen / headset controls (Media Session), sleep timer and an installable PWA.
- Every stream still has a plain MP3 URL (`/listen/<stream>`) for smart speakers and car apps;
  liquidsoap relays the time-shifted playlist to Icecast.
- Configurable retention (default 30 h), rewind window (default 4 h) and per-stream bitrate.
- Log viewer (Settings → Logs) with search, regular expressions, errors-only filter, follow mode
  and download, covering the server logs and each stream's liquidsoap log.

### Container
- Liquidsoap 2.4.6 installed from Savonet's prebuilt package (amd64 and arm64). The image builds
  in under a minute instead of compiling OCaml for an hour.
- Base image is `debian:trixie-slim`; everything runs as the unprivileged `streamer` user.
- nginx fronts the web UI, HLS and the Icecast relay on a single port (8080). Port 8000 is still
  exposed for direct Icecast access.
- cron and logrotate are gone; supervisord, Icecast and the app rotate their own logs.
- `/app/data` is a declared volume; `docker-compose.yaml` uses a named volume so upgrades keep
  your configuration and recordings.
- `HEALTHCHECK` now queries the app (`/healthz`).

### Security
- Admin mode is enforced server-side on every management route (previously only hidden in the UI).
- A random Flask secret key is generated and persisted on first start (override with `SECRET_KEY`).
- CSRF protection on all forms and API calls; `SameSite=Lax`, `HttpOnly` session cookie.
- Icecast passwords are masked in the settings page.

### Upgrading from 1.x
- Settings and stream definitions are kept. v1 hourly recordings are converted into the new
  segment layout where possible; otherwise the buffer refills over the next day while fallback
  audio plays.
- The Icecast public hostname / protocol / port settings were replaced by an optional
  "Public address", since the UI and the streams now share one origin.
- If you ran 1.x without a volume, export the configuration from the old Settings page and import
  it into 2.0.
