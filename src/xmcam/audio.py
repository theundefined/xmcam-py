"""Speaker and microphone access over DVRIP.

Two independent paths, both verified live on XM530 firmware:

* **Talk** (``OPTalk``) plays sound through the camera speaker. ``Claim`` is msgid
  1434, ``Start``/``Stop`` are msgid 1430, our audio goes out as msgid 1432 and the
  camera streams its microphone back as msgid 1433 for as long as the talk is open.
* **Listen** (``OPMonitor``) reads the microphone from the live stream (claim 1413,
  start 1410, media 1412). It does not occupy the speaker.

Audio is G.711 A-law, 8 kHz, mono in both directions. Each audio packet is an XM
``0xFA`` frame: ``00 00 01 FA``, codec 14, rate code 2, u16 length, then 320 bytes
(40 ms). The camera accepts a single talk session at a time.

Everything here is blocking; run it in a thread from async code.
"""

from __future__ import annotations

import socket
import struct
import subprocess
import threading
import time
import wave
from typing import Callable, Iterable, Iterator, List, Optional

from .dvrip import OK_CODES, DVRIPClient, ret_meaning
from .exceptions import AudioError, XMCamError, XMConnectionError
from .media import XmDemuxer

SAMPLE_RATE = 8000
FRAME_BYTES = 320
FRAME_SECONDS = FRAME_BYTES / SAMPLE_RATE

TALK_CLAIM_MSGID = 1434
TALK_CONTROL_MSGID = 1430
TALK_SEND_MSGID = 1432
TALK_RECV_MSGID = 1433
MONITOR_CLAIM_MSGID = 1413
MONITOR_CONTROL_MSGID = 1410
MONITOR_MEDIA_MSGID = 1412
KEEPALIVE_MSGID = 1006

_FRAME_HEADER = b"\x00\x00\x01\xfa" + struct.pack("<BBH", 14, 2, FRAME_BYTES)
_DVRIP_HEADER = struct.Struct("BB2xIIBBHI")
_SILENCE = b"\xd5"


# -- A-law ---------------------------------------------------------------------
def _alaw_decode(code: int) -> int:
    code ^= 0x55
    exponent = (code >> 4) & 7
    value = ((code & 0x0F) << 4) + 8
    if exponent:
        value = (value + 0x100) << (exponent - 1)
    return value if code & 0x80 else -value


def _alaw_encode(sample: int) -> int:
    mask = 0xD5 if sample >= 0 else 0x55
    magnitude = min(abs(sample), 32767) >> 3
    exponent = max(magnitude.bit_length() - 5, 0)
    # Segments 0 and 1 share the same step size.
    mantissa = (magnitude >> max(exponent, 1)) & 0x0F
    return ((exponent << 4) | mantissa) ^ mask


_DECODED = [_alaw_decode(code) for code in range(256)]


def gain_table(gain: float) -> bytes:
    """Translation table for ``bytes.translate`` that scales A-law audio by *gain*."""
    if gain <= 0:
        return _SILENCE * 256
    if gain == 1:
        return bytes(range(256))
    return bytes(_alaw_encode(int(value * gain)) for value in _DECODED)


def alaw_to_pcm16(data: bytes) -> bytes:
    """Decode A-law to signed 16-bit little-endian PCM."""
    return struct.pack(f"<{len(data)}h", *(_DECODED[b] for b in data))


