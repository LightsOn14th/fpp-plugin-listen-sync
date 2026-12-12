"""
Live microphone capture for the Listen Sync daemon.

Reads the mixer's USB audio input with ffmpeg, measures the level of every
20 ms frame, and while someone is speaking encodes the audio to Opus with the
system libopus (through ctypes, so there is nothing extra to install) and
hands packets of frames to the daemon, which sends them to the relay.

The capture runs in its own thread and its own ffmpeg process. Nothing here
touches fppd or the show audio output; if capture fails, only the microphone
stops and the daemon restarts it.

Packet layout (little-endian), shared with src/shared/protocol.ts in the
relay repository:

    0   uint8    0x56 ('V')
    1   uint8    layout version (1)
    2   uint8    flags: 1 = first packet of a talk spurt, 2 = last packet
    3   uint8    frame count
    4   uint32   sequence number
    8   float64  relay time (ms) at which the first frame was captured
    16  uint16   frame duration in ms
    18  uint16   reserved (0)
    20  frames, each a uint16 length followed by one Opus packet
"""
import array
import collections
import ctypes
import ctypes.util
import logging
import math
import struct
import subprocess
import threading
import time

log = logging.getLogger('listen-sync')

SAMPLE_RATE = 48000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 2
FRAMES_PER_PACKET = 5

VOICE_MAGIC = 0x56
VOICE_VERSION = 1
FLAG_START = 1
FLAG_END = 2

OPUS_APPLICATION_VOIP = 2048
OPUS_SET_BITRATE = 4002
OPUS_RESET_STATE = 4028
OPUS_BITRATE = 32000
OPUS_MAX_PACKET = 1275

# Gate: open after this many frames in a row above the threshold, stay open
# this long after the last loud frame, and send this much audio from before
# the gate opened so the first syllable is not cut off.
OPEN_FRAMES = 2
HOLD_MS = 1500
PREROLL_MS = 300

# Re-anchor frame times when reads drift this far from the sample count.
ANCHOR_SLACK_MS = 200

DEFAULT_DEVICE = 'plughw:CARD=CODEC,DEV=0'
DEFAULT_THRESHOLD_DB = -50.0
DEFAULT_GAIN_DB = 10.0


def monotonic_ms():
    return time.monotonic_ns() / 1e6


def pack_voice_packet(flags, seq, at, frames, frame_ms=FRAME_MS):
    """Binary voice packet; see the module docstring for the layout."""
    parts = [struct.pack('<BBBBIdHH', VOICE_MAGIC, VOICE_VERSION, flags, len(frames), seq & 0xFFFFFFFF, at, frame_ms, 0)]

    for frame in frames:
        parts.append(struct.pack('<H', len(frame)))
        parts.append(frame)

    return b''.join(parts)


def frame_level_db(pcm):
    """RMS level of one frame of signed 16-bit samples, in dBFS."""
    samples = array.array('h')
    samples.frombytes(pcm)

    if not samples:
        return -120.0

    total = 0

    for sample in samples:
        total += sample * sample

    rms = math.sqrt(total / len(samples))

    return 20 * math.log10(rms / 32768) if rms > 0 else -120.0


