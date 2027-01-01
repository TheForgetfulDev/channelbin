"""Process/ffmpeg helpers - canonical home per CLAUDE.md's coding-standards table."""
import glob
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

from .config import resolve_ffmpeg_path
from .normalize import (DEINTERLACE_SOFTWARE, GPU_BT709_PIN, GPU_DECODE_OUTPUT_ARGS, MATRIX_BT601,
                        MATRIX_BT709, NormalizePlan, fit_filter, gpu_decode_filter,
                        gpu_decode_input_args, gpu_meet_filter)
from .toolchain import vaapi_device_args, vaapi_encode_args
from .url_utils import mask_creds_in_text

log = logging.getLogger(__name__)


def is_hls_url(url: str) -> bool:
    """True if url is an HLS playlist (path ends in .m3u8, ignoring any query string).

    HLS inputs must NOT get the raw-stream reconnect flags below: an HLS media-playlist
    GET returns EOF on every fetch (that's how the format works), so -reconnect_at_eof
    makes ffmpeg spin re-fetching the playlist forever instead of downloading segments -
    it falls behind the live edge and captures zero bytes (dev/docs/BUGS.md 2026-07-18). HLS
    resilience is instead handled by the demuxer's own segment retry plus the watchdog's
    stall-restart, so dropping the flags loses nothing."""
    return urlsplit(url).path.lower().endswith('.m3u8')


class HlsVariant(NamedTuple):
    """One quality of an HLS master playlist. `program` is its position in the playlist, which
    is the program number ffmpeg's HLS demuxer gives it (measured on 7.1, dev/changelog/1408)."""
    program: int
    offered: int
    label: Optional[str]


_HLS_RESOLUTION_RE = re.compile(r'RESOLUTION=(\d+)x(\d+)')
_HLS_BANDWIDTH_RE = re.compile(r'[:,]BANDWIDTH=(\d+)')

#: A playlist is a few lines; anything this long is not one.
_HLS_PLAYLIST_MAX_BYTES = 256 * 1024
_HLS_PLAYLIST_TIMEOUT_SECONDS = 5


def best_hls_variant(playlist_text: str) -> Optional[HlsVariant]:
    """The highest resolution a master playlist offers, then the highest bandwidth - the
    picture ffmpeg's default selection takes in a test capture, so a recording holds the
    format its channel's health check measured. None when `playlist_text` is a media playlist,
    which has no choice to make."""
    variants = [line for line in playlist_text.splitlines()
                if line.startswith('#EXT-X-STREAM-INF:')]
    if not variants:
        return None

    def rank(index):
        size = _HLS_RESOLUTION_RE.search(variants[index])
        rate = _HLS_BANDWIDTH_RE.search(variants[index])
        return (int(size.group(1)) * int(size.group(2)) if size else 0,
                int(rate.group(1)) if rate else 0)

    best = max(range(len(variants)), key=rank)
    size = _HLS_RESOLUTION_RE.search(variants[best])
    return HlsVariant(best, len(variants), f'{size.group(1)}x{size.group(2)}' if size else None)


def pick_hls_variant(cfg: dict, url: str) -> Optional[HlsVariant]:
    """Read `url` once and choose its best quality; None for a media playlist, which has no
    choice to make. A read that failed answers program 0 with `offered` 0: one picture either
    way, and ffmpeg's own open is what decides whether the channel is up.

    Only for a stream with no provider login in its URL: this is a connection of its own, and
    on a single-seat login it could cost the capture it is choosing for (dev/changelog/1408).
    The caller is launching a capture, so the read has one deadline for the whole of it. A
    socket timeout alone does not bound a server trickling bytes, which is why it runs on a
    thread that is left to its own timeout rather than waited for."""
    import requests
    headers = {'User-Agent': cfg.get('http', {}).get('user_agent', 'ChannelBin')}
    answer = {}

    def _read():
        try:
            with requests.get(url, headers=headers, stream=True,
                              timeout=_HLS_PLAYLIST_TIMEOUT_SECONDS) as resp:
                resp.raise_for_status()
                answer['body'] = next(resp.iter_content(_HLS_PLAYLIST_MAX_BYTES), b'')
        except requests.RequestException as exc:
            answer['error'] = mask_creds_in_text(str(exc))

    reader = threading.Thread(target=_read, name='hls-playlist-read', daemon=True)
    reader.start()
    reader.join(_HLS_PLAYLIST_TIMEOUT_SECONDS)
    if 'body' not in answer:
        log.warning('Could not read the HLS playlist to choose a quality, so the first one '
                    'listed will be recorded: %s', answer.get('error', 'no answer in time'))
        return HlsVariant(0, 0, None)
    return best_hls_variant(answer['body'].decode('utf-8', 'replace'))


#: On every command that copies a provider's audio into MPEG-TS: drop an audio packet under two
#: bytes, which no codec has. When a connection is cut part-way through an audio frame, ffmpeg's
#: parser fills the frame up from the bytes its own reconnect brings, and when those hold a frame
#: marker one byte past the end of it, that byte comes out as a packet of its own. The MPEG-TS
#: muxer refuses it ("AAC packet too short") and the whole ffmpeg exits, so a reconnect that
#: should have repaired the capture ended it. Measured on 7.1 at every packet a test loop can be
#: cut at: 4 of 6,403 ended ffmpeg, none with this, and a copy of AAC, MP2, MP3, AC3, E-AC3 or
#: Opus is byte for byte the same with it or without. `-fflags +discardcorrupt` also prevents it
#: but throws away every damaged video frame as well (dev/changelog/2324).
AUDIO_COPY_ARGS = ('-bsf:a', r'noise=drop=lt(size\,2)')


def build_capture_cmd(cfg: dict, url: str, output_path: str, duration_seconds: int = 0,
                      *, pace_realtime: bool = True, keep_video_track: bool = False,
                      hls_program: int = 0) -> list:
    """ffmpeg "connect + stream-copy to file" command, shared by the recorder,
    channel tester, and manual URL test. Every http(s) input is identified with
    http.user_agent; continuous ones also get reconnect flags so all three behave the
    same on briefly-dropping streams, while HLS (.m3u8) inputs are excluded from those
    (see is_hls_url). duration_seconds > 0 adds -t (segment duration for recordings,
    capture length for tests).

    pace_realtime controls -re and defaults to True because that is the safe value -
    it is what every caller received before dev/changelog/437, so a caller that has
    not reasoned about pacing keeps today's behavior. Read the comment at the flag
    before changing what a call site passes.

    keep_video_track maps every video and audio stream explicitly, so a video track the
    stream declares is kept even when no video arrives at connect. Under ffmpeg's default
    selection such a track has no codec parameters and is dropped, which measured two ways
    on 7.1 (dev/changelog/1210): the segment stays audio-only even after the video comes
    back 40s later, and the concat demuxer, which matches streams by position, then writes
    that segment's audio into the joined file's video track. A recording passes it; a test
    capture does not, because there an audio-only output is how a missing picture is
    reported. Skipped when extra_output_args carries its own -map, since ffmpeg adds maps
    together rather than letting the last one win.

    An HLS input maps one program, `hls_program` from pick_hls_variant(): against a master
    playlist `0:v?` takes every quality it offers, which fetched them all and wrote a segment
    holding every picture. Every HLS input has a program 0, a media playlist included
    (measured on 7.1, dev/changelog/1408)."""
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path'])]
    cmd += input_args(cfg, url, pace_realtime=pace_realtime)
    if duration_seconds and duration_seconds > 0:
        cmd += ['-t', str(duration_seconds)]
    extra_output = cfg['ffmpeg'].get('extra_output_args', [])
    if keep_video_track and '-map' not in extra_output:
        source = f'0:p:{hls_program}:' if is_hls_url(url) else '0:'
        cmd += ['-map', f'{source}v?', '-map', f'{source}a?']
    # Before the user's own output arguments: ffmpeg takes the last -bsf:a, so theirs wins.
    cmd += AUDIO_COPY_ARGS
    cmd += extra_output
    cmd += ['-c', 'copy', '-y', output_path]
    return cmd


def build_preview_cmd(cfg: dict, url: str, out_dir: str, *, segment_seconds: int = 2,
                      list_size: int = 6, transcode_audio: bool = False,
                      pace_realtime: bool = False, reencode_device: Optional[str] = None,
                      gpu_decode: bool = False, deinterlace: bool = False,
                      start_number: int = 0) -> list:
    """ffmpeg "connect + stream-copy to a rolling HLS window" command for the live channel
    preview (app/preview.py). The input half is input_args(), the SAME connect behavior
    every capture gets, so a provider sees a preview exactly as it sees a recording.

    The output is a stream copy unless the viewer asked for a re-encode. Re-encoding video on
    the CPU measured 347% of the dev box's 400% CPU at 1080p60 and fell behind real time, and a
    diagnostic must never be able to starve the capture it sits beside (dev/changelog/1018), so
    a copy is what every preview starts as. Audio is re-encoded when the caller knows the
    browser cannot decode it (AC3/EAC3/MP2): stereo AAC, ~5% of one core measured. One video
    and one audio stream, each optional (`?`), so an audio-only channel - an Icecast radio
    mount - previews as sound alone instead of failing on the missing video; subtitle and data
    tracks are dropped because a teletext PID copied into a segment is something hls.js chokes
    on and nobody can see.

    `reencode_device` (a VA-API render node) re-encodes instead, for a stream the browser could
    not decode as copied - REENCODE_HEIGHT H.264 encoded on the GPU (reencode_args()). Only
    app/preview.py decides it may be passed, after the device's trial encode has passed and
    while no conversion holds the GPU. `gpu_decode` and `deinterlace` shape that re-encode
    (reencode_args()); `start_number` continues a window another ffmpeg began
    (_hls_window_args()). All three mean nothing without a device.

    delete_segments keeps the window bounded on disk, omit_endlist keeps the playlist live,
    independent_segments lets the player start at any segment. hls_delete_threshold keeps
    three segments that have already dropped out of the playlist on disk a little longer:
    a provider that bursts its backlog on connect advances the window several segments
    between the player's playlist fetch and its first segment request, and the browser
    verification saw exactly that 404 once (dev/changelog/1018). About 10 MB at 1080p all
    told. Segment length is bounded below by the source's keyframe interval under a copy,
    so a provider with a 5 s GOP produces 5 s segments whatever segment_seconds says; a
    re-encode places its own keyframes and cuts at segment_seconds."""
    gpu_decode = bool(reencode_device and gpu_decode)
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path'])] + gpu_decode_log_args(gpu_decode)
    if reencode_device:
        cmd += reencode_input_args(reencode_device, gpu_decode=gpu_decode)
    cmd += input_args(cfg, url, pace_realtime=pace_realtime)
    cmd += _hls_window_args(out_dir, segment_seconds=segment_seconds, list_size=list_size,
                            transcode_audio=transcode_audio, live=True,
                            reencode=bool(reencode_device), gpu_decode=gpu_decode,
                            deinterlace=deinterlace, start_number=start_number)
    return cmd


#: The picture a re-encoded preview or playback is fitted to, 16:9 and padded
#: (normalize.fit_filter). One fixed size because the GPU's frame pool is sized once, at the
#: first frame: a stream that changes size part-way kills any other shape (dev/changelog/1183).
REENCODE_WIDTH = 1920
REENCODE_HEIGHT = 1080
#: h264_vaapi's constant quantizer for a re-encoded preview: a little finer than a
#: conversion's default (26), since this one is watched to judge the picture.
REENCODE_QP = 24


def reencode_keyframes(seconds: int) -> str:
    """-force_key_frames for a re-encode: a keyframe every `seconds`, so every segment the window
    cuts starts on its one keyframe - the conversion's rule. Measured on 7.1 to hold for a file
    session started past zero with -copyts too: from 20 s into a 60 fps file, three 2 s
    segments of 120 frames, each with one keyframe, at 20, 22 and 24 s (dev/changelog/1461)."""
    return f'expr:gte(t,n_forced*{max(int(seconds), 1)})'


def gpu_decode_log_args(gpu_decode: bool) -> list:
    """Right after the ffmpeg path: a command decoding on the GPU writes each stderr line's
    level (STDERR_LEVEL_ARGS), because only its error lines can say a death was the GPU's -
    the banner names the device on every run, successful ones included (dev/changelog/1196).
    read_stderr_tail() takes the tags off again for what a person reads."""
    return list(STDERR_LEVEL_ARGS) if gpu_decode else []


def reencode_input_args(device: str, gpu_decode: bool = False) -> list:
    """Before -i. Decoding on the GPU: normalize.gpu_decode_input_args(), and the graph is
    left free to rebuild at a size change, which is what keeps the GPU fit right
    (dev/changelog/1687). Decoding on the CPU: open the device for the upload filter and the
    encoder, and keep the video filter graph built once - with the fixed-size fit before the
    upload, the shape measured to survive a stream that changes size part-way
    (dev/changelog/1183)."""
    if gpu_decode:
        return gpu_decode_input_args(device)
    return vaapi_device_args(device) + ['-reinit_filter:v', '0']


def reencode_args(segment_seconds: int = 2, gpu_decode: bool = False,
                  deinterlace: bool = False) -> list:
    """The video half of a re-encoded preview or playback (dev/changelog/1461), encoded with
    h264_vaapi at REENCODE_WIDTH x REENCODE_HEIGHT.

    Decoded on the GPU first (`gpu_decode`): normalize.gpu_decode_filter(), the conversion's
    own chain, fits on the device, with -noautoscale (normalize.GPU_DECODE_OUTPUT_ARGS) so a
    size change rebuilds the graph instead of killing it. Measured in the GPU lab: 44107's
    field-coded 1080i stream, the one GPU decoding once died 8 s into, played 40 s through five
    loop seams at 2.7% of one core against 27% decoding on the CPU (dev/changelog/1687). It is
    deinterlaced on the GPU only when the source is known to be interlaced (`deinterlace`):
    deinterlace_vaapi at field rate doubles every frame of a progressive source, so an unknown
    one is left as it is. app/preview.py restarts a session that dies decoding on the GPU once,
    on the CPU chain below, and says so.

    Decoded on the CPU: fitted (field by field where a frame is interlaced), deinterlaced
    where a frame is interlaced, uploaded. Fitted BEFORE deinterlacing: bwdif cannot take a
    frame of a new size under -reinit_filter:v 0 ("Failed to reallocate frame", ffmpeg exits
    255 - measured on a 720p stretch turning 1080p), while the per-frame fit hands it one
    fixed size throughout. `deinterlace` does not apply: bwdif's deint=interlaced already
    judges each frame.

    A conversion encoding beside either on the same GPU kept its speed (244 fps alone, 271
    beside, dev/changelog/1461). No tone mapping: a live source's HDR is not known before it
    plays, so an HDR picture plays as 8-bit with flat colors."""
    if gpu_decode:
        vf = gpu_decode_filter(NormalizePlan(width=REENCODE_WIDTH, height=REENCODE_HEIGHT,
                                             deinterlace=bool(deinterlace)), hevc=False)
        extra = list(GPU_DECODE_OUTPUT_ARGS)
    else:
        fit = fit_filter(REENCODE_WIDTH, REENCODE_HEIGHT, interlaced_aware=True)
        vf = f'{fit},{DEINTERLACE_SOFTWARE},format=nv12,hwupload'
        extra = []
    # passthrough: the deinterlacer declares the field rate whether or not a frame was
    # interlaced, and the HLS muxer's default constant rate then duplicated every frame of a
    # progressive 59.94 source to make 120 (measured, dev/changelog/1461).
    return (['-vf', vf] + vaapi_encode_args('h264', REENCODE_QP) + extra
            + ['-fps_mode:v', 'passthrough',
               '-force_key_frames', reencode_keyframes(segment_seconds)])


#: Where ffmpeg's MPEG-TS muxer puts the first timestamp of what it writes: twice its 0.7 s mux
#: delay. Measured with ffmpeg 7.1 on the relay's stream copy, a looped clip and an encode.
MPEGTS_FIRST_TS_SECONDS = 1.4
#: The gap left between the latest timestamp one source sent and the next source's first. A
#: source's sound runs on past the last timestamp read (one packet holds several frames of it,
#: 0.16 s at 128 kbit/s measured), and a short step forward is one every player takes as a
#: break in the stream; sound that overlaps is played late.
RESUME_GAP_SECONDS = 0.5
_PTS_WRAP = 1 << 33
_TS_PACKET = 188
#: The longest step between two timestamps in a row that OutputClock counts as program that
#: arrived. Pictures and sound come many times a second, so a longer one is the stream's clock
#: moving (a provider resetting it, ffmpeg closing a gap at a reconnect), not minutes of program.
FLOW_STEP_MAX_SECONDS = 2.0
#: How far a timestamp may fall behind the highest and still be the same stretch: sound and
#: pictures are interleaved up to a few seconds apart. Further back is the clock moving too.
FLOW_BACK_MAX_SECONDS = 10.0
#: One MPEG-TS packet, for a caller that cuts a stream on packet edges.
TS_PACKET = _TS_PACKET


def resume_ts_args(resume_at: float) -> list:
    """The output options that make an ffmpeg writing MPEG-TS start its timestamps at
    `resume_at` seconds in place of its own 1.4, for a source that takes over a response
    another source was filling (OutputClock.resume_at()). Nothing for 0: a play's first source.

    -output_ts_offset is added in the muxer to every PTS, DTS and PCR, so the stream is the same
    one moved along; the `time=` on ffmpeg's progress line does not move (measured), which is
    what the delivery checks read."""
    if resume_at <= 0:
        return []
    return ['-output_ts_offset', f'{resume_at - MPEGTS_FIRST_TS_SECONDS:.3f}']


