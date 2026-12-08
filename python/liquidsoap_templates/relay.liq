  # MP3 relay. A buffer sits between the HLS reader and the Icecast clock, so a slow playlist
  # fetch can never stall the output ("Latency is too high" / Icecast EPIPE).
  delayed_raw = input.ffmpeg(id="${sid}_delayed_raw", self_sync=true, "$relay_playlist_url")
  delayed = buffer(id="${sid}_delayed", fallible=true, buffer=$relay_buffer, max=$relay_buffer_max, delayed_raw)

  $backup_source

  # Segment metadata is meaningless to listeners; we publish our own title below.
  relay_out = fallback(id="${sid}_relay", track_sensitive=false, [drop_metadata(delayed), drop_metadata(backup)])

  # ICY "now playing" title for radios and apps: fetched from the web app every 30 s.
  last_title = ref("")
  def refresh_title() =
    title = string.trim(http.get(timeout=5., "$title_url"))
    if title != "" and title != last_title() then
      last_title := title
      relay_out.insert_metadata([("title", title)])
    end
  end
  thread.run(delay=10., every=30., refresh_title)

  ice = output.icecast(id="${sid}_icecast", fallible=true, %mp3,
    host="$icecast_host", port=$icecast_port, password="$icecast_source_password",
    mount="/$stream_mount", name="$stream_name", description="$stream_description", genre="Radio",
    url="$stream_url",
    relay_out)
  guard("${sid}", ice)