class OpusEncoder:
    """Minimal libopus encoder (48 kHz mono, VOIP) through ctypes."""

    def __init__(self, bitrate=OPUS_BITRATE):
        name = ctypes.util.find_library('opus') or 'libopus.so.0'
        lib = ctypes.CDLL(name)

        lib.opus_encoder_create.restype = ctypes.c_void_p
        lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
        lib.opus_encode.restype = ctypes.c_int32
        lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int32]

        error = ctypes.c_int()
        encoder = lib.opus_encoder_create(SAMPLE_RATE, 1, OPUS_APPLICATION_VOIP, ctypes.byref(error))

        if error.value != 0 or not encoder:
            raise OSError('libopus could not create an encoder (error %d)' % error.value)

        self.lib = lib
        self.encoder = encoder
        self.out = (ctypes.c_ubyte * OPUS_MAX_PACKET)()
        self.ctl(OPUS_SET_BITRATE, bitrate)

    def ctl(self, request, *args):
        # opus_encoder_ctl is variadic; ctypes passes extra ints as C ints.
        result = self.lib.opus_encoder_ctl(ctypes.c_void_p(self.encoder), ctypes.c_int(request), *[ctypes.c_int(arg) for arg in args])

        if result != 0:
            raise OSError('opus_encoder_ctl(%d) failed (%d)' % (request, result))

    def reset(self):
        self.ctl(OPUS_RESET_STATE)

    def encode(self, pcm):
        length = self.lib.opus_encode(self.encoder, pcm, FRAME_SAMPLES, self.out, OPUS_MAX_PACKET)

        if length < 0:
            raise OSError('opus_encode failed (%d)' % length)

        return bytes(self.out[:length])

    def close(self):
        if self.encoder:
            self.lib.opus_encoder_destroy(self.encoder)
            self.encoder = None


