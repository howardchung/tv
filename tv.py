import gzip
import json
import mimetypes
import os
import re
import subprocess
import sys
import shlex
import queue
import threading
import time
from collections import deque
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNELS_FILE = os.path.join(HERE, 'channels.conf')
INDEX_FILE = os.path.join(HERE, 'index.html')
basepath = os.environ.get('TV_BASEPATH', '/var/www/html/')
if not basepath.endswith('/'):
    basepath += '/'
# Channel selections persist here across restarts (per adapter), unless
# overridden by $TV_STATE_FILE, $TV_CHANNEL_<adapter>, argv, etc. (see below).
STATE_FILE = os.environ.get('TV_STATE_FILE', os.path.join(HERE, 'channels-state.json'))


def parse_adapters():
    """Adapters to run: argv[1] is a comma-separated list ('0', '1', '0,1').

    With no argument both adapters run in this one process; pass a single
    adapter to run just that tuner (e.g. on a machine with only one).
    """
    if len(sys.argv) > 1 and sys.argv[1].strip():
        adapters = []
        for part in sys.argv[1].split(','):
            part = part.strip()
            if part.isdigit():
                adapters.append(part)
            elif part:
                print(f"Ignoring non-numeric adapter {part!r}")
        if adapters:
            return adapters
    return ['0', '1']


ADAPTERS = parse_adapters()


def load_channels(path=CHANNELS_FILE):
    """Channel names from channels.conf (first field of each line), de-duplicated."""
    names = []
    seen = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                # w_scan2 pads names with spaces; dvbv5-zap matches the stripped name.
                name = line.split(':', 1)[0].strip()
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
    except OSError as e:
        print(f"Could not read {path}: {e}")
    return names


CHANNEL_LIST = load_channels()
CHANNEL_SET = set(CHANNEL_LIST)

# Encoder presets selectable in the web UI: id -> (label, ffmpeg video args).
# All re-encoding presets use constant bitrate (CBR) with {bitrate} substituted
# in kbps from the adapter's configured bitrate (default 5000 kbps).
ENCODERS = {
    'av1_nvenc': ('AV1 · NVENC (hardware)', '-c:v av1_nvenc -extra_sei 0 -rc cbr -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k -g 30'),
    'h264_nvenc': ('H.264 · NVENC (hardware)', '-c:v h264_nvenc -extra_sei 0 -rc cbr -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k -g 30'),
    'hevc_nvenc': ('HEVC · NVENC (hardware)', '-c:v hevc_nvenc -extra_sei 0 -rc cbr -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k -g 30'),  # -extra_sei 0: needed (see test.sh), else A53 SEI from the input breaks the output
    'av1_vaapi': ('AV1 · VAAPI (hardware)', '-vaapi_device /dev/dri/renderD128 -vf \'format=nv12,hwupload\' -c:v av1_vaapi -sei -a53_cc -g 30 -rc_mode CBR -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k'),
    'h264_vaapi': ('H.264 · VAAPI (hardware)', '-vaapi_device /dev/dri/renderD128 -vf \'format=nv12,hwupload\' -c:v h264_vaapi -sei -a53_cc -g 30 -rc_mode CBR -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k'),
    'hevc_vaapi': ('HEVC · VAAPI (hardware)', '-vaapi_device /dev/dri/renderD128 -vf \'format=nv12,hwupload\' -c:v hevc_vaapi -sei -a53_cc -g 30 -rc_mode CBR -b:v {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k'),
    'libsvtav1': ('AV1 · SVT-AV1 (software)', '-c:v libsvtav1 -g 30 -preset 11 -svtav1-params rc=2 -b:v {bitrate}k -bufsize {bitrate}k'),  # -preset 9 for decent quality but requires a lot of CPU
    'libx264': ('H.264 · libx264 (software)', '-c:v libx264 -profile:v main -preset veryfast -x264-params "keyint=30:scenecut=0" -b:v {bitrate}k -minrate {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k -g 30'),
    'libx265': ('HEVC · libx265 (software)', '-c:v libx265 -preset veryfast -x265-params "keyint=30" -b:v {bitrate}k -minrate {bitrate}k -maxrate {bitrate}k -bufsize {bitrate}k'),
    'copy': ('Stream copy (no re-encode)', '-c:v copy'),
}
# Per-adapter defaults when neither env nor persisted state says otherwise.
DEFAULT_ENCODERS = {'0': 'hevc_vaapi', '1': 'hevc_vaapi'}

# CBR video bitrate options (in kbps) offered in the web UI, and bounds for
# values accepted from env vars, persisted state, or the API.
DEFAULT_BITRATE = 5000
MIN_BITRATE = 100
MAX_BITRATE = 50000
BITRATE_OPTIONS = [500, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 6000, 8000, 10000, 12000, 15000, 20000]