class OutputClock:
    """The latest timestamp in the MPEG-TS a play has been sent, read from the bytes as they
    pass, so the source that takes over (a move, a failover, a waiting screen, the game after it)
    can carry on from there (dev/changelog/2298).

    Each ffmpeg starts its own output at 1.4 s. Sent as they are, a second source's timestamps
    are behind the first's, and a player that reads the stream as one timeline has no use for
    them: Media3 on the onn played out what it held of the old channel, froze, and gave up after
    10 seconds, on every move (dev/changelog/2297).

    feed() takes ffmpeg's stdout in whatever pieces the pipe gives and looks only at packets
    that start a PES packet (about a hundred a second); a source's bytes are 188-byte packets
    from its first one, so the only state between pieces is the part of a packet left over.
    Bytes that are not MPEG-TS stop the reading for that source and change nothing else: the
    next source then starts at its own 1.4, as every source did before this.

    Timestamps are 33 bits and wrap every 26.5 hours; `end` is unwrapped seconds, and a value
    is read as the one nearest the last.

    One source feeds at a time, named to new_source() and feed() by any object that is its own
    (the relay passes the ffmpeg). Bytes from any other are ignored: a reader that outlived the
    wait for it at a swap cannot put its packets among the next source's."""

    def __init__(self):
        self.end = 0.0
        self._lock = threading.Lock()
        self._source = None
        self._carry = b''
        self._lost = False
        self._seen = False
        self._near = 0.0
        # Where the clock stood when the source feeding now took over, and that source's own
        # first and latest timestamps (source_seconds(), rewind()).
        self._base = 0.0
        self._first = None
        self._last = None
        # The timestamp feed() counts the next step of program from.
        self._flow_at = None

    def new_source(self, source) -> None:
        """The next bytes are `source`'s: packets start again at its first byte."""
        with self._lock:
            self._source = source
            self._carry = b''
            self._lost = False
            self._seen = False
            self._near = self.end
            self._base = self.end
            self._first = self._last = self._flow_at = None

    def source_seconds(self) -> Optional[float]:
        """How much program the source feeding now has sent, by its own timestamps; None
        before its first one or when its bytes could not be read."""
        with self._lock:
            if self._first is None or self._last is None:
                return None
            return max(0.0, self._last - self._first)

    def rewind(self, to: Optional[float] = None) -> None:
        """The source feeding now was dropped and not all of it was sent on: the clock goes
        back to `to`, the latest timestamp that did go out, or to where it stood before this
        source when none of it did. Nothing more is read from that source. Without this the
        next source would start after timestamps no player was ever sent: ten minutes ahead,
        after the provider's offline clip."""
        with self._lock:
            self.end = self._base if to is None else max(self._base, min(to, self.end))
            self._near = self.end
            self._lost = True
            self._carry = b''

    def start_at(self, end: float) -> None:
        """Start a clock that has read nothing where another one stands: a shared connection's,
        so its ffmpeg carries on from what the play opening it was last sent."""
        with self._lock:
            self.end = self._near = self._base = max(0.0, float(end))

    def note(self, at: Optional[float], source) -> None:
        """`source`'s stream has reached timestamp `at`, read by somebody else's clock: a play
        on a shared connection is handed the connection's reading in place of the bytes, moved
        to the play's own timeline. Ignored from any other source, as feed() is."""
        if at is None:
            return
        with self._lock:
            if source is not self._source or self._lost:
                return
            if self._first is None:
                self._first = at
            if self._last is None or at > self._last:
                self._last = at
            self.end = self._near = at

    def resume_at(self) -> float:
        """Where the next source's timestamps should start, 0 when nothing has been sent."""
        return self.end + RESUME_GAP_SECONDS if self.end > 0 else 0.0

    def feed(self, chunk: bytes, source) -> float:
        """Read `chunk`. Returns the seconds of program it brought: the small steps between its
        timestamps added up, so one jump in them, however far, adds nothing (ArrivalMeter)."""
        with self._lock:
            if source is self._source and not self._lost:
                return self._read(chunk)
        return 0.0

    def _flow(self, seconds: float) -> float:
        step = seconds - self._flow_at if self._flow_at is not None else None
        if step is None or step > FLOW_STEP_MAX_SECONDS or step < -FLOW_BACK_MAX_SECONDS:
            self._flow_at = seconds
            return 0.0
        if step <= 0:
            return 0.0
        self._flow_at = seconds
        return step

    def _read(self, chunk: bytes) -> float:
        flow = 0.0
        data = self._carry + chunk if self._carry else chunk
        whole = len(data) - len(data) % _TS_PACKET
        latest = earliest = None
        for at in range(0, whole, _TS_PACKET):
            if not data[at + 1] & 0x40:
                continue
            if data[at] != 0x47:
                self._lost = True
                self._carry = b''
                return flow
            pts = _pes_pts(data, at)
            if pts is None:
                continue
            seconds = self._unwrapped(pts)
            flow += self._flow(seconds)
            if latest is None or seconds > latest:
                latest = seconds
            if earliest is None or seconds < earliest:
                earliest = seconds
        self._carry = data[whole:]
        if latest is None:
            return flow
        if self._first is None:
            self._first = earliest
        if self._last is None or latest > self._last:
            self._last = latest
        # A source's own latest, never the play's highest: a source started without the offset
        # (nothing should be) moves the clock back with it, and the one after carries on from
        # what was really sent last. Past 13 hours of play such a source reads as a wrap ahead
        # in place of back; the next step is forward either way.
        if not self._seen or latest > self.end:
            self.end = latest
        self._seen = True
        self._near = self.end
        return flow

    def _unwrapped(self, pts: int) -> float:
        turns = round((self._near * 90000 - pts) / _PTS_WRAP)
        return (pts + turns * _PTS_WRAP) / 90000


def _put_pts(buf: bytearray, at: int, ticks: int) -> None:
    """Add `ticks` (90 kHz) to the 33-bit timestamp in the five bytes at `at`, keeping its marker
    and prefix bits."""
    b = buf[at:at + 5]
    value = ((b[0] & 0x0E) << 29) | (b[1] << 22) | ((b[2] & 0xFE) << 14) | (b[3] << 7) | (b[4] >> 1)
    value = (value + ticks) % _PTS_WRAP
    buf[at] = (b[0] & 0xF1) | ((value >> 29) & 0x0E)
    buf[at + 1] = (value >> 22) & 0xFF
    buf[at + 2] = (b[2] & 0x01) | ((value >> 14) & 0xFE)
    buf[at + 3] = (value >> 7) & 0xFF
    buf[at + 4] = (b[4] & 0x01) | ((value << 1) & 0xFE)


def shift_timestamps(chunk: bytes, seconds: float) -> bytes:
    """`chunk`, whole 188-byte MPEG-TS packets, with `seconds` added to every PCR, PTS and DTS:
    what ffmpeg's -output_ts_offset does in the muxer (resume_ts_args()), done to bytes already
    muxed, for a play that joins a shared connection in the middle of its own response
    (dev/docs/DESIGN-shared-connection.md 5). Bytes that are not whole packets come back as they
    were: a stream that cannot be read is sent on untouched, never held."""
    ticks = int(round(seconds * 90000))
    if not ticks or len(chunk) % _TS_PACKET:
        return chunk
    buf = bytearray(chunk)
    for at in range(0, len(buf), _TS_PACKET):
        if buf[at] != 0x47:
            return chunk
        control = buf[at + 3] & 0x30
        start = at + 4
        if control & 0x20:
            length = buf[at + 4]
            if length >= 7 and buf[at + 5] & 0x10:
                # The clock reference: a 33-bit base at 90 kHz, six reserved bits, a 9-bit
                # extension that does not move.
                p = at + 6
                base = (buf[p] << 25) | (buf[p + 1] << 17) | (buf[p + 2] << 9) | (buf[p + 3] << 1) | (buf[p + 4] >> 7)
                base = (base + ticks) % _PTS_WRAP
                buf[p] = (base >> 25) & 0xFF
                buf[p + 1] = (base >> 17) & 0xFF
                buf[p + 2] = (base >> 9) & 0xFF
                buf[p + 3] = (base >> 1) & 0xFF
                buf[p + 4] = ((base & 1) << 7) | (buf[p + 4] & 0x7F)
            start += 1 + length
        if not buf[at + 1] & 0x40 or not control & 0x10 or start + 14 > at + _TS_PACKET:
            continue
        if buf[start] or buf[start + 1] or buf[start + 2] != 1:
            continue
        flags = buf[start + 7]
        if flags & 0x80:
            _put_pts(buf, start + 9, ticks)
            if flags & 0x40 and start + 19 <= at + _TS_PACKET:
                _put_pts(buf, start + 14, ticks)
    return bytes(buf)


def first_timestamp(data: bytes) -> Optional[float]:
    """The first PTS in `data`, seconds, or None when it holds none: `data` is MPEG-TS from a
    packet edge. What a reader starting a recording's next segment file needs to carry the
    stream's timestamps on from the segment before (output_feed's rider,
    dev/docs/DESIGN-shared-connection.md 8)."""
    for at in range(0, len(data) - len(data) % _TS_PACKET, _TS_PACKET):
        if data[at] != 0x47:
            return None
        if data[at + 1] & 0x40:
            pts = _pes_pts(data, at)
            if pts is not None:
                return pts / 90000
    return None


def ts_join_points(data: bytes) -> tuple:
    """(offsets of the packets that carry the program table, offsets of the packets a video
    keyframe starts in) in `data`, whole 188-byte MPEG-TS packets as ffmpeg's muxer writes them:
    where a player joining a stream that is already running can start
    (dev/docs/DESIGN-shared-connection.md 5). A keyframe's first packet starts a PES packet and
    carries both the random-access flag and a clock reference; on a stream with no video the
    sound's packets do, and any of them is as good a place. ((), ()) for bytes that are not
    whole packets."""
    if len(data) % _TS_PACKET:
        return (), ()
    tables, keys = [], []
    for at in range(0, len(data), _TS_PACKET):
        if not data[at + 1] & 0x40:
            continue
        if data[at] != 0x47:
            return (), ()
        if not (data[at + 1] & 0x1F) and not data[at + 2]:
            tables.append(at)
        elif data[at + 3] & 0x20 and data[at + 4] and data[at + 5] & 0x50 == 0x50:
            keys.append(at)
    return tuple(tables), tuple(keys)


def _pes_pts(data: bytes, at: int) -> Optional[int]:
    """The 33-bit PTS of the PES packet starting in the transport packet at `at`, or None when
    its payload is something else (a table) or carries no PTS."""
    control = data[at + 3] & 0x30
    start = at + 4
    if control & 0x20:
        start += 1 + data[at + 4]
    if not control & 0x10 or start + 14 > at + _TS_PACKET:
        return None
    if data[start] or data[start + 1] or data[start + 2] != 1 or not data[start + 7] & 0x80:
        return None
    b = data[start + 9:start + 14]
    return ((b[0] & 0x0E) << 29) | (b[1] << 22) | ((b[2] & 0xFE) << 14) | (b[3] << 7) | (b[4] >> 1)


def ts_jump_seconds(data: bytes, before: float, at: float, longest: float) -> float:
    """How many of the seconds between `before` and `at`, the stream's timestamps ahead of `data`
    (whole transport packets) and after it (OutputClock.end), are holes over `longest` that no
    picture or sound in it fills: a jump in the timestamps, not a chunk that holds that much."""
    seen = []
    for packet in range(0, len(data) - _TS_PACKET + 1, _TS_PACKET):
        if data[packet] == 0x47 and data[packet + 1] & 0x40:
            pts = _pes_pts(data, packet)
            if pts is not None:
                seen.append((pts + round((at * 90000 - pts) / _PTS_WRAP) * _PTS_WRAP) / 90000)
    stops = [before, *sorted(s for s in seen if before < s < at), at]
    return sum(b - a for a, b in zip(stops, stops[1:]) if b - a > longest)


def build_relay_cmd(cfg: dict, url: str, *, pace_realtime: bool = False,
                    resume_at: float = 0.0) -> list:
    """ffmpeg "connect + stream-copy to MPEG-TS on stdout" command for the output feed's
    relay (app/output_feed.py, dev/docs/DESIGN-output-feed.md section 4.1). The input half is
    input_args(), the same connect behavior every capture and preview gets, so a provider
    sees an IPTV player exactly as it sees a recording.

    The output is a stream copy for the reason build_preview_cmd's is: a re-encode measured
    347% of this box's CPU, and a viewer must never be able to starve the capture it sits
    beside. Video and audio are copied as they are - the IPTV player decodes whatever the provider
    sends, unlike a browser - and subtitle and data tracks are dropped so a teletext PID
    cannot upset the IPTV player's demuxer. One continuous TS on pipe:1 gives one shape for every
    provider (an HLS source and a TS source both come out as TS), which is what an Xtream
    client expects from `/live/<u>/<p>/<id>.ts` anyway. The caller's reader thread is the
    one drain of that pipe (CLAUDE.md, subprocess discipline).

    `resume_at` is where its timestamps start when it takes over a play another source was
    sending (resume_ts_args())."""
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path'])]
    cmd += input_args(cfg, url, pace_realtime=pace_realtime)
    cmd += ['-map', '0:v:0?', '-map', '0:a:0?', '-sn', '-dn', '-c', 'copy']
    cmd += AUDIO_COPY_ARGS
    cmd += resume_ts_args(resume_at)
    cmd += ['-f', 'mpegts', 'pipe:1']
    return cmd


def build_screen_clip_cmd(cfg: dict, pictures: list, graph: str, frames: int, fps: int,
                          output_path: str) -> list:
    """ffmpeg command that makes a sports channel's waiting-screen clip (app/sports_screen.py,
    dev/changelog/1533) from its still layers: `pictures` in the input order `graph` (a
    filter_complex ending in [v]) reads them, `frames` frames long, H.264 and a silent AAC track
    in MPEG-TS. Made once and then looped with -c copy, so every flag here is about the loop:

    - No B-frames: with them, -stream_loop dropped a frame at every seam, measured. Without
      them a seam is one frame plus the AAC encoder's 21 ms of priming, video DTS monotonic and
      the audio continuous across it.
    - The audio is exactly the video's length (`frames` is a whole number of
      sports_screen_draw.LOOP_UNIT), so neither track runs out first.
    - A keyframe every second, so an IPTV player tuning in starts within one.
    veryfast: 9.5 s for a 30 s clip on this box, against 4.7 s for ultrafast at three times the
    size (17.7 MB, 4.7 Mbit/s)."""
    seconds = frames / fps
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-nostdin', '-y']
    for path in pictures:
        cmd += ['-i', path]
    cmd += ['-f', 'lavfi', '-t', f'{seconds:.6f}', '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000',
            '-filter_complex', graph, '-map', '[v]', '-map', f'{len(pictures)}:a',
            '-frames:v', str(frames), '-r', str(fps),
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-bf', '0', '-pix_fmt', 'yuv420p',
            '-g', str(fps), '-keyint_min', str(fps), '-sc_threshold', '0',
            '-c:a', 'aac', '-b:a', '64k', '-f', 'mpegts', output_path]
    return cmd


#: How much of a waiting-screen clip build_screen_play_cmd sends at once before pacing to real
#: time, so an IPTV player fills its buffer and starts without waiting that long.
SCREEN_PLAY_BURST_SECONDS = 3


def build_screen_play_cmd(cfg: dict, clip_path: str, resume_at: float = 0.0) -> list:
    """ffmpeg command that plays a sports channel's waiting-screen clip to an IPTV player: the
    clip looped forever and stream-copied to MPEG-TS on stdout, the output feed relay's shape
    (build_relay_cmd) with a file for its input (app/output_feed.py, dev/changelog/1534).

    Paced to real time, which is not optional: unpaced, ffmpeg pushes the loop as fast as the
    pipe takes it and the relay's ring overflows. -readrate 1 with a short initial burst is -re
    with the player's first seconds sent at once. Measured on this box with ffmpeg 7.1 over 75 s
    and two seams: the bytes grow at the clip's own rate past each seam, video DTS stays
    monotonic (a 54.7 ms step at a seam, as the clip was made) and the audio is continuous;
    about 1% of one core.

    `resume_at` is where its timestamps start when it takes over from a channel or another clip
    (resume_ts_args())."""
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-nostdin', '-loglevel', 'error',
           '-readrate', '1', '-readrate_initial_burst', str(SCREEN_PLAY_BURST_SECONDS),
           '-stream_loop', '-1', '-i', f'file:{clip_path}']
    cmd += ['-map', '0:v:0?', '-map', '0:a:0?', '-sn', '-dn', '-c', 'copy']
    cmd += resume_ts_args(resume_at)
    cmd += ['-f', 'mpegts', 'pipe:1']
    return cmd


#: How much of a recording's file build_file_playback_cmd reads ahead before pacing to real
#: time, so the player has a buffer at once instead of waiting a segment per segment.
FILE_PLAYBACK_BURST_SECONDS = 10


#: Live, how many packets after each keyframe the commercial detector's ffmpeg decodes
#: (build_ad_check_cmds()). A decoder holds back 16 pictures at the most.
AD_CHECK_PACKETS_AFTER = 18


def build_ad_check_cmds(cfg: dict, path: str = None) -> tuple:
    """The two ffmpeg commands app/commercials/worker.py reads a stream with: a live channel's
    MPEG-TS on stdin, or the file `path`.

    The first reads the whole stream: each keyframe as a small JPEG on stdout, the time of each on
    the pipe `{times}`, and the sound as 16 kHz stereo on the pipe `{sound}`, both counted from the
    stream's start. The worker puts its own pipes' numbers in. Only keyframes are read, which is
    what makes a live channel cost under a tenth of a core. The JPEG's size and quality are what
    the models were trained on (dev/tools/ad_bench.py), so changing either means training again.

    Live, the few packets after each keyframe are decoded too, and their pictures dropped. A decoder
    gives a picture out only once as many more have come as the stream may put out of order, and with
    keyframes alone each of those is a whole keyframe away. With one every 2 s a picture came about
    4 s late, and the JPEG one keyframe later again, since an encoder with several threads holds each
    picture for the next: so one thread. The JPEGs are the same to the byte (dev/changelog/2489). A
    file has no one waiting, so there it stays keyframes alone.

    The second decodes every frame of a short stretch of the file, `{frames}` at 30 a second from
    `{start}`, tiny and gray, to find the exact join at the edge of a break. Its frames are counted
    on the file's own clock: after a plain seek the first one out of a .ts, whose clock does not
    start at 0, was 1.4 s from the place asked for (dev/changelog/2475)."""
    ffmpeg = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-nostdin', '-loglevel', 'error']
    # Live, a jump in the timestamps is closed (build_pip_small_decoder_cmd() says why); a joined
    # file's timeline is already the one its breaks are counted in.
    source = ['-i', path] if path else ['-dts_delta_threshold', '1', '-f', 'mpegts', '-i', 'pipe:0']
    if path:
        keyframes, only = ['-skip_frame', 'nokey'], ''
    else:
        # Register 0 counts the packets since the last keyframe.
        keyframes = ['-bsf:v', f"noise=drop='if(key,0*st(0,0),gt(st(0,ld(0)+1),{AD_CHECK_PACKETS_AFTER}))'"]
        only = 'select=key,'
    decode = ffmpeg + ['-threads', '1'] + keyframes + source + [
        '-map', '0:v:0', '-vf',
        f'{only}metadata=mode=add:key=keyframe:value=1,'
        r"metadata=mode=print:key=keyframe:file='pipe\:{times}':direct=1,scale=384:216:flags=area",
        '-fps_mode', 'passthrough', '-c:v', 'mjpeg', '-q:v', '5', '-threads:v', '1',
        '-flush_packets', '1', '-f', 'image2pipe', 'pipe:1',
        '-map', '0:a:0', '-af', 'aresample=async=1:first_pts=0', '-ac', '2', '-ar', '16000',
        '-flush_packets', '1', '-f', 's16le', 'pipe:{sound}']
    snap = ffmpeg + ['-threads', '2', '-ss', '{start}', '-copyts', '-start_at_zero'] + source + [
        '-map', '0:v:0', '-vf', 'fps=30:start_time={start},scale=64:36:flags=area,format=gray',
        '-frames:v', '{frames}',
        '-f', 'rawvideo', 'pipe:1']
    return decode, snap


