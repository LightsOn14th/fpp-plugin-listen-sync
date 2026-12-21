"""
Announcements for the Listen Sync daemon.

`line-announcement.sh` (run by the admin Announcements tab and by playlists)
plays an mp3 straight to the show audio output, outside fppd, so listeners
never hear it through the song sync. While it plays, this module sends the
same file to listeners as voice packets: the path the live microphone uses,
so phones play it over the music with the music turned down, and nothing
changes on the relay or the listen page.

The script reports progress in `announcement-status.json`. A new `playing`
entry starts a stream (once the script's ffmpeg is running, so phones do not
start ahead of the speakers); any other state stops it.
"""
import json
import logging
import os
import subprocess
import threading
import time

import listen_sync_mic as mic

log = logging.getLogger('listen-sync')

MEDIA_DIR = os.environ.get('MEDIADIR', '/home/fpp/media')
MUSIC_DIR = os.path.join(MEDIA_DIR, 'music')
STATUS_FILE = os.path.join(MEDIA_DIR, 'tmp', 'announcement-status.json')

# Announcement speech gets more bits than the microphone.
BITRATE = 48000
PACKET_MS = mic.FRAMES_PER_PACKET * mic.FRAME_MS

# Start this long after the status appears even when the script's ffmpeg is
# not found, and join a running announcement part way when the daemon starts
# later than this.
PLAYER_WAIT_S = 3.0
JOIN_LATE_S = 10.0


def read_status():
    try:
        with open(STATUS_FILE, encoding='utf-8') as handle:
            status = json.load(handle)
    except (OSError, ValueError):
        return None

    return status if isinstance(status, dict) else None


def status_key(status):
    return '%s|%s|%s' % (status.get('file'), status.get('started'), status.get('request'))


def player_running(path):
    """Whether an ffmpeg process is decoding `path` (the script's player)."""
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue

        try:
            with open('/proc/%s/cmdline' % pid, 'rb') as handle:
                args = handle.read().split(b'\0')
        except OSError:
            continue

        if args and os.path.basename(args[0]) == b'ffmpeg' and path.encode() in args:
            return True

    return False


class AnnouncementStream:
    """
    Decode one file and send it as a single talk spurt, paced in real time.

    `on_packet(local_ms, flags, seq, opus_frames)` is the daemon's voice queue;
    `local_ms` is CLOCK_MONOTONIC in ms at the start of the packet's audio.
    """

    def __init__(self, path, skip_s, on_packet):
        self.path = path
        self.skip_s = max(0.0, skip_s)
        self.on_packet = on_packet
        self.stopping = threading.Event()
        self.thread = None
        self.seq = 0
        self.packets = 0
        self.error = ''

    def start(self):
        self.thread = threading.Thread(target=self.run, name='listen-sync-announce', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()

        if self.thread:
            self.thread.join(timeout=5)

    def alive(self):
        return bool(self.thread and self.thread.is_alive())

    def decode(self):
        command = [
            'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error',
            '-ss', '%.2f' % self.skip_s, '-i', self.path,
            '-af', 'alimiter=limit=0.89:level=false',
            '-ac', '1', '-ar', str(mic.SAMPLE_RATE), '-f', 's16le', 'pipe:1',
        ]
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False)

        if result.returncode != 0:
            message = result.stderr.decode('utf-8', errors='replace').strip().splitlines()

            raise OSError(message[-1] if message else 'ffmpeg exited with status %s' % result.returncode)

        return result.stdout

    def run(self):
        encoder = None
        started = False

        try:
            pcm = self.decode()
            encoder = mic.OpusEncoder(BITRATE)
            frames = [pcm[i:i + mic.FRAME_BYTES] for i in range(0, len(pcm), mic.FRAME_BYTES)]

            if frames and len(frames[-1]) < mic.FRAME_BYTES:
                frames[-1] = frames[-1] + b'\0' * (mic.FRAME_BYTES - len(frames[-1]))

            log.info('announcement: sending %s to listeners (%.0f s)', os.path.basename(self.path), len(frames) * mic.FRAME_MS / 1000)
            begin = mic.monotonic_ms()

            for index in range(0, len(frames), mic.FRAMES_PER_PACKET):
                packet_at = begin + index * mic.FRAME_MS

                # Like the microphone: a packet leaves once its audio has "happened".
                wait = (packet_at + PACKET_MS - mic.monotonic_ms()) / 1000

                if wait > 0 and self.stopping.wait(wait):
                    break

                if self.stopping.is_set():
                    break

                opus = [encoder.encode(frame) for frame in frames[index:index + mic.FRAMES_PER_PACKET]]
                self.emit(packet_at, mic.FLAG_START if not started else 0, opus)
                started = True
        except Exception as error:  # noqa: BLE001 - reported in the log; the show audio is not affected
            self.error = str(error) or type(error).__name__
            log.warning('announcement: %s', self.error)
        finally:
            if encoder:
                encoder.close()

            if started:
                self.emit(mic.monotonic_ms(), mic.FLAG_END, [])

    def emit(self, local_ms, flags, frames):
        self.seq += 1
        self.packets += 1

        try:
            self.on_packet(local_ms, flags, self.seq, frames)
        except Exception as error:  # noqa: BLE001
            log.debug('announcement packet dropped: %s', error)


class AnnouncementWatcher:
    """Follows the script's status file and runs a stream while it plays."""

    def __init__(self, on_packet):
        self.on_packet = on_packet
        self.stream = None
        self.key = None
        self.seen_at = 0.0
        self.waiting = None

    @property
    def active(self):
        return bool(self.stream and self.stream.alive())

    def snapshot(self):
        stream = self.stream

        return {
            'live': self.active,
            'file': os.path.basename(stream.path) if stream else '',
            'packets': stream.packets if stream else 0,
            'error': stream.error if stream else '',
        }

    def first_check(self):
        """At daemon start, remember the current entry so an old one is not replayed,
        but join one that is still playing."""
        status = read_status()

        if not status:
            return

        self.key = status_key(status)

        if status.get('state') == 'playing':
            elapsed = time.time() - float(status.get('started') or 0)

            if 0 <= elapsed < 15 * 60:
                self.begin(status, max(0.0, elapsed - 2))

    def check(self, enabled):
        status = read_status()

        if not enabled or not status:
            self.end()

            return

        key = status_key(status)

        if status.get('state') != 'playing':
            self.waiting = None
            self.key = key
            self.end()

            return

        if key != self.key:
            self.key = key
            self.end()
            self.waiting = status
            self.seen_at = time.monotonic()

        if self.waiting is not None:
            path = self.path(self.waiting)
            waited = time.monotonic() - self.seen_at

            if player_running(path) or waited >= PLAYER_WAIT_S:
                elapsed = time.time() - float(self.waiting.get('started') or 0)
                self.begin(self.waiting, max(0.0, elapsed - 2) if elapsed > JOIN_LATE_S else 0.0)
                self.waiting = None

    def path(self, status):
        name = str(status.get('file') or '')

        return name if os.path.isabs(name) else os.path.join(MUSIC_DIR, os.path.basename(name))

    def begin(self, status, skip_s):
        path = self.path(status)

        if not os.path.isfile(path):
            log.warning('announcement: %s not found', path)

            return

        self.end()
        self.stream = AnnouncementStream(path, skip_s, self.on_packet)
        self.stream.start()

    def end(self):
        stream = self.stream

        if stream and stream.alive():
            stream.stop()
            log.info('announcement: stopped %s', os.path.basename(stream.path))
