  # Recorder. The source input lives in its own clock behind a buffer, so stalls and bursts from
  # flaky HLS/Icecast sources are absorbed instead of stalling the recorder or cutting the recording.
  live_raw = input.http(id="${sid}_live_raw", user_agent="$user_agent", new_track_on_metadata=false,
                        self_sync=true, max_buffer=20., timeout=$source_timeout, "$stream_input")
  live = buffer(id="${sid}_live", fallible=true, buffer=$source_buffer, max=$source_buffer_max, live_raw)

  # In-band song metadata (ICY StreamTitle etc.) with a timestamp, replayed time-shifted by the
  # web app. One tab-separated line per change: epoch, artist, title.
  def log_metadata(m) =
    clean = fun (v) -> string.replace(pattern="[\t\n\r]", fun (_) -> " ", v)
    title = clean(m["title"])
    artist = clean(m["artist"])
    if title != "" or artist != "" then
      file.write(append=true, data="#{int_of_float(time())}\t#{artist}\t#{title}\n", "$events_log")
    end
  end
  live_raw.on_metadata(synchronous=false, log_metadata)

  # AAC re-encode (default) or packet copy of the source ("copy" mode, AAC sources only). The HLS
  # output needs a bandwidth figure, which liquidsoap cannot infer for a packet copy.
  enc = $record_encoder

  def segment_name(m) =
    # Called when a segment is closed: derive its wall-clock start from the duration.
    start_ms = int_of_float((time() - m.duration) * 1000.)
    dur_ms = int_of_float(m.duration * 1000.)
    "#{start_ms}_#{dur_ms}_#{m.position}.#{m.extname}"
  end

  rec = output.file.hls(id="${sid}_record", fallible=true,
    segment_duration=10., segments=6, segments_overhead=null,
    persist_at="state.json", playlist="main.m3u8", segment_name=segment_name,
    "$hls_dir", [("index", enc.{id3 = false, bandwidth = $record_bandwidth})], live)
  guard("${sid}", rec)