def build_file_playback_cmd(cfg: dict, path: str, out_dir: str, *, offset: float = 0.0,
                            segment_seconds: int = 2, list_size: int = 30,
                            transcode_audio: bool = False, follow: bool = False,
                            reencode_device: Optional[str] = None, gpu_decode: bool = False,
                            deinterlace: bool = False, start_number: int = 0) -> list:
    """ffmpeg command that plays a finished recording's file from `offset` seconds through
    the preview's rolling HLS window (app/preview.py file sessions, dev/docs/DESIGN-playback.md).

    The output half is build_preview_cmd's, so a browser receives a file exactly as it receives
    a channel. The input half is a file's, not a stream's: none of input_args()' connect flags
    apply, and the user's extra_input_args are written for a provider's stream.

    Measured on this box's CIFS share against a 4.3-hour, 3 GB .ts (dev/changelog/1314):
      * -ss before -i seeks by timestamp without decoding; the first segment existed 0.11-0.17 s
        after launch at offsets of 1, 2.5 and 4.2 hours. Video starts on the first keyframe at
        or after the offset and audio a fraction of a second before it, so the landing is up to
        one keyframe interval late - the player reads where it actually landed (below).
      * -copyts -start_at_zero with the mpegts mux delay at 0 makes every output timestamp the
        position in the recording, in seconds from its start. Without the zero mux delay the
        muxer adds a fixed 1.4 s, and without -copyts the output restarts near zero and the
        landing point is lost. The player turns the first timestamp into the position it shows.
      * -readrate 1 with an initial burst paces the read to real time after the first few
        seconds, so a viewer reads the share at the recording's own bitrate and never faster
        than they watch - the share is the one captures write to.
    The playlist ends with ENDLIST when the file does, so the player plays the last segments
    and stops rather than waiting on a live edge that will never move.

    `follow` reads a segment file the recorder is still writing (ffmpeg's file protocol keeps
    reading past the end of the file instead of stopping there), so ffmpeg never reaches an
    end and the playlist stays open. Live is a follower started a few seconds before what is
    written so far: the burst reads up to the end, and from there the file's own growth paces
    it. Measured on the CIFS share with a 1080p 8 Mbps capture writing at real time
    (dev/changelog/1316): the follower opens the file read-only and takes no lock, and the
    writer's write() latency and growth were the same with and without one attached; -ss lands
    within a keyframe of the position asked for, as on a finished file. -sseof was tried and
    dropped: on a file only a few seconds old it landed past what was written and, when the
    file then stopped growing, never produced a segment. Any seek on a followed file that has
    stopped growing can wait forever for data past its end, which preview.py's start timeout
    names. A follower waiting at the end of the file does not act on ffmpeg's first SIGTERM,
    so it is stopped with SIGKILL (preview._finish).

    `reencode_device` re-encodes the video on the GPU, as build_preview_cmd's does, for a file
    the browser could not decode as copied; the timestamps are kept the same way, so a seek
    lands where it does under a copy. `gpu_decode`, `deinterlace` and `start_number` are
    build_preview_cmd's."""
    gpu_decode = bool(reencode_device and gpu_decode)
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path'])] + gpu_decode_log_args(gpu_decode)
    if reencode_device:
        cmd += reencode_input_args(reencode_device, gpu_decode=gpu_decode)
    if follow:
        cmd += ['-follow', '1']
    cmd += ['-readrate', '1', '-readrate_initial_burst', str(FILE_PLAYBACK_BURST_SECONDS)]
    if offset and offset > 0:
        cmd += ['-ss', f'{offset:.3f}']
    # file: so a path with a colon in it can never be read as a protocol name.
    cmd += ['-i', f'file:{path}', '-copyts', '-start_at_zero', '-muxdelay', '0',
            '-muxpreload', '0']
    cmd += _hls_window_args(out_dir, segment_seconds=segment_seconds, list_size=list_size,
                            transcode_audio=transcode_audio, live=follow,
                            reencode=bool(reencode_device), gpu_decode=gpu_decode,
                            deinterlace=deinterlace, start_number=start_number)
    return cmd


def _hls_window_args(out_dir: str, *, segment_seconds: int, list_size: int,
                     transcode_audio: bool, live: bool, reencode: bool = False,
                     gpu_decode: bool = False, deinterlace: bool = False,
                     start_number: int = 0,
                     segment_pattern: str = None, playlist: str = None) -> list:
    """The output half shared by build_preview_cmd and build_file_playback_cmd: one video and
    one audio stream copied (audio to stereo AAC only when the browser cannot decode it) into a
    rolling HLS window. `reencode` re-encodes the video on the GPU (reencode_args(), the device
    opened by reencode_input_args() before -i) and the audio to AAC whatever it was, so nothing
    in the window is left that a browser might not decode. `live` keeps the playlist open
    forever (omit_endlist); a file's playlist is ended by ffmpeg when the file is.

    `start_number` carries on a window an earlier ffmpeg of the same session wrote (a re-encode
    restarted on the CPU, app/preview.py): its segments and the playlist's media sequence go on
    from there, and the first one is marked a discontinuity, so a player already on the window
    keeps going instead of being handed numbers it has already played (measured on 7.1:
    `-start_number 7` writes seg00007.ts first, MEDIA-SEQUENCE 7, with EXT-X-DISCONTINUITY)."""
    cmd = ['-map', '0:v:0?', '-map', '0:a:0?', '-sn', '-dn']
    cmd += (reencode_args(segment_seconds, gpu_decode=gpu_decode, deinterlace=deinterlace)
            if reencode else ['-c:v', 'copy'])
    if transcode_audio or reencode:
        cmd += ['-c:a', 'aac', '-b:a', '128k', '-ac', '2']
    else:
        cmd += ['-c:a', 'copy', *AUDIO_COPY_ARGS]
    flags = 'delete_segments+independent_segments' + ('+omit_endlist' if live else '')
    if start_number:
        flags += '+discont_start'
        cmd += ['-start_number', str(int(start_number))]
    cmd += ['-f', 'hls', '-hls_time', str(segment_seconds), '-hls_list_size', str(list_size),
            '-hls_delete_threshold', '3',
            '-hls_flags', flags,
            '-hls_segment_filename', os.path.join(out_dir, segment_pattern or PREVIEW_SEGMENT_PATTERN),
            '-y', os.path.join(out_dir, playlist or PREVIEW_PLAYLIST)]
    return cmd


def build_feed_preview_cmd(cfg: dict, out_dir: str, round_no: int, *, segment_seconds: int = 2,
                           list_size: int = 6, reencode_device: Optional[str] = None,
                           gpu_decode: bool = False, deinterlace: bool = False) -> list:
    """ffmpeg command that turns one stretch of an IPTV output play - the MPEG-TS a player is
    sent, fed on stdin by app/preview.py's pump - into the preview's rolling HLS window, so the
    browser plays exactly what an IPTV player gets, waiting screen included (dev/changelog/1645).

    One of these runs per `round_no`: the pump starts a new one at each output_feed.SOURCE_MARK,
    because one ffmpeg reading a pipe does not follow a change of codec in it (measured with
    ffmpeg 7.1: same codecs with a timestamp jump and a new resolution segmented fine, an AAC
    track followed by an AC3 one came out as garbage labeled AAC). Each round's playlist and
    segments carry its number (feed_preview_names), so a player still on the last round can
    never be handed a segment of this one. Audio is always AAC, whatever the source sends: a
    round starts before anything says what its audio is, and stereo AAC is about 5% of one core
    (build_preview_cmd). Video is a copy unless `reencode_device` asks for the GPU re-encode,
    shaped by `gpu_decode` and `deinterlace` (reencode_args()); a round decoding on the GPU tags
    its error lines with their level, which is how app/preview.py tells a GPU death from any
    other (STDERR_LEVEL_ARGS)."""
    gpu_decode = bool(reencode_device and gpu_decode)
    playlist, pattern = feed_preview_names(round_no)
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-loglevel',
           'level+error' if gpu_decode else 'error']
    if reencode_device:
        cmd += reencode_input_args(reencode_device, gpu_decode=gpu_decode)
    cmd += ['-f', 'mpegts', '-i', 'pipe:0']
    cmd += _hls_window_args(out_dir, segment_seconds=segment_seconds, list_size=list_size,
                            transcode_audio=True, live=True, reencode=bool(reencode_device),
                            gpu_decode=gpu_decode, deinterlace=deinterlace,
                            segment_pattern=pattern, playlist=playlist)
    return cmd


# ── Picture in picture (dev/docs/DESIGN-pip-channels.md) ────────────────────────────────────

PIP_LAYOUT_CORNER = 'corner'
PIP_LAYOUT_SIDE = 'side'
PIP_LAYOUTS = (PIP_LAYOUT_CORNER, PIP_LAYOUT_SIDE)
PIP_CORNERS = ('tl', 'tr', 'bl', 'br')
#: A corner picture's size by its stored letter: 25%, 33% and 40% of the output's width.
PIP_CORNER_SIZES = {'s': (480, 270), 'm': (640, 360), 'l': (768, 432)}
#: From the output's edge to a corner picture's border, and the border's thickness.
PIP_MARGIN = 48
PIP_BORDER = 4
#: How many of the small picture's frames the combiner takes for each second of the big one.
#: Side by side a 60 fps game in the right half visibly plays at 30, and 60 measured about a
#: point of one core more (16.5 to 16.9% against 15.3 to 15.5%); a corner picture is too small
#: to tell
#: (dev/changelog/1689).
PIP_SMALL_FPS = {PIP_LAYOUT_CORNER: 30, PIP_LAYOUT_SIDE: 60}
#: The name the one VA-API device of a picture-in-picture command is opened under.
_PIP_DEVICE = 'pip'


class PipGeometry(NamedTuple):
    """Where the two pictures sit in the REENCODE_WIDTH x REENCODE_HEIGHT output. The big
    picture is fitted to big_w x big_h, whose top left is at (big_x, big_y). The small one
    arrives as raw frames of small_w x small_h, small_fps of them for each second of the big
    picture, gets `border` on every side, and that box's top left is at (small_x, small_y)."""
    big_w: int
    big_h: int
    big_x: int
    big_y: int
    small_w: int
    small_h: int
    small_x: int
    small_y: int
    border: int
    small_fps: int


def pip_geometry(layout: str, corner: str = 'br', size: str = 'm') -> PipGeometry:
    """The geometry of a stored layout (pip_channels.layout / corner / size). Every state is
    named: an unknown layout, corner or size is an error, never a default."""
    W, H = REENCODE_WIDTH, REENCODE_HEIGHT
    if layout == PIP_LAYOUT_SIDE:
        half_w, half_h = W // 2, H // 2
        return PipGeometry(half_w, half_h, 0, (H - half_h) // 2,
                           half_w, half_h, half_w, (H - half_h) // 2, 0,
                           PIP_SMALL_FPS[PIP_LAYOUT_SIDE])
    if layout != PIP_LAYOUT_CORNER:
        raise ValueError(f'unknown picture-in-picture layout {layout!r}')
    if corner not in PIP_CORNERS:
        raise ValueError(f'unknown picture-in-picture corner {corner!r}')
    if size not in PIP_CORNER_SIZES:
        raise ValueError(f'unknown picture-in-picture size {size!r}')
    w, h = PIP_CORNER_SIZES[size]
    box_w, box_h = w + 2 * PIP_BORDER, h + 2 * PIP_BORDER
    x = PIP_MARGIN if corner.endswith('l') else W - PIP_MARGIN - box_w
    y = PIP_MARGIN if corner.startswith('t') else H - PIP_MARGIN - box_h
    return PipGeometry(W, H, 0, 0, w, h, x, y, PIP_BORDER, PIP_SMALL_FPS[PIP_LAYOUT_CORNER])


def pip_frame_bytes(geometry: PipGeometry) -> int:
    """The size of one of the small picture's raw nv12 frames."""
    return geometry.small_w * geometry.small_h * 3 // 2


def _pip_device_args(device: str) -> list:
    """One VA-API device for the whole command, by name: the decoder, the upload and the
    overlay must share it, and -hwaccel_device given a path opens a second one."""
    return ['-init_hw_device', f'vaapi={_PIP_DEVICE}:{device}', '-filter_hw_device', _PIP_DEVICE]


_PIP_GPU_DECODE = ['-hwaccel', 'vaapi', '-hwaccel_device', _PIP_DEVICE,
                   '-hwaccel_output_format', 'vaapi']


def _pip_cpu_fit(width: int, height: int, matrix: str) -> str:
    """A CPU-decoded picture fitted to width x height and converted to bt709: the re-encoded
    preview's CPU chain (reencode_args), fitted before it is deinterlaced for the reason
    given there."""
    convert = ',scale=in_color_matrix=bt601:out_color_matrix=bt709' if matrix == MATRIX_BT601 else ''
    return (f'{fit_filter(width, height, interlaced_aware=True)},{DEINTERLACE_SOFTWARE}'
            f'{convert},format=nv12')


def build_pip_small_decoder_cmd(cfg: dict, device: str, geometry: PipGeometry, *,
                                gpu_decode: bool = True, deinterlace: bool = False,
                                matrix: str = MATRIX_BT709) -> list:
    """ffmpeg command that decodes a picture-in-picture play's small picture: MPEG-TS on stdin
    (fed from its picture's buffer), raw bt709 nv12 frames of geometry.small_w x small_h on
    stdout, each pip_frame_bytes() long, the picture fitted without stretching.

    Its own process because of what was measured with one ffmpeg reading both pictures: the
    overlay waits for the small picture's next frame, so a small picture that stalls froze the
    big one for the whole stall (DESIGN-pip-channels.md section 2). Here a stall only stops
    this command's output, and the caller goes on handing the combiner the last frame.

    Frames come out at geometry.small_fps, the rate the combiner takes them at, so the caller
    hands them over in order and the small picture plays at its own speed (dev/changelog/1824).
    A rate filter holds the picture still through a backward jump in a live stream's
    timestamps and fills a forward one with repeats, so the input is read with
    `-dts_delta_threshold 1`: ffmpeg closes any jump in an MPEG-TS stream's timestamps over a
    second (and any backward one) before the filter sees it, and a picture that is missing
    seconds plays on from where it comes back.
    Decoded on the GPU first, the frames downloaded only once they are small; `gpu_decode`
    False is the fallback for a picture whose GPU decode failed (app/preview.py's
    gpu_decode_failure() is the judgment), all on the CPU. `deinterlace` and `matrix` are
    reencode_args()'s and normalize.gpu_meet_filter()'s; on the CPU `deinterlace` does not
    apply, since bwdif judges each frame. The caller's reader thread is the one
    drain of stdout; stderr goes to a file."""
    w, h = geometry.small_w, geometry.small_h
    rate = f'fps={int(geometry.small_fps)}'
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-nostdin', '-loglevel',
           'level+error' if gpu_decode else 'error']
    if gpu_decode:
        cmd += _pip_device_args(device) + _PIP_GPU_DECODE
        # The rate filter on the GPU's frames, so a 60 fps picture downloads only the 30 it keeps.
        vf = f'{gpu_meet_filter(w, h, matrix, deinterlace=deinterlace)},{rate},hwdownload,format=nv12'
        extra = list(GPU_DECODE_OUTPUT_ARGS)
    else:
        cmd += ['-reinit_filter:v', '0']
        vf = f'{_pip_cpu_fit(w, h, matrix)},{rate}'
        extra = []
    cmd += ['-dts_delta_threshold', '1', '-f', 'mpegts', '-i', 'pipe:0', '-map', '0:v:0', '-an', '-sn',
            '-dn', '-vf', vf]
    cmd += extra + ['-fps_mode:v', 'passthrough', '-f', 'rawvideo', 'pipe:1']
    return cmd