def parse_bitrate(value):
    """Parse a bitrate value into integer kbps within [MIN_BITRATE, MAX_BITRATE], or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        kbps = value
    elif isinstance(value, str):
        s = value.strip().lower()
        if not s:
            return None
        mult = 1
        if s.endswith('kbps'):
            s = s[:-4].strip()
        elif s.endswith('k'):
            s = s[:-1].strip()
        elif s.endswith('mbps'):
            s = s[:-4].strip()
            mult = 1000
        elif s.endswith('m'):
            s = s[:-1].strip()
            mult = 1000
        try:
            kbps = int(round(float(s) * mult)) if mult > 1 else int(s)
        except ValueError:
            return None
    else:
        return None
    if MIN_BITRATE <= kbps <= MAX_BITRATE:
        return kbps
    return None


def load_persisted_state(path=STATE_FILE, quiet=False):
    """Persisted (channels, encoders, bitrates) per adapter from the state file.

    Current format: {"adapters": {"0": {"channel": ..., "encoder": ..., "bitrate": ...}, ...}}.
    The previous flat format {"0": channel, ...} is still understood.
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, {}, {}
    except (OSError, ValueError) as e:
        if not quiet:
            print(f"Ignoring unreadable state file {path}: {e}")
        return {}, {}, {}
    if not isinstance(data, dict):
        if not quiet:
            print(f"Ignoring malformed state file {path}: expected a JSON object")
        return {}, {}, {}
    channels, encoders, bitrates = {}, {}, {}
    adapters = data.get('adapters')
    if isinstance(adapters, dict):
        for key, value in adapters.items():
            if isinstance(value, dict):
                if isinstance(value.get('channel'), str):
                    channels[str(key)] = value['channel']
                if isinstance(value.get('encoder'), str):
                    encoders[str(key)] = value['encoder']
                parsed_br = parse_bitrate(value.get('bitrate'))
                if parsed_br is not None:
                    bitrates[str(key)] = parsed_br
            elif isinstance(value, str):
                channels[str(key)] = value
        return channels, encoders, bitrates
    # Legacy flat format: {adapter: channel}
    return {str(k): v for k, v in data.items() if isinstance(v, str)}, {}, {}


PERSISTED_CHANNELS, PERSISTED_ENCODERS, PERSISTED_BITRATES = load_persisted_state()
_save_lock = threading.Lock()


def save_persisted_channels():
    """Write the current selections to STATE_FILE atomically, merging with
    entries for adapters this process doesn't manage (single-adapter mode)."""
    with _save_lock:
        with state_lock:
            current = {a: {'channel': tuners[a].desired,
                           'encoder': tuners[a].desired_encoder,
                           'bitrate': tuners[a].desired_bitrate} for a in ADAPTERS}
        old_channels, old_encoders, old_bitrates = load_persisted_state(quiet=True)
        adapters = {}
        for a in set(old_channels) | set(old_encoders) | set(old_bitrates) | set(current):
            entry = {}
            if a in old_channels:
                entry['channel'] = old_channels[a]
            if a in old_encoders:
                entry['encoder'] = old_encoders[a]
            if a in old_bitrates:
                entry['bitrate'] = old_bitrates[a]
            adapters[a] = entry
        for a, entry in current.items():
            adapters[a].update(entry)
        data = {'adapters': adapters}
        tmp = f"{STATE_FILE}.tmp{os.getpid()}"
        try:
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write('\n')
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, STATE_FILE)
        except OSError as e:
            print(f"WARNING: could not persist configuration to {STATE_FILE}: {e}", flush=True)
            try:
                os.remove(tmp)
            except OSError:
                pass


def initial_channel_for(adapter):
    """Initial channel, in precedence order:
    1. explicit $TV_CHANNEL_<adapter> (or argv[2] / $TV_CHANNEL in single-adapter mode)
    2. the persisted selection from STATE_FILE
    3. the first entry in channels.conf
    """
    explicit = os.environ.get(f'TV_CHANNEL_{adapter}', '')
    if not explicit and len(ADAPTERS) == 1:
        explicit = sys.argv[2] if len(sys.argv) > 2 else os.environ.get('TV_CHANNEL', '')
    persisted = PERSISTED_CHANNELS.get(adapter, '')
    if explicit in CHANNEL_SET:
        if persisted in CHANNEL_SET and persisted != explicit:
            print(f"Adapter {adapter}: initial channel {explicit!r} overrides persisted {persisted!r}")
        return explicit
    if explicit:
        print(f"Ignoring unknown initial channel {explicit!r} for adapter {adapter}")
    if persisted in CHANNEL_SET:
        print(f"Adapter {adapter}: restored persisted channel {persisted!r}")
        return persisted
    if persisted:
        print(f"Ignoring unknown persisted channel {persisted!r} for adapter {adapter}")
    return CHANNEL_LIST[0] if CHANNEL_LIST else ''


def initial_encoder_for(adapter):
    """Initial encoder, in precedence order:
    1. explicit $TV_ENCODER_<adapter> (or $TV_ENCODER in single-adapter mode)
    2. the persisted selection from STATE_FILE
    3. the per-adapter default (DEFAULT_ENCODERS)
    """
    explicit = os.environ.get(f'TV_ENCODER_{adapter}', '')
    if not explicit and len(ADAPTERS) == 1:
        explicit = os.environ.get('TV_ENCODER', '')
    persisted = PERSISTED_ENCODERS.get(adapter, '')
    if explicit in ENCODERS:
        if persisted in ENCODERS and persisted != explicit:
            print(f"Adapter {adapter}: initial encoder {explicit!r} overrides persisted {persisted!r}")
        return explicit
    if explicit:
        print(f"Ignoring unknown initial encoder {explicit!r} for adapter {adapter}")
    if persisted in ENCODERS:
        print(f"Adapter {adapter}: restored persisted encoder {persisted!r}")
        return persisted
    if persisted:
        print(f"Ignoring unknown persisted encoder {persisted!r} for adapter {adapter}")
    return DEFAULT_ENCODERS.get(adapter, 'hevc_vaapi')