# -- speaker -------------------------------------------------------------------
class TalkSession:
    """An open talk channel: send A-law frames to the camera speaker.

    The camera pushes microphone audio during the whole session. A background
    thread drains it (otherwise the TCP window fills up) and hands it to
    *on_microphone* when given.
    """

    def __init__(self, cam: DVRIPClient, on_microphone: Optional[Callable[[bytes], None]] = None) -> None:
        self.cam = cam
        self.on_microphone = on_microphone
        self._reader: Optional[threading.Thread] = None
        self._closing = False
        self._lost = False
        self._next_keepalive = 0.0

    def _body(self, action: str) -> dict:
        audio_format = {"BitRate": 128, "EncodeType": "G711_ALAW", "SampleBit": 16, "SampleRate": SAMPLE_RATE}
        return {
            "Name": "OPTalk",
            "SessionID": self.cam.session_hex,
            "OPTalk": {"Action": action, "AudioFormat": audio_format},
        }

    def __enter__(self) -> "TalkSession":
        # One connection per talk: a claimed channel is only surely released by closing it.
        if not self.cam.relogin():
            raise AudioError(f"login failed: {ret_meaning(self.cam.last_login_ret)}")
        try:
            ret = (self.cam.send(TALK_CLAIM_MSGID, self._body("Claim")) or {}).get("Ret")
            if ret not in OK_CODES:
                hint = " (another talk session is active)" if ret == 103 else ""
                raise AudioError(f"OPTalk Claim failed: Ret={ret}{hint}")
            self.cam.send(TALK_CONTROL_MSGID, self._body("Start"), wait_response=False)
        except BaseException:
            self.cam.close()
            raise
        self._next_keepalive = time.monotonic() + self._keepalive_interval
        self._reader = threading.Thread(target=self._drain, name="xmcam-talk-reader", daemon=True)
        self._reader.start()
        return self

    def __exit__(self, *exc) -> None:
        self._closing = True
        sock = self.cam.socket
        try:
            self.cam.send(TALK_CONTROL_MSGID, self._body("Stop"), wait_response=False)
            if sock is not None:
                sock.shutdown(socket.SHUT_WR)
        except (XMCamError, OSError):
            pass
        if self._reader is not None:
            self._reader.join(1)
        self.cam.close()

    @property
    def _keepalive_interval(self) -> float:
        return max(5.0, self.cam.alive_time / 3)

    def _drain(self) -> None:
        sock = self.cam.socket
        assert sock is not None
        buf = bytearray()
        try:
            while not self._closing:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 20:
                    *_rest, msgid, length = _DVRIP_HEADER.unpack_from(buf)
                    if len(buf) < 20 + length:
                        break
                    if msgid == TALK_RECV_MSGID and self.on_microphone is not None:
                        self.on_microphone(bytes(buf[28 : 20 + length]))
                    del buf[: 20 + length]
        except (OSError, ValueError):
            pass
        finally:
            self._lost = True

    def send_frame(self, alaw: bytes) -> None:
        """Send one 40 ms frame (padded with silence when short). Pacing is up to the caller."""
        if self._lost:
            raise XMConnectionError("the camera closed the talk session")
        now = time.monotonic()
        if now >= self._next_keepalive:
            self._next_keepalive = now + self._keepalive_interval
            body = {"Name": "KeepAlive", "SessionID": self.cam.session_hex}
            self.cam.send(KEEPALIVE_MSGID, body, wait_response=False)
        self.cam.send_binary(TALK_SEND_MSGID, _FRAME_HEADER + alaw.ljust(FRAME_BYTES, _SILENCE))


def play_alaw(
    cam: DVRIPClient,
    chunks: Iterable[bytes],
    stop: Optional[threading.Event] = None,
    gain: Callable[[], float] = lambda: 1.0,
    on_start: Optional[Callable[[], None]] = None,
    lead: float = 0.2,
) -> float:
    """Play A-law audio through the speaker in real time; return the seconds played.

    :param chunks: A-law bytes in chunks of any size (e.g. from :func:`ffmpeg_alaw`).
    :param stop: set it from another thread to end playback early.
    :param gain: read before every frame, so the volume can change while playing.
    :param on_start: called when the first frame is about to be sent.
    :param lead: seconds sent ahead of real time, to ride out network jitter.
    """
    stop = stop or threading.Event()
    frames = _reframe(chunks)
    # Wait for the source before claiming the speaker, so a dead URL never opens it.
    first = next(frames, None)
    if first is None or stop.is_set():
        return 0.0
    sent = 0
    level, table = None, b""
    with TalkSession(cam) as talk:
        if on_start is not None:
            on_start()
        started = time.monotonic()
        frame: Optional[bytes] = first
        while frame is not None and not stop.is_set():
            now_level = gain()
            if now_level != level:
                level, table = now_level, gain_table(now_level)
            talk.send_frame(frame.translate(table))
            sent += 1
            ahead = started + sent * FRAME_SECONDS - lead - time.monotonic()
            if ahead > 0:
                stop.wait(ahead)
            elif ahead < -0.5:
                started -= ahead  # the source stalled: do not rush the backlog into the camera
            frame = next(frames, None)
        if not stop.is_set():
            # Silence pushes the tail out of the camera buffer before Stop cuts it.
            for _ in range(5):
                talk.send_frame(b"")
            stop.wait(lead + 0.3)
    return sent * FRAME_SECONDS