def build_pip_combiner_cmd(cfg: dict, device: str, geometry: PipGeometry, *,
                           small_input: str = 'pipe:3', gpu_decode: bool = True,
                           deinterlace: bool = False, matrix: str = MATRIX_BT709,
                           big_input: str = '', resume_at: float = 0.0) -> list:
    """ffmpeg command that makes a picture-in-picture play's one picture: the big picture's
    MPEG-TS on stdin, the small picture's raw frames on `small_input` (what
    build_pip_small_decoder_cmd writes, or a card), overlaid on the GPU, encoded with
    h264_vaapi at REENCODE_WIDTH x REENCODE_HEIGHT and written as MPEG-TS on stdout with the
    big picture's sound copied (DESIGN-pip-channels.md section 6.1).

    The big picture is decoded on the GPU through normalize.gpu_meet_filter(), which is what
    makes two inputs agree on color where they meet; the small one is uploaded from raw
    frames, never handed over as GPU-decoded frames (two GPU-decoded inputs, one deinterlaced
    on the GPU, die in the driver with "invalid VABufferID", dev/changelog/1687). -noautoscale
    and no -reinit_filter:v 0, as every GPU-decoding command (normalize.GPU_DECODE_OUTPUT_ARGS).
    `gpu_decode` False decodes the big picture on the CPU, the fallback when its GPU decode
    failed (`deinterlace` does not apply there: bwdif judges each frame); combining and
    encoding stay on the GPU either way.

    `big_input` is the big window's card, for a big picture with nothing to play
    (section 6.4): a clip of ChannelBin's own (sports_screen's, h264 with a sound track, so
    the TV always has sound to follow) looped forever in place of stdin, and read at real
    time, as build_screen_play_cmd() plays one, since nothing else paces a file.

    `small_input` is a pipe the caller keeps full: the small picture's frames in order, the
    last one again through a hiccup, a card when there is none. The caller has no clock: geometry.small_fps
    is how ffmpeg counts the frames, so it takes that many for each second of the big picture
    however fast the big picture arrives, and a provider's opening burst goes through to the
    player (measured: 22.5 s of picture out in 3 s, against 2.9 s with the frames written on a
    clock, dev/changelog/1689). The caller's reader is the one drain of stdout; stderr goes to
    a file."""
    g = geometry
    full = (g.big_w, g.big_h) == (REENCODE_WIDTH, REENCODE_HEIGHT)
    place = '' if full else (f',pad_vaapi=w={REENCODE_WIDTH}:h={REENCODE_HEIGHT}'
                             f':x={g.big_x}:y={g.big_y}')
    cmd = [resolve_ffmpeg_path(cfg['ffmpeg']['path']), '-hide_banner', '-nostdin', '-loglevel',
           'level+error' if gpu_decode else 'error']
    cmd += _pip_device_args(device)
    if gpu_decode:
        cmd += _PIP_GPU_DECODE
        big = f'{gpu_meet_filter(g.big_w, g.big_h, matrix, deinterlace=deinterlace)}{place}'
    else:
        cmd += ['-reinit_filter:v', '0']
        cpu_place = '' if full else (f',pad={REENCODE_WIDTH}:{REENCODE_HEIGHT}'
                                     f':{g.big_x}:{g.big_y}')
        big = (f'{_pip_cpu_fit(g.big_w, g.big_h, matrix)}{cpu_place},{GPU_BT709_PIN},'
               f'format=nv12,hwupload')
    if big_input:
        cmd += ['-readrate', '1', '-readrate_initial_burst', str(SCREEN_PLAY_BURST_SECONDS),
                '-stream_loop', '-1', '-i', f'file:{big_input}']
    else:
        cmd += ['-f', 'mpegts', '-i', 'pipe:0']
    cmd += ['-f', 'rawvideo', '-pix_fmt', 'nv12', '-video_size', f'{g.small_w}x{g.small_h}',
            '-framerate', str(int(g.small_fps)), '-i', small_input]
    border = (f'pad={g.small_w + 2 * g.border}:{g.small_h + 2 * g.border}:{g.border}:{g.border}'
              f':color=white,' if g.border else '')
    graph = (f'[0:v:0]{big}[big];'
             f'[1:v:0]{GPU_BT709_PIN},{border}format=nv12,hwupload[small];'
             f'[big][small]overlay_vaapi=x={g.small_x}:y={g.small_y}[v]')
    cmd += ['-filter_complex', graph, '-map', '[v]', '-map', '0:a:0?', '-sn', '-dn',
            '-c:a', 'copy', *AUDIO_COPY_ARGS]
    cmd += vaapi_encode_args('h264', REENCODE_QP)
    if gpu_decode:
        cmd += GPU_DECODE_OUTPUT_ARGS
    cmd += ['-fps_mode:v', 'passthrough', '-force_key_frames', reencode_keyframes(2)]
    cmd += resume_ts_args(resume_at)
    cmd += ['-f', 'mpegts', 'pipe:1']
    return cmd


#: The preview's on-disk names. The route that serves segments matches PREVIEW_SEGMENT_RE
#: and nothing else, so a request can only ever name a file ffmpeg wrote here.
PREVIEW_PLAYLIST = 'index.m3u8'
PREVIEW_SEGMENT_PATTERN = 'seg%05d.ts'
PREVIEW_SEGMENT_RE = re.compile(r'^seg\d{5}\.ts$')
#: A feed preview's round's segments (build_feed_preview_cmd): the round's number, then the name.
FEED_PREVIEW_SEGMENT_RE = re.compile(r'^r(\d{3,})-seg\d{5}\.ts$')


def feed_preview_names(round_no: int) -> tuple:
    """(playlist name, segment pattern) of one round of a feed preview."""
    return f'r{round_no:03d}.m3u8', f'r{round_no:03d}-{PREVIEW_SEGMENT_PATTERN}'


#: How long a forward timestamp jump a capture, a preview and a conversion keep as a gap
#: in the file, in seconds; anything longer ffmpeg closes up as it always did. Ten minutes:
#: well past the ~35 s a video-only outage can last inside one segment before the
#: watchdog's frame check restarts the capture, long enough that an audio-only outage
#: (which nothing restarts) stays a silence in step with the picture, and short enough
#: that a provider clock jumping hours ahead is still closed up rather than held as hours
#: of one frame (dev/changelog/1415).
TIMELINE_GAP_KEEP_SECONDS = 600


def input_args(cfg: dict, url: str, *, pace_realtime: bool) -> list:
    """The "how to connect to this URL" half of every ffmpeg command this app runs against
    a stream: user agent, read timeout, the user's extra input args, reconnect flags for a
    continuous http(s) stream, optional -re, then -i. Shared by build_capture_cmd() and
    build_preview_cmd() so a flag learned once reaches every call site."""
    cmd = []
    # Identify as http.user_agent, the same string account sync sends (accounts.py
    # _request_headers) - one setting, so a provider that filters on user agent sees this
    # app the same way whether it is fetching a playlist or capturing a stream. Without it
    # ffmpeg announces its own default, measured on this box as 'Lavf/60.16.100' (ffmpeg
    # 6.1.1), which is among the most commonly blocked strings there is - and a provider
    # that throttles or refuses it produces a channel that "just doesn't work" with nothing
    # naming the reason. Verified on a loopback listener that one flag covers HLS too: the
    # value is sent on the segment GETs, not only the playlist GET (dev/changelog/523).
    #
    # Emitted BEFORE extra_input_args, deliberately: ffmpeg takes the last occurrence of a
    # repeated option, so a user who sets their own -user_agent there still overrides this.
    if url.startswith(('http://', 'https://')):
        cmd += ['-user_agent', cfg.get('http', {}).get('user_agent',
                                                       'VLC/3.0.18 LibVLC/3.0.18')]
        # Bound every individual read so a provider that stops sending WITHOUT closing the
        # socket cannot block ffmpeg forever. Two things depend on this, both measured on
        # this box (dev/changelog/958):
        #   * ffmpeg's first SIGTERM only sets a flag the demuxer checks BETWEEN reads, so a
        #     read blocked on a silent socket never reaches it. Without a timeout the
        #     watchdog's SIGTERM did nothing for the full 5s grace and terminate_or_kill()
        #     had to SIGKILL (rc -9); with it, ffmpeg exited on its own 2.2s after the
        #     signal, 'Exiting normally, received signal 15'.
        #   * The timeout is what lets ffmpeg's own reconnect fire at all on a silent
        #     socket, so the stall is repaired INSIDE the segment - no kill, no restart
        #     delay, no new segment, no new connection to the provider, no join boundary.
        #
        # HLS gets it too, unlike the reconnect flags above it in this function: is_hls_url
        # excludes those because an HLS playlist GET returns EOF by design, which is not a
        # read that hangs. Measured over six real .m3u8 channels, with and without: byte
        # counts, exit codes and wall clock were the same either way.
        #
        # Seconds in config, MICROSECONDS on the wire - a value passed in seconds would be a
        # 1,000,000x error that reconnects continuously. 0 disables it.
        #
        # The cost, stated because it is real: -rw_timeout bounds the FIRST read too, and
        # ffmpeg does not reconnect out of a timed-out open - it fails the input. A provider
        # slower than this to send its first byte therefore fails the segment rather than
        # waiting, where today it would be tolerated until watchdog.stall_timeout_seconds.
        # The default is 20s, set against two measurements. The floor: the first byte
        # arrived in 0.25-1.26s on all four of this install's accounts. The reason it is not
        # lower: a provider delivering 5-second chunks at the live edge routinely waits
        # about that long between reads, and the original 5s default timed out on those
        # gaps - each reconnect was answered with the provider's buffer again, replaying
        # video (dev/changelog/997, 998). The cost of 20s: a SIGTERM during a silent read
        # now outlasts terminate_or_kill's grace and ends in a SIGKILL, and it must still
        # sit below watchdog.stall_timeout_seconds (30 by default).
        #
        # Emitted BEFORE extra_input_args for the same reason -user_agent is: ffmpeg takes
        # the last occurrence of a repeated option, so a user setting their own -rw_timeout
        # there still overrides this one.
        read_timeout = cfg['ffmpeg'].get('read_timeout_seconds', 0)
        if read_timeout and read_timeout > 0:
            cmd += ['-rw_timeout', str(int(read_timeout * 1_000_000))]
    # Keep a forward timestamp jump in the file up to TIMELINE_GAP_KEEP_SECONDS instead of
    # closing it up. ffmpeg closes any forward jump over -dts_delta_threshold (10 s by
    # default) per stream, and reading an MPEG-TS or HLS input it does so on every packet
    # pair for the rest of the file: a feed whose video stopped for 12 s while its audio
    # ran on was written with the video pulled back 12 s, in step with nothing, and no scan
    # could see it afterwards because the gap was gone (measured on 7.1 with a stream copy:
    # video to 53.36 s, audio to 65.46 s, 290 closures; dev/changelog/1199, 1415). Kept, the
    # gap is a hole the timeline scan reports and the conversion holds a picture across,
    # in sync (postprocessor reads the same constant). Bounded rather than unlimited so a
    # provider's clock jumping hours ahead is still closed up - a hole that long would be
    # hours of a held frame - and read_reconnect_jumps() reports the closure. Emitted
    # BEFORE extra_input_args for the reason -user_agent is: a user's own value still wins.
    cmd += ['-dts_delta_threshold', str(TIMELINE_GAP_KEEP_SECONDS)]
    cmd += cfg['ffmpeg'].get('extra_input_args', [])
    if url.startswith(('http://', 'https://')) and not is_hls_url(url):
        cmd += ['-reconnect', '1', '-reconnect_streamed', '1',
                '-reconnect_at_eof', '1', '-reconnect_delay_max', '2']
    # -re throttles input reading to the stream's own native rate, and it is MANDATORY
    # wherever duration_seconds bounds the capture: -t is a content-time limit, so
    # without pacing a provider that pre-buffers satisfies "-t 30" out of its backlog
    # almost instantly. Measured on this box (dev/changelog/437): a 30s bounded capture
    # off a bursting source took 29.8s wall with -re and 0.35s without - 205x, which is
    # exactly the channel-tester defect of dev/docs/BUGS.md 2026-06-28 04:40 pm.
    #
    # On an UNBOUNDED capture it is inert, which is why the recorder no longer asks for
    # it. The long-standing suspicion was that -re forbids catching up after a reconnect,
    # pinning the connection behind the live edge until the provider drops it. That was
    # measured and is false on this build: ffmpeg throttles only while AHEAD of schedule
    # and bursts to catch up when behind. Ten minutes against a feed hiccupping 6s out of
    # every 30 produced content durations identical to the microsecond with and without
    # the flag, and four real 85-minute captures sat 1.0-1.7s behind wall clock with no
    # growth over the segment. So it is dropped as an unexplained day-one hardcode that
    # ffmpeg's own docs advise against on live input - NOT because it was doing damage.
    # It is specifically not the cause of the stall-and-restart mode in changelog 429/436.
    #
    # On a feed that DROPS it is not inert, which is why nothing turns it on by itself any
    # more. The reader sits behind the live edge, so a reconnect lands past video it never
    # read: 78 s lost of 466 s against none of 480 s unpaced, on a loopback server dropping
    # every 25 s and answering from recording 32's replay sizes (dev/changelog/1422, 1423).
    if pace_realtime:
        cmd += ['-re']
    cmd += ['-i', url]
    return cmd


def read_timeout_is_inert(cfg: dict):
    """(inert, read_timeout, stall_timeout) for the ffmpeg.read_timeout_seconds setting.

    Inert means the watchdog kills a stalled capture at or before the moment ffmpeg's own
    read timeout would have fired, so the timeout never gets to do the one thing it is for.
    The setting is still emitted - this is a warning, not a veto - because the two numbers
    are the user's to choose and a shorter stall timeout is a legitimate thing to want.
    A disabled (0) read timeout is not inert; it is off on purpose.
    """
    read_timeout = cfg.get('ffmpeg', {}).get('read_timeout_seconds', 0) or 0
    stall_timeout = cfg.get('watchdog', {}).get('stall_timeout_seconds', 0) or 0
    inert = bool(read_timeout > 0 and stall_timeout > 0 and read_timeout >= stall_timeout)
    return inert, read_timeout, stall_timeout


def report_read_timeout_state(cfg: dict, source: str) -> bool:
    """Log - once per observation - when the read timeout cannot fire before the watchdog
    kills the capture. Returns whether it was inert, so a caller can say so too.

    Called from the same two kinds of place as app/auth.py::report_gate_state: once at
    startup, and again whenever a settings save moves either of the two numbers. Deliberately
    a log line rather than an alert or a rejected save - the combination degrades to the old
    behavior rather than breaking anything, and both values have legitimate settings that
    collide (read_timeout 0 to disable, or a deliberately short stall timeout).
    """
    inert, read_timeout, stall_timeout = read_timeout_is_inert(cfg)
    if inert:
        log.warning(
            'ffmpeg.read_timeout_seconds is %s but watchdog.stall_timeout_seconds is %s, so '
            'the watchdog kills a stalled capture before ffmpeg can time out its own read '
            'and reconnect - every silent stall will still cost a SIGKILL and a new segment '
            '(observed at: %s). Set the read timeout comfortably below the stall timeout.',
            read_timeout, stall_timeout, source)
    return inert


# Twin caps on any stderr tail read back off disk. Bytes bound the read, lines bound what a
# human is shown; 4KB/20 lines comfortably holds an ffmpeg error plus the context above it.
#
# Measured on this machine, because ffmpeg's stderr shape is build- and invocation-specific
# and the documented behavior is not what happens here:
#   * Redirected to a FILE (which is how the recorder spawns it), an 8s `-re -c copy` run on
#     ffmpeg 7.1.5 wrote 15 '\r' and 30 '\n' in about 5 KB - the same counts from a local
#     file and from a local HTTP source, so the input does not change the shape. The '\r'
#     carriage returns are the progress line rewriting itself; every line is short. So the
#     byte cap is the load-bearing one: a long capture's spool is large because there are
#     many lines, not one enormous one. (An earlier measurement cited CR=0, LF=17 for 6.x -
#     dev/changelog/430 - and did not reproduce on 6.1.1 or 7.1.5, dev/changelog/913, 1246;
#     neither conclusion below depended on it.)
#   * '\r' is normalized rather than assumed absent, and the cost of handling it is a
#     str.replace. It is defensive, not the primary reason for the byte cap.
STDERR_TAIL_MAX_BYTES = 4096
STDERR_TAIL_MAX_LINES = 20

# ffmpeg's version banner, printed at the top of every run that does not pass -hide_banner:
# the version line, `built with`, `configuration:` (about 2 KB on this box's build) and one
# line per library. A capture that dies at open writes a stderr shorter than the tail, so
# without this the banner WAS the tail, and its first line - "ffmpeg version ... Copyright"
# - is what a failure event quoted as the cause instead of the 403 below it (dev/docs/BUGS.md
# 2026-10-18 02:49 PM, found by the full-stack runner's ban scenario, dev/changelog/1224).
_BANNER_LINE = re.compile(r'^(?:(?:ffmpeg|ffprobe) version |built with |configuration: '
                          r'|lib[a-z]+\s+\d+\.\s*\d+\.\s*\d+ /)')
# The severity `-loglevel level+...` writes into a line, after any `[component @ 0x..]` prefix
# (STDERR_LEVEL_ARGS). Taken off for a person to read; iter_stderr_error_lines reads it.
_LEVEL_TAG = re.compile(r'\[(?:quiet|panic|fatal|error|warning|info|verbose|debug|trace)\] ')


def strip_level_tag(line: str) -> str:
    """One stderr line without the severity tag STDERR_LEVEL_ARGS writes into it."""
    return _LEVEL_TAG.sub('', line, count=1)


def _read_spool_end(path, max_bytes: int):
    """The last max_bytes of a stderr spool as bytes (all of it when shorter); None when it
    cannot be read. Seeks rather than reading the whole file, because a multi-hour
    capture's spool is unbounded on disk."""
    if not path:
        return None
    try:
        with open(path, 'rb') as fh:
            try:
                fh.seek(-max_bytes, os.SEEK_END)
            except OSError:
                fh.seek(0)  # file shorter than max_bytes - seek would land before byte 0
            return fh.read()
    except OSError:
        return None


def read_stderr_tail(path, max_bytes: int = STDERR_TAIL_MAX_BYTES,
                     max_lines: int = STDERR_TAIL_MAX_LINES) -> str:
    """Last few meaningful lines of a child process's stderr file; '' if unreadable.

    Only ever called once the child has exited, so there is no partial-write race. Seeks
    rather than reading the whole file: a multi-hour capture's stderr is unbounded on disk
    even though what we keep is not. '\\r' is normalized to '\\n' so a progress-stat run
    splits into lines instead of forming one; blank lines and ffmpeg's version banner are
    dropped.

    Returns '' - not a placeholder string - when there is nothing to say, so callers can
    distinguish "ffmpeg said nothing" from "ffmpeg said something" and stay quiet accordingly.
    A spool written with level tags (gpu_decode_log_args) reads like one written without.
    """
    raw = _read_spool_end(path, max_bytes)
    if raw is None:
        return ''
    lines = [strip_level_tag(ln.strip())
             for ln in raw.decode('utf-8', errors='replace').replace('\r', '\n').split('\n')]
    lines = [ln for ln in lines if ln and not _BANNER_LINE.match(ln)]
    if max_lines and len(lines) > max_lines:
        lines = lines[-max_lines:]
    return '\n'.join(lines)


# A line in which ffmpeg says something went wrong. Words only, never an HTTP status number:
# a stream line's audio bitrate ("448 kb/s") and a progress line's ("bitrate= 400.2kbits/s")
# carry three-digit numbers too, and every status ffmpeg reports comes with words this
# already matches ("Server returned 404 Not Found", "5XX Server Error").
_CAUSE_LINE = re.compile(
    r'error|fail|refused|denied|forbidden|not found|unauthori[sz]ed|timed out|invalid'
    r'|prematurely|could not|cannot|unable|no such|end of file|broken pipe|reset by peer',
    re.IGNORECASE)
# Lines that can hold one of those words without being about a failure: the progress line,
# and a metadata row ("title           : ..."), which carries the program's own name, and the
# Input/Output header, which carries the output path built from it.
_NOT_A_CAUSE_LINE = re.compile(r'^(?:frame=|size=|(?:Input|Output) #|\w+\s+: )')
# What ffmpeg 7.1 prints when ChannelBin's own SIGTERM interrupts a read ("[in#0/mpegts @
# 0x..] Error during demuxing: Immediate exit requested", measured with a stalled HTTP feed).
# It names the stop, not why the stream died, and quoting it as the cause blamed every stall
# kill on itself (dev/changelog/1287).
_OUR_OWN_STOP = re.compile(r'Immediate exit requested', re.IGNORECASE)