def initial_bitrate_for(adapter):
    """Initial video bitrate (kbps), in precedence order:
    1. explicit $TV_BITRATE_<adapter> (or $TV_BITRATE in single-adapter mode)
    2. the persisted selection from STATE_FILE
    3. DEFAULT_BITRATE
    """
    explicit_raw = os.environ.get(f'TV_BITRATE_{adapter}', '')
    if not explicit_raw and len(ADAPTERS) == 1:
        explicit_raw = os.environ.get('TV_BITRATE', '')
    explicit = parse_bitrate(explicit_raw)
    persisted = PERSISTED_BITRATES.get(adapter)
    if explicit is not None:
        if persisted is not None and persisted != explicit:
            print(f"Adapter {adapter}: initial bitrate {explicit}k overrides persisted {persisted}k")
        return explicit
    if explicit_raw:
        print(f"Ignoring invalid initial bitrate {explicit_raw!r} for adapter {adapter}")
    if persisted is not None:
        print(f"Adapter {adapter}: restored persisted bitrate {persisted}k")
        return persisted
    return DEFAULT_BITRATE


# Only restart on "Non-monotonic DTS" after this many seconds of uptime,
# and only if it's logged DTS_MAX_COUNT times within DTS_WINDOW seconds
DTS_GRACE_PERIOD = 3600
DTS_MAX_COUNT = 5
DTS_WINDOW = 60

mimetypes.add_type('application/vnd.apple.mpegurl', '.m3u8')
mimetypes.add_type('application/dash+xml', '.mpd')
mimetypes.add_type('video/mp2t', '.ts')
mimetypes.add_type('video/mp4', '.m4s')

# The web UI (HTTP handler threads) only ever sets Tuner.desired; the main
# loop owns the subprocesses and performs the actual restarts.
state_lock = threading.Lock()

# ffmpeg stderr lines from all tuners: (tuner, generation, line), filled by
# reader threads so the main loop never blocks on a pipe.
line_queue = queue.Queue()


class Throughput:
    """Rolling-window byte counter for live bitrate display (per-second buckets)."""

    def __init__(self, window=10):
        self.window = window
        self.lock = threading.Lock()
        self.buckets = {}  # int(epoch second) -> bytes

    def add(self, n):
        if n <= 0:
            return
        sec = int(time.time())
        with self.lock:
            self.buckets[sec] = self.buckets.get(sec, 0) + n

    def reset(self):
        with self.lock:
            self.buckets.clear()

    def kbps(self):
        now = int(time.time())
        with self.lock:
            for sec in [s for s in self.buckets if s <= now - self.window]:
                del self.buckets[sec]
            if not self.buckets:
                return 0
            total = sum(self.buckets.values())
            span = min(self.window, now - min(self.buckets) + 1)
            return total * 8 // span // 1000


class Fanout:
    """One-to-many live stream fan-out (replaces broadcast.js).

    A single reader thread publishes chunks; each HTTP client subscribes
    with its own bounded queue. A client that can't keep up drops its
    oldest chunks (staying at the live edge) instead of stalling the
    publisher or buffering without bound.
    """

    def __init__(self, max_chunks=32):
        self.max_chunks = max_chunks
        self.subscribers = set()
        self.generation = 0
        self.lock = threading.Lock()

    def begin(self):
        """Start a new epoch (each pipeline launch); returns its generation."""
        with self.lock:
            self.generation += 1
            return self.generation

    def finish(self, generation):
        """End an epoch (reader EOF); no-op if a newer epoch already began."""
        with self.lock:
            if generation == self.generation:
                self._close_locked()

    def close(self):
        with self.lock:
            self._close_locked()

    def _close_locked(self):
        self.generation += 1
        subscribers = list(self.subscribers)
        self.subscribers.clear()
        for q in subscribers:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass

    def subscribe(self):
        q = queue.Queue(maxsize=self.max_chunks)
        with self.lock:
            self.subscribers.add(q)
            return q, self.generation

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def publish(self, chunk, generation):
        """Deliver a chunk to all subscribers. False if this epoch is stale."""
        with self.lock:
            if generation != self.generation:
                return False
            subscribers = list(self.subscribers)
        for q in subscribers:
            try:
                q.put_nowait(chunk)
            except queue.Full:
                # Slow client: drop its oldest chunk and keep the new one,
                # so it stays near the live edge instead of falling behind.
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except (queue.Empty, queue.Full):
                    pass
        return True