def _reframe(chunks: Iterable[bytes]) -> Iterator[bytes]:
    buf = bytearray()
    for chunk in chunks:
        buf += chunk
        while len(buf) >= FRAME_BYTES:
            yield bytes(buf[:FRAME_BYTES])
            del buf[:FRAME_BYTES]
    if buf:
        yield bytes(buf)


class ffmpeg_alaw:  # noqa: N801 - used like a function
    """Iterate over *source* (file or URL) decoded by ffmpeg to 8 kHz mono A-law.

    Call :meth:`close` from another thread to abort a blocked read. When ffmpeg
    fails before producing any audio, iteration raises :class:`AudioError`.
    """

    def __init__(self, source: str, ffmpeg: str = "ffmpeg") -> None:
        cmd: List[str] = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", source]
        cmd += ["-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "alaw", "pipe:1"]
        self._closed = False
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise AudioError(f"cannot run ffmpeg: {exc}") from exc

    def __iter__(self) -> Iterator[bytes]:
        assert self._proc.stdout is not None
        got_audio = False
        try:
            while True:
                chunk = self._proc.stdout.read(FRAME_BYTES)
                if not chunk:
                    break
                got_audio = True
                yield chunk
            code = self._proc.wait()
            if code and not got_audio and not self._closed:
                raise AudioError(f"ffmpeg could not decode the source (exit code {code})")
        finally:
            self.close()

    def close(self) -> None:
        """Stop ffmpeg. Safe to call repeatedly and from any thread."""
        self._closed = True
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()


# -- microphone ----------------------------------------------------------------
def iter_microphone(
    cam: DVRIPClient, stop: Optional[threading.Event] = None, channel: int = 0, stream: str = "Extra1"
) -> Iterator[bytes]:
    """Yield microphone audio (A-law) from the live stream until *stop* is set."""
    if not cam.relogin():
        raise AudioError(f"login failed: {ret_meaning(cam.last_login_ret)}")
    parameter = {"Channel": channel, "CombinMode": "NONE", "StreamType": stream, "TransMode": "TCP"}

    def body(action: str) -> dict:
        monitor = {"Action": action, "Parameter": parameter}
        return {"Name": "OPMonitor", "SessionID": cam.session_hex, "OPMonitor": monitor}

    try:
        ret = (cam.send(MONITOR_CLAIM_MSGID, body("Claim")) or {}).get("Ret")
        if ret not in OK_CODES:
            raise AudioError(f"OPMonitor Claim failed: Ret={ret}")
        cam.send(MONITOR_CONTROL_MSGID, body("Start"), wait_response=False)
        demuxer = XmDemuxer()
        while stop is None or not stop.is_set():
            msgid, payload = cam.read_frame()
            if msgid is None:
                raise XMConnectionError("the live stream ended")
            if msgid == MONITOR_MEDIA_MSGID and payload:
                _video, audio = demuxer.feed(payload)
                if audio:
                    yield audio
    finally:
        cam.close()


def record_wav(
    cam: DVRIPClient, out_path, seconds: float, stop: Optional[threading.Event] = None, stream: str = "Extra1"
) -> float:
    """Record the camera microphone to a 16-bit WAV file; return its length in seconds."""
    wanted = int(seconds * SAMPLE_RATE)
    written = 0
    source = iter_microphone(cam, stop, stream=stream)
    try:
        first = next(source, None)  # fail before creating an empty file
        if first is None:
            return 0.0
        with wave.open(str(out_path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(SAMPLE_RATE)
            chunk: Optional[bytes] = first
            while chunk is not None:
                chunk = chunk[: wanted - written]
                out.writeframes(alaw_to_pcm16(chunk))
                written += len(chunk)
                if written >= wanted:
                    break
                chunk = next(source, None)
    finally:
        source.close()  # type: ignore[attr-defined]
    return written / SAMPLE_RATE