def stderr_cause(tail: str) -> str:
    """The first line of a stderr tail in which ffmpeg says what went wrong, for folding
    into a one-line event or alert as the cause; '' when no line does.

    Not simply the tail's first line: the tail is the END of the spool, so on any capture
    that ran for more than a few seconds its first line is wherever the cut fell - a stream
    description, a mapping line, a progress line - and that is what eight dead-stream retries
    of prod recording 26 and a fast-delivery abort of recording 2 quoted as their cause
    (dev/docs/BUGS.md 2026-10-21 10:36 PM). The FIRST matching line rather than the last,
    because ffmpeg names the specific failure before the generic one that ends the run:
    "HTTP error 405 Method Not Allowed" before "Server returned 4XX Client Error", and
    "error=Connection timed out" before "Error during demuxing: Input/output error".
    """
    for line in (tail or '').split('\n'):
        if (_CAUSE_LINE.search(line) and not _NOT_A_CAUSE_LINE.match(line)
                and not _OUR_OWN_STOP.search(line)):
            return line
    return ''


# What ffmpeg's http protocol logs each time it drops a connection and opens a new one,
# whatever the cause: '[http @ 0x..] Will reconnect at <byte offset> in <n> second(s),
# error=Connection timed out.' - or 'error=End of file' when the provider served a finite
# file. Matched as a substring of the whole line so the address, offset, delay and error
# text are all free to vary.
RECONNECT_MARKER = 'Will reconnect at'

# Ceiling on how much of a stderr spool the counter below will read. Generous: the spool
# grows at roughly 200 bytes/s of progress lines (2 lines/s, measured - see the tail caps
# above), so 32MB is about 44 hours of capture and no real segment reaches it. It exists
# because a diagnostic must never harm the capture it is diagnosing: this read sits between
# a dead ffmpeg and its relaunch, and a spool bloated by an error storm must not be able to
# delay the restart by more than the fraction of a second this bound costs.
STDERR_SCAN_MAX_BYTES = 32 * 1024 * 1024


def count_stderr_matches(path, needle: str = RECONNECT_MARKER,
                         max_bytes: int = STDERR_SCAN_MAX_BYTES):
    """(count, complete) for `needle` across a child's whole stderr spool; (0, True) if
    unreadable.

    The WHOLE file, deliberately, where read_stderr_tail() reads only the end. A segment
    that reconnected in-process eight times is otherwise indistinguishable from a clean one,
    which is the disclosure this exists for - and the tail cannot answer it, because 20 lines
    of a capture's stderr are almost always 20 progress lines with the reconnects long
    scrolled past.

    `complete` is False when the scan hit max_bytes, so a caller can report the count as a
    floor rather than a fact.

    Never raises: an unreadable spool costs the diagnostic, not the recording.
    """
    if not path or not needle:
        return 0, True
    raw_needle = needle.encode()
    overlap = len(raw_needle) - 1
    count, read, tail = 0, 0, b''
    try:
        with open(path, 'rb') as fh:
            while read < max_bytes:
                chunk = fh.read(min(1 << 20, max_bytes - read))
                if not chunk:
                    return count, True
                read += len(chunk)
                # Join the previous chunk's last few bytes so a needle straddling the
                # boundary is still seen, and cannot be counted twice: only the overlap
                # is re-examined, never a whole chunk.
                count += (tail + chunk).count(raw_needle)
                tail = chunk[-overlap:] if overlap else b''
    except OSError:
        return count, True
    return count, False


# What ffmpeg's demuxer logs when it closes up a timestamp jump in an MPEG-TS input:
# '[vist#0:0/h264 @ 0x..] timestamp discontinuity (stream id=256): -4004001, new offset=
# 20534869' - the jump in microseconds, negative when the content went backwards. Matched
# anywhere in the spool because ffmpeg's progress lines end in '\r', so the line often
# follows a progress line on the same '\n' line.
_RECONNECT_OR_JUMP_RE = re.compile(
    rb'(Will reconnect at)|timestamp discontinuity \(stream id=\d+\): (-?\d+), new offset=')

# A closed-up jump under this is not a replay: when ffmpeg closes a reconnect's jump on one
# stream, the other stream's first packet lands a fraction of a second off and is closed up
# too (0.12 to 0.20 s measured on the simulator's loops); a provider's connect burst is
# seconds long (4 s simulated, 13 to 29 s on the real accounts).
REPLAY_MIN_SECONDS = 1.0

# How many repeat closures read as streams stuck apart rather than a late packet: a clean
# replay measured at most 4 closures, the stuck state 294 in 25 s (dev/changelog/1422).
REPEAT_CLOSURES_STUCK = 10

# How many progress lines may report a new position between a reconnect and a closure that is
# still that reconnect's. ffmpeg closes a reconnect's jump on the first packets of the new
# connection, so nothing but what was already in flight is written in between: at most 1 such
# line across 17,900 closures on ffmpeg 7.1, whether the reconnect took 0 s or 1.5 s and through
# 4 s and 25 s connect bursts (dev/changelog/1597). A line repeating the same position is the
# wait for the new connection and does not count. Seconds of content cannot be the bound: a
# burst moved the position 9 s between a reconnect and its own closure. A backward jump past
# the bound is the provider's clock going back (recording 37, dev/docs/BUGS.md 2026-11-16).
RECONNECT_CLOSURE_MAX_PROGRESS_STEPS = 2

# How far back from a reconnect's line to look for the position before it: a progress line is
# about 100 bytes, and whatever ffmpeg logged between the two is a few lines.
_POSITION_LOOKBACK_BYTES = 4096

_PROGRESS_TIME_RE = re.compile(rb'time=(\d+:[0-5]\d:[0-5]\d(?:\.\d+)?)')


def _reconnect_block_end(raw: bytes, start: int) -> int:
    """The offset in a stderr spool past which a closure is no longer the doing of the
    reconnect logged at `start` (RECONNECT_CLOSURE_MAX_PROGRESS_STEPS). Stops reading at that
    line, so a spool of many reconnects is not read once per reconnect."""
    before = _PROGRESS_TIME_RE.findall(raw, max(0, start - _POSITION_LOOKBACK_BYTES), start)
    position, steps = (before[-1] if before else None), 0
    for m in _PROGRESS_TIME_RE.finditer(raw, start):
        if m.group(1) != position:
            position, steps = m.group(1), steps + 1
            if steps > RECONNECT_CLOSURE_MAX_PROGRESS_STEPS:
                return m.start()
    return len(raw)


# The lists no reconnect bounds. A closure that fires per packet pair would otherwise put
# hundreds of thousands of numbers on one event.
UNBOUNDED_JUMPS_KEPT = 200


class ReconnectJumps(NamedTuple):
    """What ffmpeg's timestamp repair says each in-process reconnect did to the file
    (dev/changelog/1237).

    A provider answers a new connection with its buffer, so after a reconnect the content
    starts seconds before where it broke off and ffmpeg closes the backward jump: the file
    then holds those seconds twice, back to back, on one continuous timeline. `replays` is
    that jump per reconnect, in seconds. When the connection broke inside one stream's
    frame, that stream's last old frame comes out of the demuxer after the other stream's
    jump was already closed, and ffmpeg closes the jump a second time; the whole offset is
    then twice the replay and the file's timeline is left with a hole as long as the
    replay, with no content missing on either side of it. `holes` is that second closure
    per reconnect it happened at. `complete` is False when the scan hit its byte cap.

    Two more closures are not a reconnect's doing and are reported apart from them
    (dev/changelog/1415). `closed_gaps` is every forward jump ffmpeg closed up, in seconds:
    a jump past TIMELINE_GAP_KEEP_SECONDS, which is content the provider never sent or its
    clock moving ahead, and the file's timeline then runs on as if the stretch were not
    there. `resets` is a backward jump closed with no reconnect behind it, or after a
    reconnect's own closures were over (_reconnect_block_end): the provider's
    clock went back, and the file's timeline runs on from where it was. A reset is closed
    once per stream for the same reason a reconnect's jump is: the late frame left in the
    parser lands a reset's length ahead, and the next frame is closed again. `reset_holes` is
    that second closure, the next closure after a reset, inside the same bound and within a
    second of its length; it leaves a hole as long as the reset in the file's timeline,
    which the join closes like a reconnect's (dev/changelog/1604). `timeline_holes` is every
    hole of both kinds in the order the spool logged them, which is the order the join's
    matcher reads the file in.

    `repeats` counts closures past a reconnect's replay and hole. A few are a late packet.
    Thousands mean ffmpeg's one timestamp offset is being moved back and forth between the
    streams on every packet pair, because they sit further apart than its threshold:
    each stream reads as continuous, and they stay `repeat_seconds` apart in the file
    (recording 32: 81,510 of them at 111.7 s, dev/changelog/1422).
    """
    replays: tuple
    holes: tuple
    complete: bool
    closed_gaps: tuple = ()
    resets: tuple = ()
    repeats: int = 0
    repeat_seconds: float = 0.0
    reset_holes: tuple = ()
    timeline_holes: tuple = ()


def read_reconnect_jumps(path, max_bytes: int = STDERR_SCAN_MAX_BYTES,
                         min_seconds: float = REPLAY_MIN_SECONDS) -> ReconnectJumps:
    """The ReconnectJumps a child's whole stderr spool records; empty if unreadable.

    Reads the whole spool, bounded like count_stderr_matches() and for the same reason: it
    runs between a dead ffmpeg and its relaunch. A backward jump logged before the first
    reconnect, or after a reconnect's own closures were over, is not attributed to one: it is
    a reset. A forward jump is never a replay,
    wherever it is logged: it is a closed gap. Never raises.
    """
    if not path:
        return ReconnectJumps((), (), True)
    try:
        with open(path, 'rb') as fh:
            raw = fh.read(max_bytes)
            complete = not fh.read(1)
    except OSError:
        return ReconnectJumps((), (), True)
    replays, holes, closed_gaps, resets, reset_holes, timeline_holes = [], [], [], [], [], []
    repeats, repeat_seconds = 0, 0.0
    block_end, first, block_hole = 0, True, None
    # The reset whose second closure the next one may be, and where that chance ends.
    reset_open, reset_end = None, 0
    for m in _RECONNECT_OR_JUMP_RE.finditer(raw):
        if m.group(1):
            # A block that ran to the end of the spool holds every later reconnect's too:
            # a dead provider's thousands of reconnects are not each read to the end.
            if block_end < len(raw):
                block_end = _reconnect_block_end(raw, m.end())
            first, block_hole, reset_open = True, None, None
            continue
        seconds = -int(m.group(2)) / 1_000_000
        if abs(seconds) < min_seconds:
            continue
        after_reset, reset_open = reset_open, None
        if seconds <= -min_seconds:
            if block_hole is not None and abs(-seconds - block_hole) < 1.0:
                repeats, repeat_seconds = repeats + 1, round(-seconds, 3)
            elif len(closed_gaps) < UNBOUNDED_JUMPS_KEPT:
                closed_gaps.append(round(-seconds, 3))
            continue
        in_block = m.start() < block_end
        if in_block and first:
            replays.append(round(seconds, 3))
            first = False
        elif in_block and block_hole is None:
            holes.append(round(seconds, 3))
            timeline_holes.append(round(seconds, 3))
            block_hole = seconds
        elif in_block or (block_hole is not None and abs(seconds - block_hole) < 1.0):
            # Streams stuck apart go on flipping long after the reconnect that left them so,
            # by the hole's own length each time: that is what names one past the bound.
            repeats, repeat_seconds = repeats + 1, round(seconds, 3)
        elif (after_reset is not None and m.start() < reset_end
              and abs(seconds - after_reset) < 1.0):
            if len(reset_holes) < UNBOUNDED_JUMPS_KEPT:
                reset_holes.append(round(seconds, 3))
                timeline_holes.append(round(seconds, 3))
        elif len(resets) < UNBOUNDED_JUMPS_KEPT:
            resets.append(round(seconds, 3))
            reset_open, reset_end = seconds, _reconnect_block_end(raw, m.end())
    return ReconnectJumps(tuple(replays), tuple(holes), complete, tuple(closed_gaps),
                          tuple(resets), repeats, repeat_seconds, tuple(reset_holes),
                          tuple(timeline_holes))


# What `-loglevel level+info` makes ffmpeg write on every line: its own severity, after any
# '[name @ 0x..] ' context, e.g. '[vf#0:0 @ 0x5570] [error] Error reinitializing filters!'.
# Measured on ffmpeg 7.1 (dev/changelog/1197). A spool written without the flag carries no
# tag on any line, so the reader below finds no error lines in it rather than guessing.
STDERR_LEVEL_ARGS = ['-loglevel', 'level+info']
_ERROR_LEVEL_RE = re.compile(r'\[(?:error|fatal|panic)\] ')


def iter_stderr_error_lines(path, max_bytes: int = STDERR_SCAN_MAX_BYTES):
    """Yield the error-level lines of a level-tagged stderr spool, oldest first.

    Reads the LAST max_bytes rather than the first: whatever killed the child is at the end,
    and the cap exists for the same reason as count_stderr_matches' - this sits between a dead
    ffmpeg and its restart and must not be able to delay it. An error-level line is what
    separates a failure from the banner, which names the codec and the device on every run,
    and from warnings a healthy run prints.

    Never raises: an unreadable spool yields nothing.
    """
    if not path:
        return
    try:
        with open(path, 'rb') as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return
    text = raw.decode('utf-8', errors='replace').replace('\r', '\n')
    lines = text.split('\n')
    if start:
        lines = lines[1:]  # the seek landed mid-line; that fragment's tag is cut off anyway
    for line in lines:
        line = line.strip()
        if line and _ERROR_LEVEL_RE.search(line):
            yield line


def suspend_process(proc) -> bool:
    """SIGSTOP a child so it releases the CPU without losing what it has already done.

    The whole point is that this is not a kill: an encode holds its state and picks up
    exactly where it left off on resume_process(), with no splice point and no quality
    question (dev/changelog/952). Measured on this box with the real conversion flags: a
    1080p30 libx264 run stopped mid-encode held 340,680 kB RSS unchanged across the pause
    (no swap here, so nothing is reclaimed), its output file froze to the byte, and the
    resumed run exited 0 with a complete, correct file.

    False if there was no live process to stop, so a caller can tell "suspended" from
    "already gone" rather than assuming.
    """
    if proc is None or proc.poll() is not None:
        return False
    try:
        proc.send_signal(signal.SIGSTOP)
    except OSError:
        return False  # raced with its own exit; nothing to stop
    return True


def resume_process(proc) -> bool:
    """SIGCONT a child suspended by suspend_process(). Harmless on one that is already
    running - SIGCONT's default action on a non-stopped process is to do nothing - which is
    what lets terminate_or_kill() send it unconditionally."""
    if proc is None or proc.poll() is not None:
        return False
    try:
        proc.send_signal(signal.SIGCONT)
    except OSError:
        return False
    return True


_term_sent_lock = threading.Lock()


def _claim_first_terminate(proc) -> bool:
    """True for the one caller that gets to SIGTERM this child; every later caller waits
    for the exit instead. Decided under a lock, because the two callers this exists for
    run on different threads a few milliseconds apart."""
    with _term_sent_lock:
        first = not getattr(proc, 'channelbin_term_sent', False)
        proc.channelbin_term_sent = True
    return first


def terminate_or_kill(proc, timeout: float = 5.0, hard: bool = False):
    """Stop a child process: SIGTERM, escalating to SIGKILL if it hasn't exited
    within timeout. hard=True skips straight to SIGKILL. No-op if proc is None or
    already exited; always reaps after SIGKILL so no zombie is left.

    A child gets ONE SIGTERM from this app, however many callers reach it. ffmpeg's first
    SIGTERM is a graceful stop - it stops reading, drains what its muxer still holds and
    writes the trailer; its second is an immediate exit: every I/O call fails with
    "Immediate exit requested", the trailer is never written, and whatever the muxer
    held goes with it. Measured on a scheduled stop (dev/docs/BUGS.md 2026-10-26): the
    stop job's SIGTERM and the watchdog's, sent on its way out a few milliseconds later,
    cost the last 3 to 4 seconds of every recording they both reached, with ffmpeg's own
    progress line counting 110 more frames than the file held. A second graceful caller
    therefore waits out the grace and escalates to SIGKILL exactly as the first would,
    without signaling again; hard=True still kills at once."""
    if proc is None or proc.poll() is not None:
        return
    # Continue first, always. A SIGSTOPped child does not act on SIGTERM until something
    # continues it - measured on this box, a stopped ffmpeg 7.1 sat in state T five full
    # seconds after SIGTERM and only exited once SIGCONT arrived - so without this the wait
    # below is burned in its entirety before every escalation to SIGKILL. Doing it here
    # rather than at each teardown site is deliberate: shutdown, kill_active_conversions(),
    # the cancel route, FAILED and ABORTED all reach a possibly-suspended conversion, and a
    # rule spread over five call sites is a rule one of them will eventually forget
    # (dev/changelog/952).
    resume_process(proc)
    if not hard:
        if _claim_first_terminate(proc):
            proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass  # uninterruptible-sleep edge case; nothing more can be done