def stream_fanout(handler, fanout):
    """Serve one fan-out stream as HTTP/1.1 chunked, until it ends or the client goes away."""
    handler.protocol_version = "HTTP/1.1"
    handler.send_response(200)
    handler.send_header('Access-Control-Allow-Origin', '*')
    handler.send_header('Content-Type', 'video/mp2t')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Transfer-Encoding', 'chunked')
    handler.end_headers()
    if handler.command == 'HEAD':
        return

    q, generation = fanout.subscribe()
    try:
        while True:
            try:
                item = q.get(timeout=2)
            except queue.Empty:
                if fanout.generation != generation:
                    break
                continue
            if item is None:
                break
            handler.wfile.write(f"{len(item):x}\r\n".encode() + item + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        fanout.unsubscribe(q)


def make_stream_handler(fanout):
    class StreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tv.py/1.0"

        def log_message(self, fmt, *args):
            try:
                print(f"{self.address_string()} {fmt % args}", flush=True)
            except Exception:
                pass

        def do_GET(self):
            stream_fanout(self, fanout)

        def do_HEAD(self):
            stream_fanout(self, fanout)

    return StreamHandler


def _pump_raw(tuner, generation, epoch, src, dst):
    """zap.stdout -> ffmpeg stdin (passthrough) and -> raw HTTP subscribers."""
    try:
        while tuner.generation == generation:
            chunk = src.read1(65536)
            if not chunk:
                break
            if not tuner.raw_fanout.publish(chunk, epoch):
                break
            tuner.raw_counter.add(len(chunk))
            view = memoryview(chunk)
            while view:
                view = view[os.write(dst.fileno(), view):]
    except Exception as e:
        print(f"[{tuner.name}] raw fan-out reader stopping: {e!r}", flush=True)
    finally:
        tuner.raw_fanout.finish(epoch)
        # Closing zap's stdout gives zap SIGPIPE if it's still running;
        # closing ffmpeg's stdin gives ffmpeg EOF if zap ended first.
        try:
            src.close()
        except Exception:
            pass
        try:
            dst.close()
        except Exception:
            pass


def _pump_ts(tuner, generation, epoch, src):
    """ffmpeg.stdout -> encoded-TS HTTP subscribers."""
    try:
        while tuner.generation == generation:
            chunk = src.read1(65536)
            if not chunk:
                break
            if not tuner.ts_fanout.publish(chunk, epoch):
                break
            tuner.ts_counter.add(len(chunk))
    except Exception as e:
        print(f"[{tuner.name}] TS fan-out reader stopping: {e!r}", flush=True)
    finally:
        tuner.ts_fanout.finish(epoch)
        try:
            src.close()
        except Exception:
            pass


class Tuner:
    """One adapter's pipeline: dvbv5-zap -> ffmpeg, fanned out in-process."""

    def __init__(self, adapter):
        self.adapter = adapter
        self.name = adapter  # stream name: 0.m3u8, 0.mpd, 0.ts, ...
        self.procs = []
        self.threads = []
        self.ffmpeg_proc = None
        self.raw_fanout = Fanout()
        self.ts_fanout = Fanout()
        self.raw_counter = Throughput()
        self.ts_counter = Throughput()
        # Generation token (pipeline start epoch-ms) embedded in segment
        # filenames; unique per launch, so segment URLs are never reused
        # and the segments are safe to cache immutably.
        self.gen_token = ''
        self.started = time.time()
        self.generation = 0  # bumped on stop so stale stderr lines are dropped
        self.dts_times = deque()
        self.current = initial_channel_for(adapter)
        self.desired = self.current
        self.encoder = initial_encoder_for(adapter)
        self.desired_encoder = self.encoder
        self.bitrate = initial_bitrate_for(adapter)
        self.desired_bitrate = self.bitrate
        self.restart_requested = threading.Event()
        self.restart_not_before = 0.0

    @property
    def raw_port(self):
        return 8080 + int(self.adapter)

    @property
    def ts_port(self):
        return 8180 + int(self.adapter)

    def request_restart(self):
        # Don't hammer a tuner whose pipeline died almost immediately;
        # defer (per-tuner, so the other adapter keeps running meanwhile).
        if time.time() - self.started < 3:
            self.restart_not_before = max(self.restart_not_before, self.started + 3)
        self.restart_requested.set()

    def to_json(self):
        return {'adapter': int(self.adapter), 'stream': self.name,
                'channel': self.current, 'desired': self.desired,
                'encoder': self.encoder, 'desiredEncoder': self.desired_encoder,
                'bitrate': self.bitrate, 'desiredBitrate': self.desired_bitrate,
                'generation': self.gen_token,
                'bitrateKbps': self.ts_counter.kbps(),
                'rawBitrateKbps': self.raw_counter.kbps()}


tuners = {a: Tuner(a) for a in ADAPTERS}


def get_state():
    with state_lock:
        adapters = [tuners[a].to_json() for a in ADAPTERS]
    # List encoders grouped by encoder backend (hardware backends alphabetically,
    # then software encoders, then Stream copy), and by codec within each group.
    def encoder_sort_key(item):
        label = item[1][0]
        if ' · ' not in label:
            return (2, '', label.lower())
        codec, backend = label.split(' · ', 1)
        if '(software)' in backend:
            return (1, '', codec.lower())
        return (0, backend.lower(), codec.lower())

    encoders = [{'id': k, 'label': v[0]} for k, v in sorted(ENCODERS.items(), key=encoder_sort_key)]
    bitrates = [{'value': b, 'label': f'{b} kbps'} for b in BITRATE_OPTIONS]
    return {'adapters': adapters, 'channels': CHANNEL_LIST,
            'encoders': encoders, 'bitrates': bitrates}


def resolve_tuner(adapter_name):
    """Map a requested adapter to a Tuner; None means 'the only one' if unambiguous."""
    if adapter_name in (None, ''):
        if len(tuners) == 1:
            return next(iter(tuners.values()))
        return None
    return tuners.get(str(adapter_name))


def request_config(adapter_name, channel_name=None, encoder_name=None, bitrate=None):
    """Record a channel, encoder, and/or bitrate change from the web UI.

    Returns an error string, or None on success. Any field may be
    omitted (None/empty) to leave it unchanged.
    """
    tuner = resolve_tuner(adapter_name)
    if tuner is None:
        return f'unknown or missing adapter {adapter_name!r}'
    channel_name = channel_name or None
    encoder_name = encoder_name or None
    bitrate_raw = None if bitrate in (None, '') else bitrate
    bitrate_val = None
    if channel_name is not None and channel_name not in CHANNEL_SET:
        return f'unknown channel {channel_name!r}'
    if encoder_name is not None and encoder_name not in ENCODERS:
        return f'unknown encoder {encoder_name!r}'
    if bitrate_raw is not None:
        bitrate_val = parse_bitrate(bitrate_raw)
        if bitrate_val is None:
            return f'invalid bitrate {bitrate_raw!r} (expected {MIN_BITRATE}-{MAX_BITRATE} kbps)'
    if channel_name is None and encoder_name is None and bitrate_val is None:
        return 'nothing to change: supply channel, encoder, and/or bitrate'
    with state_lock:
        if channel_name is not None:
            tuner.desired = channel_name
        if encoder_name is not None:
            tuner.desired_encoder = encoder_name
        if bitrate_val is not None:
            tuner.desired_bitrate = bitrate_val
    print(f"Configuration change requested: adapter {tuner.adapter}, "
          f"channel {channel_name!r}, encoder {encoder_name!r}, bitrate {bitrate_val!r}")
    save_persisted_channels()
    return None


def stop_pipeline(tuner):
    tuner.generation += 1
    for p in tuner.procs:
        try:
            p.terminate()
        except Exception:
            pass
    for p in tuner.procs:
        try:
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    tuner.procs.clear()
    tuner.ffmpeg_proc = None
    for t in tuner.threads:
        t.join(timeout=3)
    tuner.threads.clear()
    tuner.raw_fanout.close()
    tuner.ts_fanout.close()


def read_stderr(tuner, generation, stream):
    for raw_line in iter(stream.readline, b''):
        line_queue.put((tuner, generation, raw_line.decode('utf-8', 'replace')))


def launch(tuner):
    channel = tuner.current
    if not channel or channel not in CHANNEL_SET:
        print(f"[{tuner.name}] Refusing to launch, unknown channel: {channel!r}")
        return

    # ffmpeg output files are named after the adapter, not the channel,
    # so the manifest URLs (0.m3u8, 1.mpd, ...) stay stable when the channel
    # changes. Segment/init filenames additionally carry this launch's
    # generation token, so a segment URL's content never changes and the
    # segments can be cached immutably (see Handler.send_file).
    name = tuner.name
    tuner.gen_token = str(int(time.time() * 1000))
    gen = tuner.gen_token

    outname_hls = basepath + name + '.m3u8'
    outname_dash = basepath + name + '.mpd'

    # One encode, three outputs via the tee muxer. Per-output options go in [brackets]
    # joined by ':', outputs are joined by '|'. `name` is the numeric adapter id,
    # so it can't contain any tee-special characters (: , | [ ] \).
    tee_hls = f'[f=hls:hls_time=6:hls_list_size=4800:hls_flags=delete_segments+append_list:hls_segment_type=fmp4:hls_fmp4_init_filename={name}_{gen}_init.mp4:hls_segment_filename={basepath}{name}_{gen}_%03d.m4s]{outname_hls}'
    tee_dash = f'[f=dash:seg_duration=6:window_size=100:extra_window_size=1:init_seg_name={name}_{gen}_init_$RepresentationID$.mp4:media_seg_name={name}_{gen}_chunk_$RepresentationID$-$Number$.$ext$]{outname_dash}'
    tee_ts = '[f=mpegts]pipe:1'  # fanned out in-process to /<adapter>.ts
    container_tee = ['-map', '0:v:0', '-map', '0:a:0', '-f', 'tee', f'{tee_hls}|{tee_dash}|{tee_ts}']

    if tuner.encoder not in ENCODERS:
        print(f"[{name}] Unknown encoder {tuner.encoder!r}, falling back to default")
        tuner.encoder = DEFAULT_ENCODERS.get(tuner.adapter, 'hevc_vaapi')
    encode = ENCODERS[tuner.encoder][1].format(bitrate=tuner.bitrate)

    # -flags +global_header (below) puts SPS/PPS in the encoder extradata. Without it the tee muxer
    # gives the DASH muxer no extradata, so the MPD says codecs="avc1" instead of e.g. "avc1.4d401f".
    # hvc1 so Safari/DASH players accept HEVC in fMP4; only valid when actually encoding HEVC
    tags = ['-tag:a', 'mp4a']
    if tuner.encoder in ('hevc_vaapi', 'libx265', 'hevc_nvenc'):
        tags = ['-tag:v', 'hvc1', *tags]

    # No shell: every argument is passed as a separate argv entry, so nothing in
    # `channel` can be interpreted as shell syntax. `channel` is additionally
    # restricted to names parsed from channels.conf (CHANNEL_SET).
    zap = subprocess.Popen(
        ['dvbv5-zap', f'--adapter={tuner.adapter}', '--input-format=ZAP', '-c', CHANNELS_FILE, '-o', '-', channel],
        stdout=subprocess.PIPE,
    )
    ffmpeg = subprocess.Popen(
        ['ffmpeg', '-i', 'pipe:', *shlex.split(encode), '-c:a', 'aac', '-ac', '2', '-r', '30', '-flags', '+global_header', *tags, *container_tee],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )

    # In-process fan-out (formerly two broadcast.js processes per tuner):
    # the raw reader feeds ffmpeg's stdin, both readers feed HTTP subscribers.
    raw_epoch = tuner.raw_fanout.begin()
    ts_epoch = tuner.ts_fanout.begin()
    raw_thread = threading.Thread(
        target=_pump_raw, args=(tuner, tuner.generation, raw_epoch, zap.stdout, ffmpeg.stdin), daemon=True)
    ts_thread = threading.Thread(
        target=_pump_ts, args=(tuner, tuner.generation, ts_epoch, ffmpeg.stdout), daemon=True)
    raw_thread.start()
    ts_thread.start()

    tuner.procs.extend([zap, ffmpeg])
    tuner.threads.extend([raw_thread, ts_thread])
    tuner.raw_counter.reset()
    tuner.ts_counter.reset()
    tuner.ffmpeg_proc = ffmpeg
    tuner.started = time.time()
    tuner.restart_not_before = 0.0
    tuner.dts_times.clear()
    threading.Thread(target=read_stderr, args=(tuner, tuner.generation, ffmpeg.stderr), daemon=True).start()
    print(f"[{name}] Pipeline started: adapter {tuner.adapter}, channel {channel!r}, encoder {tuner.encoder!r}, bitrate {tuner.bitrate}k, stream /{name}")


def cleanup_old_files():
    # Keep the current pipelines' .mp4 init segments alive (the playlists
    # reference them, and ffmpeg writes them only once), and delete
    # anything untouched for a day, mirroring the old shell one-liners.
    # Init segments from older generations are no longer touched, so they
    # age out with everything else instead of accumulating forever.
    current_inits = [(t.name, t.gen_token) for t in tuners.values() if t.gen_token]
    cutoff = time.time() - 1440 * 60
    try:
        names = os.listdir(basepath)
    except OSError:
        return
    for name in names:
        path = os.path.join(basepath, name)
        try:
            if any(name == f'{a}_{g}_init.mp4' or name.startswith(f'{a}_{g}_init_')
                   for a, g in current_inits):
                os.utime(path, None)
            elif os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def handle_line(tuner, generation, line):
    if generation != tuner.generation:
        return  # stderr from a previous pipeline of this tuner
    print(f"[{tuner.name}] {line.rstrip()}")
    if "Non-monotonic DTS" in line and time.time() - tuner.started > DTS_GRACE_PERIOD:
        now = time.time()
        tuner.dts_times.append(now)
        while tuner.dts_times and now - tuner.dts_times[0] > DTS_WINDOW:
            tuner.dts_times.popleft()
        if len(tuner.dts_times) >= DTS_MAX_COUNT:
            print(f"[{tuner.name}] {len(tuner.dts_times)} Non-monotonic DTS warnings in {DTS_WINDOW}s, restarting")
            tuner.request_restart()


def rewrite_hls_playlist(text, adapter):
    """Fix up an ffmpeg HLS playlist for serving after pipeline restarts.

    ffmpeg's append_list muxer already accumulates segment entries across
    restarts (with a discontinuity between generations), but it leaves a
    single #EXT-X-MAP at the top naming the *latest* generation's init
    segment — so segments from earlier generations would be described by
    the wrong init. Re-emit one MAP per generation (segments are named
    <adapter>_<generation>_..., so generations are recoverable from the
    URIs), preserving all other tags, durations, and media sequence.
    """
    header, entries, pending_tags = [], [], []
    pending_extinf, endlist, seen_segment = None, False, False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#EXT-X-MAP'):
            continue
        if line.startswith('#EXTINF'):
            pending_extinf = line
        elif line.startswith('#'):
            if line.startswith('#EXT-X-ENDLIST'):
                endlist = True
            elif not seen_segment:
                header.append(line)
            else:
                pending_tags.append(line)
        else:
            entries.append({'tags': pending_tags, 'extinf': pending_extinf, 'uri': line})
            pending_tags, pending_extinf, seen_segment = [], None, True
    if not entries:
        return text

    groups = []
    for entry in entries:
        m = re.match(r'^(\d+)_(\d+)_', entry['uri'])
        key = (m.group(1), m.group(2)) if m else (str(adapter), 'legacy')
        if not groups or groups[-1][0] != key:
            groups.append((key, [entry]))
        else:
            groups[-1][1].append(entry)

    out = list(header)
    for (entry_adapter, gen), group in groups:
        init = f'{entry_adapter}_init.mp4' if gen == 'legacy' else f'{entry_adapter}_{gen}_init.mp4'
        out.append(f'#EXT-X-MAP:URI="{init}"')
        for entry in group:
            out.extend(entry['tags'])
            if entry['extinf']:
                out.append(entry['extinf'])
            out.append(entry['uri'])
    if endlist:
        out.append('#EXT-X-ENDLIST')
    return '\n'.join(out) + '\n'


class Handler(BaseHTTPRequestHandler):
    server_version = "tv.py/1.0"

    def log_message(self, fmt, *args):
        try:
            print(f"{self.address_string()} {fmt % args}", flush=True)
        except Exception:
            pass

    # -- helpers ---------------------------------------------------------
    def send_common(self, status, content_type, length=None, cache='no-store', extra=()):
        self.send_response(status)
        self.send_header('Access-Control-Allow-Origin', '*')
        if content_type is not None:
            self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', cache)
        if length is not None:
            self.send_header('Content-Length', str(length))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_common(status, 'application/json', len(body))
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_file(self, path, content_type, body=None):
        # Static-file serving with the same headers nginx.conf gives the
        # HLS/DASH locations: CORS *, Cache-Control no-cache, the MIME types
        # in `types {}`, gzip for m3u8/mpd (gzip_types), plus nginx's usual
        # static validators/range support (ETag, Last-Modified, Accept-Ranges).
        # `body` optionally overrides the file content (rewritten playlist).
        try:
            st = os.stat(path)
        except OSError:
            self.send_json(404, {'error': 'not found'})
            return
        size = len(body) if body is not None else st.st_size
        etag = f'W/"{st.st_mtime_ns:x}-{size:x}"'
        last_modified = formatdate(st.st_mtime, usegmt=True)
        validators = [('ETag', etag), ('Last-Modified', last_modified)]
        # Generation-named segment/init files (<adapter>_<gen>_...) are
        # never reused by a later pipeline, so their content is immutable
        # and they can be cached forever. Manifests (stable names, content
        # changes every ~6s), legacy segment names, and everything else
        # must revalidate.
        cache = ('public, max-age=31536000, immutable'
                 if re.match(r'^\d+_\d+_', os.path.basename(path)) else 'no-cache')

        # Conditional requests (If-None-Match wins over If-Modified-Since).
        inm = self.headers.get('If-None-Match')
        if inm is not None:
            candidates = [c.strip() for c in inm.split(',')]
            if '*' in candidates or etag in candidates:
                self.send_common(304, None, None, cache=cache, extra=validators)
                return
        else:
            ims = self.headers.get('If-Modified-Since')
            if ims:
                try:
                    if parsedate_to_datetime(ims).timestamp() >= int(st.st_mtime):
                        self.send_common(304, None, None, cache=cache, extra=validators)
                        return
                except (TypeError, ValueError, OverflowError):
                    pass

        range_value = (self.headers.get('Range') or '').strip()

        # gzip for manifests only, as in nginx.conf gzip_types. (Ranges are
        # served uncompressed; players don't range on manifests anyway.)
        accept_encoding = [t.split(';')[0].strip().lower()
                             for t in (self.headers.get('Accept-Encoding') or '').split(',')]
        gzippable = content_type in ('application/vnd.apple.mpegurl', 'application/dash+xml')
        if gzippable and 'gzip' in accept_encoding and not range_value:
            try:
                if body is not None:
                    raw = body
                else:
                    with open(path, 'rb') as f:
                        raw = f.read()
                gz = gzip.compress(raw)
            except OSError:
                self.send_json(404, {'error': 'not found'})
                return
            self.send_common(200, content_type, len(gz), cache=cache,
                             extra=[('Content-Encoding', 'gzip'), ('Vary', 'Accept-Encoding')] + validators)
            if self.command != 'HEAD':
                try:
                    self.wfile.write(gz)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return

        # Single-range support (206/416), as nginx's static module provides.
        start, end, status = 0, size - 1, 200
        rng = re.fullmatch(r'bytes=(\d*)-(\d*)', range_value) if range_value else None
        if rng and ',' not in range_value:
            first, last = rng.groups()
            if first == '' and last == '':
                pass  # meaningless range: ignore it, serve the whole file
            elif first == '':
                suffix = int(last)
                start = max(size - suffix, 0)
            else:
                start = int(first)
                end = size - 1 if last == '' else min(int(last), size - 1)
            if not (first == '' and last == ''):
                if size == 0 or start > end or start >= size:
                    self.send_common(416, content_type, 0, cache=cache,
                                     extra=[('Content-Range', f'bytes */{size}'),
                                            ('Accept-Ranges', 'bytes')] + validators)
                    return
                status = 206

        length = end - start + 1 if size else 0
        extra = [('Accept-Ranges', 'bytes')] + validators
        if status == 206:
            extra.append(('Content-Range', f'bytes {start}-{end}/{size}'))
        self.send_common(status, content_type, length, cache=cache, extra=extra)
        if self.command == 'HEAD':
            return
        try:
            if body is not None:
                self.wfile.write(body[start:start + length])
            else:
                with open(path, 'rb') as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- routes ----------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def route(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/' or path.lower().endswith(('.html', '.htm')):
            # Serve any HTML page next to tv.py (index.html, mpeg.html, ...);
            # '/' is the index page. The resolved path is confined to HERE
            # so '..' segments cannot escape it.
            if path == '/':
                html_path = INDEX_FILE
            else:
                rel = unquote(path).lstrip('/')
                html_path = os.path.normpath(os.path.join(HERE, rel))
                if os.path.commonpath([HERE, html_path]) != HERE:
                    self.send_json(404, {'error': 'not found'})
                    return
            self.send_file(html_path, 'text/html; charset=utf-8')
        elif path in ('/api/state', '/api/channels'):
            self.send_json(200, get_state())
        elif path == '/api/channel':
            # GET alias: /api/channel?adapter=1&channel=KOMO&encoder=libx264&bitrate=5000
            qs = parse_qs(parsed.query)
            self.set_config(qs.get('adapter', [''])[0], qs.get('channel', [''])[0],
                            qs.get('encoder', [''])[0], qs.get('bitrate', [''])[0])
        else:
            name = os.path.basename(path)
            # Encoded MPEG-TS stream for a managed adapter: /0, /0.ts, /1, /1.ts, ...
            stem = name[:-3] if name.endswith('.ts') else name
            if stem.isdigit() and stem in tuners and path == f'/{name}':
                stream_fanout(self, tuners[stem].ts_fanout)
                return
            # HLS/DASH manifests and segments written by ffmpeg, per adapter:
            # 0.m3u8, 0.mpd, 0_<gen>_init.mp4, 0_<gen>_chunk_0-1.m4s, ...
            # (legacy HLS media segments <adapter><index>.m4s also served).
            for adapter in tuners:
                if (name in (adapter + '.m3u8', adapter + '.mpd')
                        or name.startswith(adapter + '_')
                        or re.fullmatch(re.escape(adapter) + r'\d+\.(?:m4s|ts)', name)):
                    content_type = mimetypes.guess_type(name)[0] or 'application/octet-stream'
                    file_path = os.path.join(basepath, name)
                    body = None
                    if name.endswith('.m3u8'):
                        # Serve per-generation MAP fixups so segment history
                        # accumulated by ffmpeg's append_list across restarts
                        # stays playable (see rewrite_hls_playlist).
                        try:
                            with open(file_path, 'rb') as f:
                                raw = f.read()
                        except OSError:
                            self.send_json(404, {'error': 'not found'})
                            return
                        body = rewrite_hls_playlist(raw.decode('utf-8', 'replace'), adapter).encode()
                    self.send_file(file_path, content_type, body=body)
                    return
            self.send_json(404, {'error': 'not found'})

    def set_config(self, adapter_name, channel_name, encoder_name, bitrate=None):
        error = request_config(adapter_name, channel_name, encoder_name, bitrate)
        if error is None:
            self.send_json(200, get_state())
        else:
            self.send_json(400, {'error': error})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != '/api/channel':
            self.send_json(404, {'error': 'not found'})
            return
        try:
            length = min(int(self.headers.get('Content-Length') or 0), 65536)
        except ValueError:
            length = 0
        body = self.rfile.read(length).decode('utf-8', 'replace') if length else ''
        adapter_name = ''
        channel_name = ''
        encoder_name = ''
        bitrate = ''
        if 'application/json' in (self.headers.get('Content-Type') or ''):
            try:
                data = json.loads(body)
                adapter_name = str(data.get('adapter', ''))
                channel_name = str(data.get('channel', ''))
                encoder_name = str(data.get('encoder', ''))
                raw_br = data.get('bitrate')
                bitrate = '' if raw_br is None else raw_br
            except (ValueError, AttributeError):
                self.send_json(400, {'error': 'invalid JSON body'})
                return
        else:
            qs = parse_qs(body)
            adapter_name = qs.get('adapter', [''])[0]
            channel_name = qs.get('channel', [''])[0]
            encoder_name = qs.get('encoder', [''])[0]
            bitrate = qs.get('bitrate', [''])[0]
        self.set_config(adapter_name, channel_name, encoder_name, bitrate)


def start_server(port, handler_class, label):
    server = ThreadingHTTPServer(('0.0.0.0', port), handler_class)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Serving {label} on http://0.0.0.0:{port}/")
    return server


def start_web_server():
    port = int(os.environ.get('TV_PORT', 80))
    streams = ', '.join('/' + a for a in ADAPTERS)
    return start_server(port, Handler, f"web UI and {streams} streams (adapters {', '.join(ADAPTERS)})")


def start_stream_servers():
    # Dedicated raw/encoded-TS listeners, as broadcast.js used to provide:
    # raw MPEG-2 TS on 8080+adapter, encoded MPEG-TS on 8180+adapter.
    for tuner in tuners.values():
        start_server(tuner.raw_port, make_stream_handler(tuner.raw_fanout),
                     f"adapter {tuner.adapter} raw MPEG-TS")
        start_server(tuner.ts_port, make_stream_handler(tuner.ts_fanout),
                     f"adapter {tuner.adapter} MPEG-TS")


web_server = start_web_server()
start_stream_servers()
for tuner in tuners.values():
    launch(tuner)

last_cleanup = 0
while True:
    # Drain ffmpeg stderr (with a short wait so the checks below stay responsive).
    try:
        tuner, generation, line = line_queue.get(timeout=0.5)
        handle_line(tuner, generation, line)
        while True:
            tuner, generation, line = line_queue.get_nowait()
            handle_line(tuner, generation, line)
    except queue.Empty:
        pass

    for tuner in tuners.values():
        with state_lock:
            if (tuner.desired != tuner.current
                    or tuner.desired_encoder != tuner.encoder
                    or tuner.desired_bitrate != tuner.bitrate):
                tuner.current = tuner.desired
                tuner.encoder = tuner.desired_encoder
                tuner.bitrate = tuner.desired_bitrate
                tuner.request_restart()

        # If any stage of this tuner's pipeline has exited, the stream is
        # broken; restart that pipeline only (the other adapter and the
        # web UI stay up, and the selected channel is kept).
        if tuner.procs and any(p.poll() is not None for p in tuner.procs):
            tuner.request_restart()

        if tuner.restart_requested.is_set() and time.time() >= tuner.restart_not_before:
            tuner.restart_requested.clear()
            tuner.restart_not_before = 0.0
            stop_pipeline(tuner)
            launch(tuner)

    now = time.time()
    if now - last_cleanup > 30:
        last_cleanup = now
        cleanup_old_files()
