tv
----
Experiments in streaming TV over the Internet using a closet Linux server

* Hardware is required for this project: ATSC (US) Digital TV tuner and antenna. I recommend the Hauppauge WinTV dualHD tuner (works with Linux)
* `w_scan2` is used to generate a local channel list (channels.conf)
* `tv.py` uses the `dvbv5-zap` Linux tool to capture input from the tuner and `nc` to a cloud server for distribution and transcoding
* `tv.py` runs both tuner adapters in one process (one systemd service; `tv.py 0` or `tv.py 1` runs a single adapter) and serves the web UI (`index.html`) itself, so channels, encoders, and CBR bitrates are configured from the page — one channel, encoder, and bitrate selector per adapter (`ffmpeg` constant-bitrate video encoder presets: VAAPI/NVENC/libx264/libx265/SVT-AV1/stream copy, defaulting to 5000 kbps), which also shows each adapter's live encoded/raw bitrates — rather than from WatchParty; changing any setting restarts only that adapter's capture pipeline, in-process. Selections persist to `channels-state.json` next to `tv.py` (override with `TV_STATE_FILE`; delete the file to reset to `channels.conf` order — `$TV_CHANNEL_<adapter>`/`$TV_ENCODER_<adapter>`/`$TV_BITRATE_<adapter>` still win over the persisted values)
* The script also takes care of retries in case of network outages
* Transcoding from mpeg2 video could be done locally before upload, but the capture server is really old and bad at encoding (old Celeron has no QuickSync)
* The cloud server runs a service to collect the input using `nc`, then `ffmpeg` to convert the video to a better output codec for web (h264, av1, h265)
* The output is distributed in multiple containers for testing
* Chained `ffmpeg` commands create HLS/DASH files on the server, and `tv.py` serves them (plus the UI and the mpegts streams) from its own HTTP server on port 80 (`TV_PORT` overrides, e.g. for unprivileged use), naming each adapter's streams `0.*`/`1.*` — e.g. `http://host/0.m3u8`, `0.mpd`, `0.ts` and `1.m3u8`, `1.mpd`, `1.ts` (`TV_BASEPATH` overrides the output directory). Segment/init filenames carry the pipeline start time (`0_<epoch-ms>_init.mp4`, `0_<epoch-ms>_chunk_…`), so those URLs are never reused and are served `Cache-Control: public, max-age=31536000, immutable`; the stable-named manifests stay `no-cache`. HLS history survives pipeline restarts (ffmpeg `append_list` accumulates segments; tv.py serves the playlist with per-generation init MAPs), while DASH windows reset per launch
* `tv.py` fans the captured and encoded MPEG-TS streams out to HTTP clients in-process (Python threads with per-client bounded queues — no Node.js `broadcast.js` anymore); the raw MPEG-2 stream is at `http://host:8080/` (adapter 0) / `:8081/` (adapter 1), the encoded stream at `:8180/`/`:8181/` and via the web UI paths above, for testing with VLC/ffplay/mpegts.js
* The html file provides a web viewer to test viewing the output containers using multiple client playback libraries (mpegts.js, hls.js, dash.js, video.js, shaka)
* Previous iterations of this project used tvheadend, RTMP, and nginx-rtmp but these were eventually replaced