def wait_for_file_data(path_fn, timeout, stop_check=None, proc=None, poll_interval=1.0) -> bool:
    """Poll until the file named by path_fn() (may return None while unknown) has >0
    bytes. False on timeout, stop_check() truthy, or proc exiting before data.
    Size is read before the proc-exit check so bytes written just before death count."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_check is not None and stop_check():
            return False
        path = path_fn()
        size = 0
        if path:
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
        if size > 0:
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(poll_interval)
    return False


class GrowthMonitor:
    """Feed successive file sizes via update(); reports how long the file has gone
    without growing. Only the tracking mechanics are shared between the watchdog and
    the channel tester - stall *reactions* (restart loop vs. count-and-continue) stay
    with the callers by design."""

    def __init__(self):
        self.last_size = -1
        self._stall_start = None

    def update(self, size) -> float:
        """Seconds since the file last grew (0.0 while growing)."""
        if size > self.last_size:
            self.last_size = size
            self._stall_start = None
            return 0.0
        if self._stall_start is None:
            self._stall_start = time.monotonic()
        return time.monotonic() - self._stall_start

    def reset(self):
        self._stall_start = None


# ── Delivery rate: is the CONTENT advancing, not just the file ────────────────────────
# A stalled feed and a frozen one look nothing alike to GrowthMonitor above: a provider
# re-serving the same few seconds forever writes bytes at full rate and advances ffmpeg's
# frame counter, so every liveness check this app had passed it. The signal that separates
# them is how much content time arrives per second of wall clock (dev/changelog/964).
#
# Measured 2026-09-14 over every segment in the database carrying a content duration:
# segments of 60s or longer ran a median 1.03x and a maximum 1.29x, while the frozen feed
# ran 3.76x sustained for 2h18m. The sub-60s outliers reach 2.43x, but those are the fixed
# 13-29s per-connect back-buffer (dev/changelog/942) sitting on a short base - a CONSTANT,
# not a rate, so its contribution decays as the window lengthens: the worst measured one
# reads 1.48x across 60s and 1.24x across 120s. Requiring a window does not merely reduce
# false positives, it removes the only legitimate source of a high ratio.
#
# KNOWN BLIND SPOT, and it must be stated wherever this is used: the ratio only means
# anything while -re is off, which is what an unbounded capture gets today
# (build_capture_cmd's pace_realtime). With -re, ffmpeg paces its reads at 1x and a
# too-fast provider simply fills a socket buffer, so the ratio sits at ~1.0 while the feed
# is exactly as dead.

# ffmpeg's progress line carries the output timestamp as `time=HH:MM:SS.ss`. Anchored to
# the full shape on purpose: a live spool's last line is often a partial write, and a
# truncated `time=00:00:4` must fail to match so the previous complete value is used
# instead of a short read being mistaken for a content position.
_TIME_RE = re.compile(r'time=(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)')


# Enough for a delivery window's worth of progress lines and closures: at most a few per
# second for fast_delivery_window_seconds. Bounded because it runs on the watchdog's tick.
REPLAY_SCAN_MAX_BYTES = 1024 * 1024

_POSITION_OR_RECONNECT_OR_JUMP_RE = re.compile(
    rb'time=(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)|(Will reconnect at)'
    rb'|timestamp discontinuity \(stream id=\d+\): (-?\d+), new offset=')


def read_replay_seconds_since(path, content_position, max_bytes: int = REPLAY_SCAN_MAX_BYTES,
                              min_seconds: float = REPLAY_MIN_SECONDS,
                              until_position=None) -> float:
    """Seconds of a live spool's content position past `content_position` that reconnects
    added rather than the feed: each reconnect's replay and, when ffmpeg closed it twice,
    the hole. Both move ffmpeg's time= forward with nothing new delivered, which is how 73 s
    of replay read as 1.61x in recording 32 (dev/changelog/1423).

    A jump is placed by the time= line before it, and is a reconnect's only while the
    position has moved on no more than RECONNECT_CLOSURE_MAX_PROGRESS_STEPS times since: a
    later one is the provider's clock going back, which adds nothing to subtract. 0.0 when
    the spool cannot be read.

    With `until_position`, a closure counts only as far as the position had moved past it by
    then: the spool is read after the position was sampled, so a reconnect logged since, or a
    replay not yet written out (it plays out over its own length under -re), would otherwise
    be taken out of a window whose position never held it - the over-count that makes a
    healthy feed read slow (dev/changelog/1825)."""
    raw = _read_spool_end(path, max_bytes)
    if raw is None or RECONNECT_MARKER.encode() not in raw:
        # Only a reconnect opens a closure to count, and the slow check asks on every sample
        # of a healthy feed: a search is 0.1 ms where the scan is 9 ms (dev/changelog/1825).
        return 0.0
    position, closures_left, steps, total = None, 0, 0, 0.0
    # Where on the timeline the closures counted so far end: a closure occupies the stretch
    # after its own position, or after the one before it when two are placed together.
    frontier = None
    for m in _POSITION_OR_RECONNECT_OR_JUMP_RE.finditer(raw):
        if m.group(1):
            now = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            if closures_left and now != position:
                steps += 1
                if steps > RECONNECT_CLOSURE_MAX_PROGRESS_STEPS:
                    closures_left = 0
            position = now
        elif m.group(4):
            closures_left, steps = 2, 0
        else:
            seconds = -int(m.group(5)) / 1_000_000
            if (seconds >= min_seconds and closures_left and position is not None
                    and position >= content_position):
                closures_left -= 1
                if until_position is None:
                    total += seconds
                    continue
                start = position if frontier is None else max(position, frontier)
                frontier = start + seconds
                total += max(0.0, min(frontier, until_position) - start)
    return total


def read_capture_content_position(path, max_bytes: int = STDERR_TAIL_MAX_BYTES):
    """Seconds of content ffmpeg has written so far, read from its LIVE stderr spool;
    None when the spool cannot be read or has not reported a position yet.

    Deliberately parses the spool the capture is already writing rather than adding
    -progress to build_capture_cmd(): that builder is shared with the channel tester and
    the manual URL test, and leaving the spawn untouched keeps this diagnostic unable to
    change how anything is captured.

    Unlike read_stderr_tail() this reads a file a live child is still appending to, which
    is safe in the way a pipe is not - a reader that falls behind or stops costs nothing,
    where an undrained pipe deadlocks the child (CLAUDE.md subprocess discipline). The
    partial trailing line that comes with it is handled by the anchored pattern above.

    None means "no opinion" and never "something is wrong": ffmpeg's banner occupies the
    first few KB of every spool, so an early read legitimately finds no position at all.
    """
    raw = _read_spool_end(path, max_bytes)
    if raw is None:
        return None
    matches = _TIME_RE.findall(raw.decode('utf-8', errors='replace'))
    if not matches:
        return None
    hours, minutes, seconds = matches[-1]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


# ffmpeg 7.1's progress line opens with the VIDEO frame count, `frame=  748`, under a stream
# copy too. The trailing whitespace is required for the same reason _TIME_RE is anchored: a
# live spool's last line may be cut mid-number, and `frame=  74` read from `frame=  748`
# would look like a counter going backwards. ffmpeg 6.1 printed no frame= under a copy and
# 7.1 prints none for a stream with no video, so neither ever matches - the reader below
# answers "no opinion" there rather than "no video" (dev/changelog/1209).
_FRAME_RE = re.compile(r'frame=\s*(\d+)\s')


def read_capture_frame_count(path, max_bytes: int = STDERR_TAIL_MAX_BYTES):
    """Video frames ffmpeg has passed to the output so far, read from its LIVE stderr spool;
    None when the spool cannot be read or carries no frame count.

    The sibling of read_capture_content_position() and safe for the same reasons: it reads
    a file the child is appending to, never a pipe, and touches nothing about the spawn."""
    raw = _read_spool_end(path, max_bytes)
    if raw is None:
        return None
    matches = _FRAME_RE.findall(raw.decode('utf-8', errors='replace'))
    return int(matches[-1]) if matches else None


class VideoArrivalMonitor:
    """Feed (video frame count, file size) each poll via update(); says when video stopped
    arriving while the capture kept receiving something else, and when it came back.

    The case this exists for, measured on this box (dev/changelog/1209): a feed whose video
    stops while its audio keeps flowing. ffmpeg writes its output in 256 KiB blocks, so
    audio alone grows the file one block every 15-30s at 64-128 kbps - often enough that
    GrowthMonitor never calls it a stall, so the capture runs on with no picture and
    nothing says so.

    'stopped' needs BOTH halves: the frame count unmoved for longer than `threshold`, and
    the file grown since it stopped moving. Without the growth half, a feed that went
    silent altogether would be reported as "video stopped" a moment before the stall it
    really is. 'resumed' follows a 'stopped' as soon as the count moves again, and
    stopped_seconds then says for how long, granular to one poll interval like
    GrowthMonitor's. A None reading is a gap in the record and changes nothing.

    Pure except for the clock, which is injectable."""

    def __init__(self, threshold: float, clock=time.monotonic):
        self.threshold = threshold
        self._clock = clock
        self.frames = None
        self.stopped = False
        self.stopped_seconds = 0.0
        self._still_since = None
        self._size_when_still = None

    def update(self, frames, size):
        """'stopped', 'resumed', or None when nothing changed."""
        if frames is None:
            return None
        now = self._clock()
        if self.frames is None or frames != self.frames:
            self.frames = frames
            still_since, self._still_since = self._still_since, None
            if self.stopped:
                self.stopped = False
                self.stopped_seconds = now - still_since
                return 'resumed'
            return None
        if self._still_since is None:
            self._still_since = now
            self._size_when_still = size
            return None
        self.stopped_seconds = now - self._still_since
        if (not self.stopped and self.stopped_seconds > self.threshold
                and size > self._size_when_still):
            self.stopped = True
            return 'stopped'
        return None


def delivery_ratio(content_seconds, wall_seconds):
    """Seconds of content per second of wall clock, or None when the pair cannot say.

    The one home for this measurement. Two callers ask the same question at different
    times - the watchdog over a rolling window during the capture, and the post-capture
    disclosure over a finished segment - and two implementations of one number is exactly
    the duplication that would let the live detector and the event describing it disagree.

    None rather than 0 or inf for a non-positive wall clock: "not measurable" is a
    different answer from "not fast", and a caller that treats them alike would fire on a
    zero-length window.
    """
    if content_seconds is None or wall_seconds is None:
        return None
    if wall_seconds <= 0 or content_seconds < 0:
        return None
    return content_seconds / wall_seconds


class DeliveryRateMonitor:
    """Feed successive (content position, timestamp) samples via update(); reports the
    delivery ratio over a ROLLING window, or None until the window is full.

    Rolling, and not ffmpeg's own `speed=`, for two measured reasons. `speed=` is an
    average since the segment began, so it carries the reconnect back-buffer's bias for
    the whole first stretch, and it is correspondingly slow to notice a feed that runs
    clean for an hour and then freezes - the case that costs the most.

    Pure except for the clock, and the clock is injectable, so the window mechanics are
    testable without a capture.
    """

    def __init__(self, window_seconds: float):
        self.window_seconds = window_seconds
        self._samples = []  # (monotonic timestamp, content seconds), oldest first

    def update(self, content_seconds, now=None):
        """Record a sample; return the ratio over the full window, else None."""
        if content_seconds is None:
            # A spool that could not be read this tick is a gap in the record, not a
            # datapoint. Dropping it keeps the anchor honest: interpolating across it
            # would attribute the missed interval's content to whichever sample landed next.
            return None
        now = time.monotonic() if now is None else now
        self._samples.append((now, content_seconds))
        # Keep exactly one sample at or before the window's start - it is the anchor the
        # ratio is measured from. Pruning to "inside the window" instead would leave the
        # oldest sample YOUNGER than the window and quietly measure a shorter one.
        cutoff = now - self.window_seconds
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.pop(0)
        anchor_time, anchor_content = self._samples[0]
        elapsed = now - anchor_time
        if elapsed < self.window_seconds:
            return None
        return delivery_ratio(content_seconds - anchor_content, elapsed)

    def anchor_position(self):
        """The content position the window is measured from; None with no samples."""
        return self._samples[0][1] if self._samples else None

    def latest_position(self):
        """The content position of the newest sample; None with no samples."""
        return self._samples[-1][1] if self._samples else None

    def ratio_without(self, replayed_seconds):
        """The ratio over the window with `replayed_seconds` of its content taken out; None
        until two samples exist."""
        if len(self._samples) < 2:
            return None
        anchor_time, anchor_content = self._samples[0]
        now, content_seconds = self._samples[-1]
        return delivery_ratio(max(0.0, content_seconds - anchor_content - replayed_seconds),
                              now - anchor_time)

    def reset(self):
        """Forget every sample - the window has to refill from scratch.

        Called after a restart, which is what gives the replacement segment its warm-up:
        the per-connect back-buffer lands in a window that is not yet full and can never
        be measured on its own.
        """
        self._samples.clear()


# ── Slow delivery: a feed that trickles without going silent ─────────────────────────
# The other end of the same ratio. A provider that keeps sending a little never trips a
# "no data for stall_timeout" check: an IPTV output play reads its pipe, which gets a few
# KB every second, and a recording's file grows one 256 KiB block at a time, which at
# anything over ~9 kB/s lands inside the stall timeout. Seconds of content per second of
# wall clock is the measure because it does not depend on the channel's bitrate: an
# audio-only or SD channel sends a tenth of an HD one's bytes, and every healthy channel
# still delivers one second of program per second (dev/changelog/1799).
#
# Measured on prod's 46 segments of 60 s or longer carrying a content duration
# (2026-11-28): median 1.003x, lowest 0.83x (a manually stopped one) and every other one
# 0.95x or over. Recording 71's degrading feed (dev/changelog/429) fell from 1,030 kB/s to
# 610-740, then 237, then 24: about 0.65x, 0.23x and 0.02x of its healthy rate. Those are
# whole-segment averages; the honest dip inside a short window is an in-process reconnect,
# worked out rather than measured (a spool's lines carry no wall clock): ffmpeg waits
# ffmpeg.read_timeout_seconds (20) with nothing arriving, then up to reconnect_delay_max
# (2) and a connect, so one reconnect is 25-28 s of nothing and reads 0.53-0.58x across
# 60 s before the replayed back-buffer brings it back. The threshold is 0.4x so that no
# single gap can trip it on its own: reading under 0.4 across 60 s takes more than 36 s
# of nothing, which is past watchdog.stall_timeout_seconds (30) and so already a silent
# stall. Two reconnects in one window read under it, as do recording 71's 0.23x and 0.02x
# stretches. Its 0.6-0.7x stretch stays above the line on purpose: it overlaps a healthy
# reconnect's dip, and only a longer window could tell them apart.
#
# Unlike the fast check above, -re does not blind this one: pacing caps a read at 1x,
# and a feed delivering less than that is exactly as slow either way.
#
# The same ratio, taken net of what reconnects sent again, catches a feed stuck in a loop
# (dev/changelog/1825). A provider whose source froze answers every reconnect with the same
# last stretch it holds and then drops the connection; ffmpeg's reconnect fetches it again
# and closes each backward jump onto one timeline, so its content position runs at about
# real time while none of it is new. An IPTV output play repeated the same ~20 s about ten
# times that way, through every check, before ffmpeg gave up. read_replay_seconds_since()
# is the measure the fast check already takes replays out with (dev/changelog/1423); a
# healthy feed that reconnects keeps about 1x once its replays are out (recording 32: 1.0x
# of a raw 1.61x), a frozen one falls to about 0.

# Which shortfall a SlowDeliveryCheck verdict is: too little arrived at all, or what arrived
# was mostly the same video sent again after reconnects.
DELIVERY_TRICKLE = 'trickle'
DELIVERY_REPLAYING = 'replaying'

# How much of a live spool's end the slow check reads to take replays out of its window: a
# window is about 2 progress lines a second, 15 KB for 60 s, with room for a reconnect
# storm's lines. A scan that starts after the window's anchor misses replays and reads the
# feed as faster, so a short read can only miss a loop, never cut a healthy feed.
SLOW_REPLAY_SCAN_MAX_BYTES = 128 * 1024


class SlowDelivery(NamedTuple):
    """A SlowDeliveryCheck verdict. `ratio` is seconds of new program per second across the
    window; `replayed` is how many seconds of the window's timeline reconnects added rather than
    the feed - video sent again, and the hole a closure made twice leaves - 0.0 for a trickle,
    which is called before any replay is read."""
    kind: str
    ratio: float
    replayed: float = 0.0


def replay_reader(path):
    """The `replayed_since(anchor, until)` a SlowDeliveryCheck takes, reading the live spool at
    `path`."""
    return lambda anchor, until: read_replay_seconds_since(
        path, anchor, max_bytes=SLOW_REPLAY_SCAN_MAX_BYTES, until_position=until)


class SlowDeliveryCheck:
    """One stream's slow-delivery judge. Feed it ffmpeg's content position each time the
    caller looks (read_capture_content_position on the live stderr spool); update()
    returns a SlowDelivery once a full window has run under `ratio`, else None.

    The one implementation for every live reader of a stream - the recorder's watchdog
    and the IPTV output's relay both hold one, read the same two settings through
    slow_delivery_settings() and say what they found with slow_delivery_detail(), so a
    recording and a play of the same feed reach the same verdict (CLAUDE.md, recordings
    and plays judge a stream the same way). What each does about it stays with the caller.

    A window that reads at or over `ratio` is asked again without what reconnects sent
    again, through `replayed_since(anchor position, newest sampled position)`
    (replay_reader()); under `ratio` that
    way it is DELIVERY_REPLAYING. A window under `ratio` as it is is DELIVERY_TRICKLE:
    replays only add to the position, so taking them out cannot lift it.

    A ratio of 0 or less disables it. reset() at every new ffmpeg, so the window refills
    from scratch and a fresh connection's opening burst is never measured on its own."""

    def __init__(self, ratio: float, window_seconds: float):
        self.ratio = ratio
        self.window_seconds = window_seconds
        self._rate = DeliveryRateMonitor(window_seconds)

    @property
    def enabled(self) -> bool:
        return bool(self.ratio) and self.ratio > 0

    def update(self, content_seconds, now=None, replayed_since=None) -> Optional[SlowDelivery]:
        if not self.enabled:
            return None
        observed = self._rate.update(content_seconds, now)
        if observed is None:
            return None
        if observed < self.ratio:
            return SlowDelivery(DELIVERY_TRICKLE, observed)
        if replayed_since is None:
            return None
        replayed = replayed_since(self._rate.anchor_position(), self._rate.latest_position())
        if not replayed:
            return None
        own = self._rate.ratio_without(replayed)
        if own is not None and own < self.ratio:
            return SlowDelivery(DELIVERY_REPLAYING, own, replayed)
        return None

    def reset(self):
        self._rate.reset()


def slow_delivery_settings(cfg: dict) -> tuple:
    """(ratio, window seconds) for SlowDeliveryCheck, from watchdog.slow_delivery_*: one pair
    of settings for recordings and IPTV output plays alike."""
    w = cfg.get('watchdog') or {}
    return float(w.get('slow_delivery_ratio') or 0), float(w.get('slow_delivery_window_seconds') or 60)


def slow_delivery_detail(verdict: SlowDelivery, window_seconds: float) -> str:
    """What a slow-delivery verdict measured, in the same words on a recording and a play."""
    if verdict.kind == DELIVERY_REPLAYING:
        return (f'the feed delivered {verdict.ratio:.2f} seconds of new video per second for '
                f'{window_seconds:.0f}s straight - {verdict.replayed:.0f}s of its timeline came '
                f'from reconnects, mostly video it had already sent, sent again')
    if verdict.kind != DELIVERY_TRICKLE:
        # Never raised: both callers sit on a thread a stream depends on.
        log.error('No words for a slow-delivery verdict of kind "%s"; worded as a trickle',
                  verdict.kind)
    return (f'the feed delivered {verdict.ratio:.2f} seconds of video per second for '
            f'{window_seconds:.0f}s straight')


# ── Fast delivery, video stopping, the placeholder: the rest of the live checks ─────────
# Each is judged here once, for the recorder's watchdog and the IPTV output's relay alike, with
# the same settings and the same words (CLAUDE.md, recordings and plays judge a stream the same
# way, dev/changelog/1799). What each reader does about a verdict stays with the reader.