class VoiceGate:
    """
    Decides which frames are speech.

    `push(pcm, level_db, local_ms)` returns a list of `(flags, first_local_ms,
    [pcm frames])` groups to encode and send: nothing while quiet, the
    pre-roll plus the current frame when speech starts, each frame while it
    continues, and an end marker after the hold time.
    """

    def __init__(self, threshold_db):
        self.threshold_db = threshold_db
        self.preroll = collections.deque(maxlen=max(1, PREROLL_MS // FRAME_MS))
        self.loud_streak = 0
        self.open = False
        self.quiet_ms = 0

    def push(self, pcm, level_db, local_ms):
        loud = level_db >= self.threshold_db

        if not self.open:
            self.preroll.append((local_ms, pcm))
            self.loud_streak = self.loud_streak + 1 if loud else 0

            if self.loud_streak < OPEN_FRAMES:
                return []

            self.open = True
            self.quiet_ms = 0
            frames = list(self.preroll)
            self.preroll.clear()

            return [(FLAG_START, frames[0][0], [frame for _, frame in frames])]

        self.quiet_ms = 0 if loud else self.quiet_ms + FRAME_MS

        if self.quiet_ms > HOLD_MS:
            self.open = False
            self.loud_streak = 0
            self.preroll.append((local_ms, pcm))

            return [(FLAG_END, local_ms, [])]

        return [(0, local_ms, [pcm])]


class MicCapture:
    """
    One capture session: an ffmpeg process feeding a reader thread.

    `on_packet(local_ms, flags, seq, opus_frames)` is called from the reader
    thread for every packet to send. `local_ms` is CLOCK_MONOTONIC in ms at
    the start of the first frame; the daemon converts it to relay time.
    """

    def __init__(self, device, threshold_db, gain_db, on_packet):
        self.device = device
        self.threshold_db = threshold_db
        self.gain_db = gain_db
        self.on_packet = on_packet
        self.process = None
        self.thread = None
        self.stopping = False
        self.lock = threading.Lock()
        self.state = 'starting'
        self.error = ''
        self.level_db = None
        self.peak_db = -120.0
        self.peak_at = 0.0
        self.live = False
        self.packets = 0
        self.seq = 0

    # -- control ------------------------------------------------------------------

    def start(self):
        self.thread = threading.Thread(target=self.run, name='listen-sync-mic', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping = True
        process = self.process

        if process and process.poll() is None:
            process.terminate()

            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()

        if self.thread:
            self.thread.join(timeout=5)

    def alive(self):
        return bool(self.thread and self.thread.is_alive())

    def snapshot(self):
        with self.lock:
            # Show the loudest frame of the last second, so the page shows
            # speech peaks rather than a flickering value.
            level = self.peak_db if monotonic_ms() - self.peak_at < 1000 else self.level_db

            return {
                'state': self.state,
                'error': self.error,
                'levelDb': None if level is None else round(level, 1),
                'live': self.live,
                'packets': self.packets,
            }

    # -- capture --------------------------------------------------------------------

    def command(self):
        filters = 'highpass=f=80,volume=%gdB,alimiter=limit=0.89:level=false' % self.gain_db

        return [
            'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error',
            '-fflags', 'nobuffer',
            '-f', 'alsa', '-channels', '2', '-sample_rate', str(SAMPLE_RATE), '-i', self.device,
            '-af', filters,
            '-ac', '1', '-ar', str(SAMPLE_RATE),
            '-f', 's16le', '-flush_packets', '1', 'pipe:1',
        ]

    def set_state(self, state, error=None):
        with self.lock:
            self.state = state

            if error is not None:
                self.error = error

    def run(self):
        encoder = None

        try:
            encoder = OpusEncoder()
            self.process = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            self.set_state('capturing', '')
            log.info('microphone capture started on %s', self.device)
            self.read_frames(encoder)
        except Exception as error:  # noqa: BLE001 - reported on the status page, restarted by the daemon
            self.set_state('error', str(error) or type(error).__name__)
            log.warning('microphone: %s', error)
        finally:
            if encoder:
                encoder.close()

            process = self.process

            if process:
                if process.poll() is None:
                    process.terminate()

                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()

                if not self.stopping and process.returncode not in (None, 0):
                    message = (process.stderr.read() or b'').decode('utf-8', errors='replace').strip().splitlines()
                    self.set_state('error', message[-1] if message else 'ffmpeg exited with status %s' % process.returncode)
                    log.warning('microphone capture stopped: %s', self.error)

            with self.lock:
                self.live = False

                if self.stopping:
                    self.state = 'off'

    def read_frames(self, encoder):
        stdout = self.process.stdout
        gate = VoiceGate(self.threshold_db)
        pending = []
        pending_at = 0.0
        anchor = None
        count = 0

        while not self.stopping:
            pcm = read_exactly(stdout, FRAME_BYTES)

            if pcm is None:
                raise OSError('microphone input ended')

            now = monotonic_ms()

            # Frame start times come from the sample count, re-anchored when
            # reads drift (ffmpeg delivers audio in bursts).
            if anchor is None or abs(now - (anchor + (count + 1) * FRAME_MS)) > ANCHOR_SLACK_MS:
                anchor = now - (count + 1) * FRAME_MS

            local_ms = anchor + count * FRAME_MS
            count += 1

            # The gain is applied in ffmpeg; report and gate on the input level.
            level = frame_level_db(pcm) - self.gain_db

            with self.lock:
                self.level_db = level

                if level > self.peak_db or now - self.peak_at > 1000:
                    self.peak_db = level
                    self.peak_at = now

            for flags, first_ms, frames in gate.push(pcm, level, local_ms):
                if flags & FLAG_START:
                    encoder.reset()
                    pending = []
                    pending_at = first_ms

                    with self.lock:
                        self.live = True

                if not pending:
                    pending_at = first_ms

                for frame in frames:
                    pending.append(encoder.encode(frame))

                if flags & FLAG_END:
                    self.emit(pending_at if pending else first_ms, FLAG_END, pending)
                    pending = []

                    with self.lock:
                        self.live = False
                elif len(pending) >= FRAMES_PER_PACKET or flags & FLAG_START:
                    self.emit(pending_at, flags & FLAG_START, pending)
                    pending = []

    def emit(self, local_ms, flags, frames):
        self.seq += 1

        with self.lock:
            self.packets += 1

        try:
            self.on_packet(local_ms, flags, self.seq, list(frames))
        except Exception as error:  # noqa: BLE001 - a full queue must not stop capture
            log.debug('voice packet dropped: %s', error)


def read_exactly(stream, size):
    data = b''

    while len(data) < size:
        chunk = stream.read(size - len(data))

        if not chunk:
            return None

        data += chunk

    return data