class FastDelivery(NamedTuple):
    """A FastDeliveryCheck verdict: the window ran at `ratio` seconds of program per second of
    wall clock, net of reconnect replays, for `window_seconds` of wall clock. `frame_rate` is
    the video frames ffmpeg counted per second of wall clock across the same window, None when
    it counted none: at twice real time, twice the channel's frame rate is video read too fast
    and the channel's own rate is video stamped at the wrong speed (dev/changelog/1916).
    `progress` is ffmpeg's last progress line at the verdict, '' when it printed none."""
    ratio: float
    window_seconds: float
    frame_rate: Optional[float] = None
    progress: str = ''


def fast_replay_reader(path):
    """The `replayed_since(anchor, until)` a FastDeliveryCheck takes, reading the live spool at
    `path`: what reconnects added past the window's anchor, scanned as far back as a fast
    window's lines reach (REPLAY_SCAN_MAX_BYTES)."""
    return lambda anchor, _until: read_replay_seconds_since(path, anchor)


class FastDeliveryCheck:
    """One stream's fast-delivery judge: a feed delivering program faster than real time for a
    whole window is a provider re-serving its own buffer, not live content (dev/changelog/964).
    Feed it ffmpeg's content position each look; update() returns a FastDelivery once a full
    window has run at or over `ratio` with reconnect replays taken out (recording 32 read 1.61x
    raw and 1.0x without its 73 s of replay, dev/changelog/1423), else None. `explained` then
    holds (raw ratio, ratio net of replays, replayed seconds) when the raw window was over and
    the replays brought it under, for the caller to log.

    Blind under -re, which caps a read at real time: a paced reader can never trip it.

    A ratio of 0 or less disables it. reset() at every new ffmpeg, so a fresh connection's
    opening burst is never measured on its own."""

    def __init__(self, ratio: float, window_seconds: float):
        self.ratio = ratio
        self.window_seconds = window_seconds
        self._rate = DeliveryRateMonitor(window_seconds)
        self._frames = []  # (timestamp, video frame count), oldest first, pruned as _rate's are
        self.explained = None

    @property
    def enabled(self) -> bool:
        return bool(self.ratio) and self.ratio > 0

    def update(self, content_seconds, now=None, replayed_since=None,
               frames=None) -> Optional[FastDelivery]:
        """`frames` is ffmpeg's video frame count at this look (read_capture_frame_count), kept
        only as evidence for a verdict: it never decides one."""
        self.explained = None
        if not self.enabled:
            return None
        now = time.monotonic() if now is None else now
        if frames is not None:
            self._frames.append((now, frames))
            cutoff = now - self.window_seconds
            while len(self._frames) > 1 and self._frames[1][0] <= cutoff:
                self._frames.pop(0)
        observed = self._rate.update(content_seconds, now)
        if observed is None or observed < self.ratio:
            return None
        replayed = (replayed_since(self._rate.anchor_position(), self._rate.latest_position())
                    if replayed_since is not None else 0.0)
        own = self._rate.ratio_without(replayed) if replayed else observed
        if own is not None and own >= self.ratio:
            return FastDelivery(own, self.window_seconds, self._frame_rate())
        self.explained = (observed, own, replayed)
        return None

    def _frame_rate(self) -> Optional[float]:
        if len(self._frames) < 2:
            return None
        (first_at, first), (last_at, last) = self._frames[0], self._frames[-1]
        if last_at <= first_at or last < first:
            return None     # a count that went back is another ffmpeg's: nothing to say
        return (last - first) / (last_at - first_at)

    def reset(self):
        self._rate.reset()
        del self._frames[:]


def fast_delivery_settings(cfg: dict) -> tuple:
    """(ratio, window seconds) for FastDeliveryCheck, from watchdog.fast_delivery_*: one pair of
    settings for recordings and IPTV output plays alike."""
    w = cfg.get('watchdog') or {}
    return (float(w.get('fast_delivery_ratio') or 0),
            float(w.get('fast_delivery_window_seconds') or 120))


def fast_delivery_detail(verdict: FastDelivery) -> str:
    """What a fast-delivery verdict measured, in the same words on a recording and a play."""
    said = (f'the feed delivered video at {verdict.ratio:.2f}x real time for '
            f'{verdict.window_seconds:.0f}s straight')
    if verdict.frame_rate is not None:
        # The measured rate alone: frames per second of program would be a figure worked out
        # from two readings, and these sentences carry readings only (dev/changelog/964).
        said += f', {verdict.frame_rate:.1f} video frames a second'
    return said


def fast_delivery_evidence(verdict: FastDelivery) -> dict:
    """A fast-delivery verdict as the `extra` of the event or line that records it: the same
    keys on a recording and a play. Only what was measured."""
    out = {'ratio': round(verdict.ratio, 2), 'window_seconds': round(verdict.window_seconds, 1)}
    if verdict.frame_rate is not None:
        out['frame_rate'] = round(verdict.frame_rate, 1)
    if verdict.progress:
        out['ffmpeg_progress'] = verdict.progress
    return out


_PROGRESS_LINE_RE = re.compile(r'frame=[^\r\n]*')


def read_capture_progress_line(path, max_bytes: int = STDERR_TAIL_MAX_BYTES) -> str:
    """ffmpeg's newest progress line (frame=, fps=, time=, speed=) from its LIVE stderr spool,
    '' when the spool cannot be read or holds none. A file read, as its siblings are."""
    raw = _read_spool_end(path, max_bytes)
    if raw is None:
        return ''
    lines = _PROGRESS_LINE_RE.findall(raw.decode('utf-8', errors='replace'))
    return ' '.join(lines[-1].split()) if lines else ''


_STREAM_LINE_RE = re.compile(r'^\s*(?:Input #\d|Output #\d|Duration:|Stream #\d)')
# To the end of the line: a head read can end inside the address, before its closing quote.
_INPUT_FROM_RE = re.compile(r"from '.*")
#: How much of a spool's head read_capture_stream_lines reads: ffmpeg's banner and the input's
#: description come first and fit in a few KB.
STREAM_LINES_MAX_BYTES = 32768


def read_capture_stream_lines(path, max_bytes: int = STREAM_LINES_MAX_BYTES) -> list:
    """What ffmpeg said about its input and output streams when it opened them (the Input,
    Output, Duration and Stream lines at the head of its stderr spool: codec, size, the frame
    rate the stream declares), [] when the spool cannot be read or holds none yet. The input's
    address is cut from its line, since a stream URL carries the provider login."""
    if not path:
        return []
    try:
        with open(path, 'rb') as fh:
            raw = fh.read(max_bytes)
    except OSError:
        return []
    lines = []
    for line in raw.decode('utf-8', errors='replace').splitlines():
        line = strip_level_tag(line)
        if _STREAM_LINE_RE.match(line):
            lines.append(_INPUT_FROM_RE.sub("from '<stream address>'", line.rstrip()))
    return lines


# A line ffmpeg writes about something it met while running, as against its banner, the stream
# description and the progress lines: '[http @ 0x..] Will reconnect at ...', '[mpegts @ 0x..]
# Packet corrupt ...', '[vist#0:0/h264 @ 0x..] timestamp discontinuity ...'.
_MESSAGE_LINE_RE = re.compile(r'^\[[^\]]+\] ')
_ANY_ADDRESS_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^\s'\"]+", re.IGNORECASE)
#: How many of a spool's newest messages read_capture_messages keeps.
MESSAGES_KEPT = 20


def read_capture_messages(path, keep: int = MESSAGES_KEPT,
                          max_bytes: int = STDERR_SCAN_MAX_BYTES) -> dict:
    """What ffmpeg said while it ran, from its LIVE stderr spool: how many messages it wrote
    (a line starting '[component @ ...]'), how many of them were a reconnect
    (RECONNECT_MARKER), and the newest `keep`, every address in them cut, since a stream URL
    carries the provider login. A reconnect is answered with the provider's buffer again, so a
    feed that keeps reconnecting is sent old video faster than live (dev/changelog/1237).

    The last `max_bytes` of the spool, read once: `complete` is False when the spool is longer,
    so the counts are then a floor. A read-only view of the spool the live checks also read;
    never raises."""
    out = {'count': 0, 'reconnects': 0, 'lines': [], 'complete': True}
    raw = _read_spool_end(path, max_bytes)
    if raw is None:
        return out
    try:
        out['complete'] = os.path.getsize(path) <= max_bytes
    except OSError:
        pass
    lines = raw.decode('utf-8', errors='replace').replace('\r', '\n').split('\n')
    if not out['complete']:
        lines = lines[1:]  # the read began mid-line
    kept = []
    for line in lines:
        line = strip_level_tag(line.strip())
        if not _MESSAGE_LINE_RE.match(line):
            continue
        out['count'] += 1
        if RECONNECT_MARKER in line:
            out['reconnects'] += 1
        kept.append(_ANY_ADDRESS_RE.sub('<address>', line))
        del kept[:-keep]
    out['lines'] = kept
    return out


def video_frames_arrived(frames, path):
    """`frames` (read_capture_frame_count()'s reading of the spool at `path`), with 0 in place of
    None when the stream has no video at all: ffmpeg is writing progress lines, it listed the
    input's streams when it opened them, and none is a video. ffmpeg 7.1 prints no frame= for such
    a stream, so a count alone cannot tell it from a spool with nothing in it yet.

    What a VideoArrivalMonitor is fed on a recording and a play alike, so a channel that sends
    sound and no picture reads the same whether it declares a video track it never fills
    (frame=0) or declares none. ffmpeg 6.1 prints no frame= under a copy whatever the stream
    holds: its list names a video there, and the answer stays None, no opinion."""
    if frames is not None or read_capture_content_position(path) is None:
        return frames
    streams = []
    for line in read_capture_stream_lines(path):
        if line.startswith('Output #'):
            break
        if line.lstrip().startswith('Stream #'):
            streams.append(line)
    return 0 if streams and not any(' Video: ' in line for line in streams) else None


def no_picture_detail(seconds: float) -> str:
    """What a VideoArrivalMonitor measured on a stream that has sent no video frame at all, in
    the same words on a recording and a play."""
    return f'sound and no video frame at all for {seconds:.0f}s'


def video_stopped_detail(stopped_seconds: float) -> str:
    """What a VideoArrivalMonitor 'stopped' measured, in the same words on a recording and a
    play."""
    return (f'the video frame count stood still for {stopped_seconds:.0f}s while the rest of the '
            f'stream kept arriving')


def classify_placeholder_segment(content_seconds, wall_seconds, exit_code, proc_exited,
                                 factor) -> bool:
    """Was this connection the provider's finite "channel offline" clip rather than the channel?

    Pure, so the boundaries are testable without a capture. Both conditions are load-bearing
    and neither is sufficient alone (dev/changelog/957):

      * The RATIO - content seconds per second of wall clock - and deliberately never the
        byte count, which is what a reader reaches for first because the measured clip was
        the same 14,472,616 bytes every single time. It is the same size only because it is
        the same file; another provider's clip is another size, and detecting that number
        would fit this app to one upstream.
      * A CLEAN EOF - ffmpeg exiting 0 on its own. A live feed does not end; it is killed,
        or it errors. The measured legitimate fast segment is a buffer replay that prepends
        a roughly constant 13-29s at each connect, which on a short segment reaches ~6x and
        would trip a ratio test on its own - but it never exits 0, because the feed was
        still running when the watchdog killed it.

    The recorder measures the content from the finished segment's probe, the relay from its
    ffmpeg's last progress line; both ask this. A caller that could not measure the content
    passes None and gets False: an unreadable measurement means "not evaluated", never "it is
    the clip" (fail open - the old behavior keeps a real segment or a real play, and losing
    one to a probe hiccup is the one outcome worse than keeping a placeholder). Blind under
    -re, which plays the clip out at real time.
    """
    if not proc_exited or exit_code != 0:
        return False
    if not factor or factor <= 0:
        return False
    if content_seconds is None or wall_seconds is None:
        return False
    if content_seconds <= 0 or wall_seconds <= 0:
        return False
    return content_seconds > wall_seconds * factor


#: How much program a real feed may open with at once and not read as the offline clip
#: arriving. A provider opens a connection with 13 to 29 s of the channel in one burst
#: (dev/changelog/942, 997); this leaves half as much again over the largest measured.
OPENING_BURST_ALLOWANCE_SECONDS = 45.0


def arriving_like_placeholder(content_seconds, wall_seconds, factor) -> bool:
    """Is a connection that is still open sending program the way the provider's offline clip
    does: more than an opening burst and then `factor` times real time, the ratio
    classify_placeholder_segment() judges a finished connection by?

    Not a verdict: only the clean exit makes it the clip, and that is still asked of
    classify_placeholder_segment(). This is what lets a reader hold bytes back while the
    answer is a few seconds away, so the clip is not passed on before it is known for one
    (dev/docs/BUGS.md 2026-12-26). The measured clip is 600 s of program in 6 s, 100 times real
    time, and crosses this line 0.5 s in; a real feed's opening burst never reaches the
    allowance, and one that did would fall back under the line within seconds, since after the
    burst it arrives at real time. Pure. An unmeasured side is False, as it is there."""
    if not factor or factor <= 0:
        return False
    if content_seconds is None or wall_seconds is None:
        return False
    if content_seconds <= 0 or wall_seconds < 0:
        return False
    return content_seconds > OPENING_BURST_ALLOWANCE_SECONDS + wall_seconds * factor


#: How long after a connection's first bytes the rest of its opening may take to start.
_OPENING_PAUSE_SECONDS = 10.0


class ArrivalMeter:
    """arriving_like_placeholder() asked of one burst at any moment of a connection's life, not of
    the connection as a whole. A provider can hand over its offline clip hours in, to ffmpeg's own
    reconnect: 600 s of clip on two hours of program moves the whole run's average from 1.0x to
    1.2x real time, and says nothing (dev/docs/BUGS.md 2026-12-27).

    add() takes each arrival. A burst begins at the first arrival after which more than `factor`
    times real time has come in, and is over, however long it was, once real time at that rate
    has caught up with it, so a live feed starts a new one at nearly every arrival and its hours
    never count. A connection's first burst begins at its first byte, though that brought next to
    nothing and the rest came a moment later, so a clip that opens a channel is held whole.

    `since` is when the burst began, `content` the program it has brought, and `before` whatever
    the caller said stood just before its first arrival (a timestamp, a file's size). Pure except
    for the times it is handed."""

    def __init__(self):
        self.since: Optional[float] = None
        self.content = 0.0
        self.before = None
        self.let_go = False
        self._total = 0.0

    def add(self, seconds: float, now: float, factor: float, before=None,
            start: Optional[float] = None) -> bool:
        """Count `seconds` of program that arrived at `now`, or between `start` and `now` for a
        caller that looks only every few seconds. True while the burst arrives like the clip."""
        opening = (self._total < FLOW_STEP_MAX_SECONDS and self.since is not None
                   and now - self.since < _OPENING_PAUSE_SECONDS)
        if self.since is None or (not opening and self.content <= (now - self.since) * factor):
            self.since = now if start is None else start
            self.content, self.before, self.let_go = 0.0, before, False
        self.content += max(0.0, seconds)
        self._total += max(0.0, seconds)
        return not self.let_go and arriving_like_placeholder(self.content, now - self.since, factor)

    def give_up(self) -> None:
        """This burst is not to be suspected again. The next one is judged as usual."""
        self.let_go = True


#: Fewest video frames a second a channel is taken to send, for CaptureArrival.
_SLOWEST_FRAME_RATE = 24.0


class CaptureArrival:
    """ArrivalMeter for a recording, read from its ffmpeg's progress at each of the watchdog's
    looks: is the segment being written now ending in the provider's offline clip, and how big
    was its file before the clip? The relay reads the same thing from the bytes as they pass.

    ffmpeg's content position jumps with the stream's clock, so the program counted between two
    looks is never more than the video frames that arrived in them could fill. A stream with no
    video, or a spool that could not be read, is not judged."""

    def __init__(self, factor: float):
        self.factor = factor
        self.meter = ArrivalMeter()
        self.suspect = False
        self.began: Optional[BurstStart] = None     # last_burst_start(), once the process has exited
        self._last = None       # (time, content position, video frames, file size)

    def update(self, position, frames, size: int, now: Optional[float] = None,
               final: bool = False) -> bool:
        """One look. True while what is arriving comes in the way the clip does. A look that reads
        nothing leaves the answer as it was, but for the `final` one, after the process has exited:
        a file is cut on that answer, and one from an earlier look says nothing of how it ended."""
        if not self.factor or self.factor <= 0 or position is None or frames is None:
            if final:
                self.suspect = False
            return self.suspect
        now = time.monotonic() if now is None else now
        if self._last is not None:
            at, was, counted, held = self._last
            seconds = min(position - was, (frames - counted) / _SLOWEST_FRAME_RATE)
            self.suspect = self.meter.add(seconds, now, self.factor, before=held, start=at)
        self._last = (now, position, frames, size)
        return self.suspect


#: How often ffmpeg writes a progress line, and how much program between two of them is a burst: four
#: times real time. A pause in a burst is this many quiet lines at most.
_PROGRESS_EVERY_SECONDS = 0.5
_BURST_STEP_SECONDS = 2.0
_BURST_PAUSE_LINES = 4
#: Far more than the lines of a clip that arrives at 10 times real time (60 s of them, 12 KB), with
#: room for the warnings a bad feed writes between them.
_BURST_LOOKBACK_BYTES = 1 << 20
_PROGRESS_STEP_RE = re.compile(
    rb'frame=\s*(\d+)\s[^\r\n]*?size=\s*(\d+)[Kk]i?B\s+time=(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)')


class BurstStart(NamedTuple):
    """Where a capture's last burst of program began (last_burst_start())."""
    size: int           # bytes in the file by then
    steady: float       # seconds of program ahead of it that arrived at the pace of a live channel
    burst: float        # and seconds that arrived in bursts of their own

    @property
    def follows_channel(self) -> bool:
        """Whether what came ahead of the burst was the channel, and not a first piece of the same
        clip: only a live feed is seen arriving at real time, and one opens with no more than
        OPENING_BURST_ALLOWANCE_SECONDS at once."""
        return self.steady >= CHANNEL_AHEAD_SECONDS and self.burst <= OPENING_BURST_ALLOWANCE_SECONDS


#: How much of a channel must be seen arriving at real time ahead of the offline clip for a short
#: segment to be kept for it.
CHANNEL_AHEAD_SECONDS = 10.0


def last_burst_start(path) -> Optional[BurstStart]:
    """How big a finished capture's file was when the last burst of program began, in bytes, read
    from the progress lines ffmpeg left in its stderr spool twice a second: to the half second,
    where a poll of the file every few seconds leaves up to a minute of the burst ahead of its own
    mark (CaptureArrival), and what came ahead of it. None when the lines cannot be read, show no
    burst longer than a connection opens with, or do not reach back to where it began."""
    raw = _read_spool_end(path, _BURST_LOOKBACK_BYTES)
    if raw is None:
        return None
    lines = [(int(f), int(kib) * 1024, int(h) * 3600 + int(m) * 60 + float(s))
             for f, kib, h, m, s in _PROGRESS_STEP_RE.findall(raw)]
    steps = [(was[1], min(now[2] - was[2], (now[0] - was[0]) / _SLOWEST_FRAME_RATE))
             for was, now in zip(lines, lines[1:])]
    start, quiet, content = None, 0, 0.0
    for i in range(len(steps) - 1, -1, -1):
        if steps[i][1] >= _BURST_STEP_SECONDS:
            start, quiet, content = i, 0, content + steps[i][1]
        elif start is not None:
            quiet += 1
            if quiet > _BURST_PAUSE_LINES:
                break
    else:
        # Only quiet lines ahead of the burst say it began there, unless these are all the lines
        # there were: the channel then ran for less than the pause that would show it.
        if not start or len(raw) >= _BURST_LOOKBACK_BYTES:
            return None
    if content <= OPENING_BURST_ALLOWANCE_SECONDS:
        return None
    ahead = [max(0.0, step) for _size, step in steps[:start]]
    return BurstStart(steps[start][0], sum(s for s in ahead if s < _BURST_STEP_SECONDS),
                      sum(s for s in ahead if s >= _BURST_STEP_SECONDS))


def placeholder_detail(content_seconds: float, wall_seconds: float) -> str:
    """What a placeholder verdict measured, in the same words on a recording and a play."""
    return (f'{content_seconds:.1f}s of video arrived in {wall_seconds:.1f}s '
            f'({content_seconds / wall_seconds:.0f}x real time) and the feed closed by itself')


# ── Supervised ffmpeg runs ────────────────────────────────────────────────────────────
# A JOB THAT IS STILL ADVANCING IS NEVER KILLED. Two rules bound an ffmpeg whose total
# work is not knowable in advance, and neither of them is a whole-job deadline:
# `pre_output_timeout` bounds only the phase before the job produces its first output, and
# once it is producing, a no-growth stall budget is the sole authority.
#
# Both halves are needed and they are not interchangeable. Stall detection is gated on the
# job having produced *something*, because a badly-damaged source makes ffmpeg seek and
# analyze for minutes before muxing anything (dev/docs/BUGS.md 2026-07-24), so it cannot
# see a job that never starts - that is what the pre-output budget is for.
#
# The rule was settled for conversions in dev/changelog/865, after a fixed deadline killed
# a healthy 3.6h re-encode at elapsed 14,404s against a 14,400s number and the retry re-ran
# it from 0% twice more. It reached the concat in dev/changelog/947, after the same shape
# killed a 42.6 GB join at roughly the halfway mark while it was writing 71 MB/s - near
# line rate for that mount. Both callers share this one implementation rather than each
# owning a poll-and-kill loop (CLAUDE.md search-before-you-write).
#
# Neither rule is a reason to stop a job that is merely in the way: a supervised run that
# has to yield local resources is SIGSTOPped and continued rather than killed and re-run
# (dev/changelog/952), and both budgets stop with it.
#
# stderr goes to a real FILE, never a pipe: nothing drains a pipe inside a poll loop, and
# an undrained 64KB pipe buffer once deadlocked every recording in this app at ~7.8 minutes
# (CLAUDE.md subprocess-discipline, dev/changelog/430).

# What a supervised run watches to decide it is still advancing.
#   'out_time' - the encoded output TIMESTAMP, from ffmpeg's own -progress file. What a
#                conversion watches: an encode's output file can sit still while the muxer
#                buffers, so bytes are the noisier signal there.
#   'size'     - bytes written to the output file. What a stream copy (the concat) watches:
#                writing bytes is the entire job, a byte count cannot go backwards the way
#                a concat-demuxer timestamp can under +genpts, and throughput is the figure
#                that proved the killed join was healthy.
PROGRESS_SIGNALS = ('out_time', 'size')

_SIGNAL_NOUN = {'out_time': 'output', 'size': 'the output file'}

#: Every `scratch_prefix` a supervised run may use: the mp4/mkv conversion, the segment
#: join (dev/changelog/947), the re-mux that salvages a killed part and the assembly of those
#: parts (dev/changelog/955). Spelled once, here, because two reapers match the files - this
#: module's own stale reap on the next attempt, and recorder.recording_disk_paths() on a
#: delete - and a prefix only one of them knew about would be reaped by the first and left
#: on disk forever by the second. supervise_ffmpeg() refuses a prefix outside this tuple.
SCRATCH_PREFIXES = ('conv', 'concat', 'part', 'join')


def scratch_file_paths(scratch_dir: str, prefix: str, key) -> list:
    """Every progress and stderr scratch file a supervised run under `prefix` could have
    left for `key` in `scratch_dir`: the per-attempt tokened names found on disk, plus the
    two untokened names an older build wrote. Listed per key, never as a bare f'{key}*'
    glob, which would let id 6 match id 64's files."""
    return (glob.glob(os.path.join(scratch_dir, f'.{prefix}-progress-{key}-*.txt'))
            + glob.glob(os.path.join(scratch_dir, f'.{prefix}-stderr-{key}-*.log'))
            + [os.path.join(scratch_dir, f'.{prefix}-progress-{key}.txt'),
               os.path.join(scratch_dir, f'.{prefix}-stderr-{key}.log')])


def concat_list_line(path: str) -> str:
    """One `file '...'` line for ffmpeg's concat demuxer. The demuxer reads the quoted
    value with shell-style quoting, so a single quote inside the path has to close the
    quote, escape the character and reopen it (`'\\''`) - written bare, the path is cut at
    the quote and the join fails on a file that does not exist. A recording name cannot
    carry one, but the configured output directory can, and every path in a list starts
    with it. Measured with ffmpeg 7.1 (dev/changelog/1244)."""
    return "file '" + path.replace("'", "'\\''") + "'\n"


def write_concat_list(paths, *, prefix: str, header: str = '') -> str:
    """Write a concat-demuxer list naming `paths`, in order, to a fresh temp file and
    return its path. The caller unlinks it when the run is over. One writer for the join
    and the part assembly, so the quoting above cannot be right in one and wrong in the
    other. `header` goes first, for the directives join_layout.concat_stream_lines() writes."""
    fd, list_path = tempfile.mkstemp(prefix=prefix, suffix='.txt')
    with os.fdopen(fd, 'w') as fh:
        fh.write(header)
        for p in paths:
            fh.write(concat_list_line(p))
    return list_path


class SupervisedRun:
    """Outcome of one supervised ffmpeg run.

    `reason` is 'success', 'died', 'stalled', 'no_output' or 'timeout'. 'no_output' is the
    pre-output budget expiring; 'timeout' is reachable only when stall detection has been
    switched off, which is the one case where nothing else is watching liveness at all.

    There is no reason for "yielded to something else": a supervised run that steps aside is
    SUSPENDED and continued (see suspend_check), so it ends exactly once, on its own terms.

    `out_time` is how far into the job ffmpeg had got when it ended - callers that restart
    compare it across attempts, because a defect in the source stops every attempt at the
    same offset and starting over cannot get past it.
    """

    def __init__(self, reason, *, returncode=None, error_msg=None, out_time=0.0, size=0,
                 stalled_for=None):
        self.reason = reason
        self.returncode = returncode
        self.error_msg = error_msg
        self.out_time = out_time
        self.size = size
        self.stalled_for = stalled_for

    @property
    def success(self) -> bool:
        return self.reason == 'success'


def read_progress_tail(progress_path):
    """Parse ffmpeg's -progress file, returning the latest value of each key it emits in
    repeating key=value blocks. Returns (out_time_us:int|None, total_size:int|None,
    done:bool). Missing/unreadable file yields (None, None, False)."""
    out_time_us = None
    total_size = None
    done = False
    try:
        with open(progress_path, 'r') as fh:
            for line in fh:
                line = line.strip()
                if '=' not in line:
                    continue
                key, _, val = line.partition('=')
                if key == 'out_time_us':
                    try:
                        out_time_us = int(val)
                    except ValueError:
                        pass
                elif key == 'total_size':
                    try:
                        total_size = int(val)
                    except ValueError:
                        pass
                elif key == 'progress':
                    done = (val == 'end')
    except OSError:
        return None, None, False
    return out_time_us, total_size, done


def supervise_ffmpeg(cmd, output_path, *, scratch_prefix, scratch_key, interval,
                     pre_output_timeout, stall_seconds, progress_signal='out_time',
                     noun='job', label='ffmpeg', on_spawn=None, on_progress=None,
                     suspend_check=None, on_suspend=None, on_resume=None,
                     on_exit=None, level_tags=False) -> SupervisedRun:
    """Spawn one ffmpeg and supervise it under the two rules above. Returns a SupervisedRun.

    `noun` ('conversion', 'concat') spells the user-facing error text; `label` prefixes the
    log lines. The hooks keep the caller's own concerns out of here: `on_spawn(proc)`
    registers the child in whatever live registry the caller owns, `on_progress(wall,
    out_time, size)` publishes a tick, and `on_exit(stderr_path, returncode)` fires after
    the loop while the stderr spool still exists, for anything the caller wants to derive
    from it. `level_tags` has ffmpeg write each line's severity (STDERR_LEVEL_ARGS), which
    is what lets that hook tell an error line from the banner (iter_stderr_error_lines).

    SUSPENSION. `suspend_check(wall, out_time, size)` returns None to keep running, or a
    short reason string to have the child SIGSTOPped until a later call returns None again -
    that is how a conversion steps aside for a recording without losing the hours it has
    already encoded (dev/changelog/952). `on_suspend(reason)` and `on_resume()` fire on the
    transitions, once each. **Every clock this function keeps stops while the child is
    stopped**: the stall budget, the pre-output budget and the elapsed `wall` handed to the
    hooks all exclude suspended time. That is not a nicety - a stopped child by definition
    stops advancing, so a running stall clock would kill it at `stall_seconds` and destroy
    exactly the work suspension exists to keep.

    The ffmpeg spawn is a non-idempotent side effect, so no caller may wrap this in a
    retry_on_locked closure (CLAUDE.md). The child is terminated on every exit path - and
    terminate_or_kill() continues a suspended child first, so a suspended run is torn down
    like any other.
    """
    if progress_signal not in PROGRESS_SIGNALS:
        raise ValueError(f'unknown progress_signal {progress_signal!r}')
    if scratch_prefix not in SCRATCH_PREFIXES:
        raise ValueError(f'unknown scratch_prefix {scratch_prefix!r} - add it to SCRATCH_PREFIXES '
                         'so a delete can reap what it leaves behind')

    # Scratch (-progress + stderr tail) sits alongside the output file - both are tiny (KB),
    # and this keeps them inside whatever dir the output lives in rather than a hardcoded
    # /dvr/tmp (which would escape a test sandbox).
    #
    # The filename carries a per-attempt token, and leftovers from earlier attempts are
    # reaped below, because the poll loop reads the progress file on its FIRST pass -
    # milliseconds after Popen, inside the ~0.25s window before ffmpeg truncates it. On a
    # fixed filename that read returns the previous attempt's out_time, GrowthMonitor
    # latches it as a high-water mark the new attempt can never beat, and the job is killed
    # as stalled at exactly stall_seconds. A shutdown mid-run skips the finally-block
    # unlink, so stale files are routine. See dev/docs/BUGS.md 2026-07-23.
    scratch_dir = os.path.dirname(output_path) or '.'
    for stale in scratch_file_paths(scratch_dir, scratch_prefix, scratch_key):
        try:
            os.unlink(stale)
        except OSError:
            pass  # best-effort reap; the unique token below is what actually guarantees safety
    token = uuid.uuid4().hex[:8]
    progress_path = os.path.join(scratch_dir, f'.{scratch_prefix}-progress-{scratch_key}-{token}.txt')
    stderr_path = os.path.join(scratch_dir, f'.{scratch_prefix}-stderr-{scratch_key}-{token}.log')

    # -nostdin: never block on a tty. -progress: machine-readable stats to a file.
    # -stats_period sets how often ffmpeg writes them.
    full_cmd = cmd[:1] + ['-nostdin'] + (STDERR_LEVEL_ARGS if level_tags else []) + cmd[1:]
    # Insert -progress/-stats_period just before the output path (last arg).
    full_cmd = full_cmd[:-1] + ['-progress', progress_path, '-stats_period', str(interval)] + full_cmd[-1:]

    started = time.monotonic()
    stderr_fh = open(stderr_path, 'wb')
    proc = subprocess.Popen(full_cmd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=stderr_fh)

    growth = GrowthMonitor()
    # Latched the first time the progress signal moves past 0, and never cleared: the
    # pre-output budget is spent once and does not come back if ffmpeg later pauses. A pause
    # after output has started is a stall, and stall_seconds is what judges it.
    output_started = False
    last_mark = 0
    stall_watching = bool(stall_seconds and stall_seconds > 0)
    long_run_noted = False
    # Suspension bookkeeping. `suspended_since` is the monotonic instant the child was
    # stopped (None while it is running) and `suspended_total` is how much of the elapsed
    # wall clock has been spent stopped - every budget below reads the difference, so no
    # clock advances while the child is not.
    suspended_since = None
    suspended_total = 0.0
    result = None
    try:
        if on_spawn is not None:
            on_spawn(proc)
        while True:
            finished = proc.poll() is not None
            now = time.monotonic()
            paused_now = (now - suspended_since) if suspended_since is not None else 0.0
            wall = now - started - suspended_total - paused_now

            out_time_us, total_size, _done = read_progress_tail(progress_path)
            try:
                size = os.path.getsize(output_path)
            except OSError:
                size = 0
            if total_size:
                size = max(size, total_size)
            out_time = (out_time_us / 1e6) if out_time_us else 0.0

            # Nothing moves while the child is stopped, so a tick per poll would publish the
            # same numbers for hours. The tick taken on the way INTO suspension is the last
            # one, and it is the state the pause froze at. A suspended child that has
            # nevertheless finished was killed from outside (a cancel, a shutdown), and that
            # final tick is still published.
            if on_progress is not None and (suspended_since is None or finished):
                on_progress(wall, out_time, size)

            if finished:
                rc = proc.returncode
                if rc == 0:
                    result = SupervisedRun('success', returncode=rc, out_time=out_time, size=size)
                else:
                    result = SupervisedRun(
                        'died', returncode=rc, out_time=out_time, size=size,
                        error_msg=read_stderr_tail(stderr_path) or f'ffmpeg exited {rc}')
                break

            if suspend_check is not None:
                reason = suspend_check(wall, out_time, size)
                if reason is not None and suspended_since is None:
                    if suspend_process(proc):
                        suspended_since = now
                        log.info('%s suspended after %.0fs: %s', label, wall, reason)
                        if on_suspend is not None:
                            on_suspend(reason)
                elif reason is None and suspended_since is not None:
                    resume_process(proc)
                    paused_for = now - suspended_since
                    suspended_total += paused_for
                    suspended_since = None
                    # The stall clock restarts from now rather than counting the pause: the
                    # child has had no opportunity to advance, so anything it accumulated
                    # before being stopped would be charged against work it could not do.
                    growth.reset()
                    log.info('%s resumed after %.0fs suspended', label, paused_for)
                    if on_resume is not None:
                        on_resume()

            if suspended_since is not None:
                # Every budget below is skipped, not merely reset: a stopped child cannot
                # advance, produce first output, or exit, so each of them would be judging it
                # on work it was told not to do.
                time.sleep(interval)
                continue

            mark = (out_time_us or 0) if progress_signal == 'out_time' else (size or 0)
            if mark > 0:
                output_started = True
                last_mark = mark

            if stall_watching and output_started:
                # last_mark, not the value just read: a poll can legitimately read nothing
                # back while ffmpeg truncates and rewrites its -progress file, and the
                # monitor must see the high-water mark rather than a None. Feeding the last
                # known value (not skipping the update) is deliberate - it keeps the stall
                # clock running through an unreadable stretch, so a hung ffmpeg whose
                # progress file has gone quiet is still caught rather than running forever.
                stalled_for = growth.update(last_mark)
                if stalled_for >= stall_seconds:
                    log.warning('%s stalled for %.0fs (%s stopped advancing) - killing',
                                label, stalled_for, _SIGNAL_NOUN[progress_signal])
                    terminate_or_kill(proc, hard=True)
                    result = SupervisedRun(
                        'stalled', out_time=out_time, size=size, stalled_for=stalled_for,
                        error_msg=f'No {noun} progress for {int(stalled_for)}s')
                    break

            if not output_started and wall >= pre_output_timeout:
                log.warning('%s produced no output in %ss - killing', label, pre_output_timeout)
                terminate_or_kill(proc, hard=True)
                result = SupervisedRun(
                    'no_output', out_time=out_time, size=size,
                    error_msg=f'{noun.capitalize()} produced no output in {pre_output_timeout}s')
                break

            # Once output is advancing there is no upper bound - EXCEPT when the operator has
            # turned stall detection off, which leaves nothing watching liveness at all. The
            # old wall clock stands in for it there, the same way run_probe_until_stalled
            # falls back to one when /proc offers no progress signal. Never widen this to the
            # stall_seconds>0 case: that reinstates the deadline this function exists to remove.
            if output_started and not stall_watching and wall >= pre_output_timeout:
                log.warning('%s exceeded %ss with stall detection disabled - killing',
                            label, pre_output_timeout)
                terminate_or_kill(proc, hard=True)
                result = SupervisedRun(
                    'timeout', out_time=out_time, size=size,
                    error_msg=f'{noun.capitalize()} ran {pre_output_timeout}s with '
                              f'stall detection disabled')
                break

            # A job outliving what used to be its whole budget is now routine, so it is said
            # out loud once rather than left as an unexplained multi-hour gap in the log.
            if output_started and stall_watching and not long_run_noted and wall >= pre_output_timeout:
                long_run_noted = True
                log.info('%s has run %.0fs and is still advancing (%s written) - no deadline '
                         'applies while it progresses', label, wall, size)

            time.sleep(interval)
    finally:
        terminate_or_kill(proc)
        stderr_fh.close()
        if on_exit is not None:
            on_exit(stderr_path, proc.returncode)
        for p in (progress_path, stderr_path):
            try:
                os.unlink(p)
            except OSError:
                pass  # best-effort scratch cleanup

    return result
