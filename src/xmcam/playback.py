"""Download recordings via the DVRIP ``OPPlayBack`` command.

Verified sequence (XM530 firmware): ``Claim`` (msgid 1424) -> ``DownloadStart``
(msgid 1420, no reply awaited) -> media frames with msgid 1426 until the camera
closes the stream -> best-effort ``Stop``.
"""

from __future__ import annotations

from typing import Callable, Generator, Optional

from .dvrip import DVRIPClient, OK_CODES, ret_meaning
from .exceptions import DownloadError
from .models import TIME_FMT, Recording

CLAIM_MSGID = 1424
CONTROL_MSGID = 1420

#: msgid carried by media frames, per start action.
MEDIA_MSGID = {"DownloadStart": 1426, "Start": 1422}
DOWNLOAD_MEDIA_MSGID = MEDIA_MSGID["DownloadStart"]


def _is_truncated(received: int, expected: int) -> bool:
    """True if a stream that ended after *received* bytes is missing footage.

    The listed length matched the received bytes exactly on the tested cameras, but it
    is given in whole kilobytes, so allow for rounding (and up to 1% on long files).
    """
    return expected - received > max(1023, expected // 100)


def _times(rec: Recording) -> tuple:
    raw = rec.raw or {}
    start = raw.get("BeginTime") or (rec.begin_time.strftime(TIME_FMT) if rec.begin_time else None)
    end = raw.get("EndTime") or (rec.end_time.strftime(TIME_FMT) if rec.end_time else None)
    if not start or not end:
        raise DownloadError(f"recording {rec.filename!r} has no begin/end time")
    return start, end


def iter_recording(
    cam: DVRIPClient,
    recording: Recording,
    channel: int = 0,
    stream: str = "Main",
    idle_timeout: float = 20,
    stop_at_length: bool = True,
) -> Generator[bytes, None, None]:
    """Claim and start a download, yielding each media payload as it arrives.

    Ends as soon as the recording's listed ``length_bytes`` have been received
    (when *stop_at_length* is true and the length is known): the camera does not
    close the stream after the last byte, so waiting for that would cost the full
    *idle_timeout* (20 s) on every download. Otherwise it ends when the camera
    closes the stream or nothing arrives for *idle_timeout* seconds.
    ``Stop`` is sent in a ``finally`` block.

    Raises :class:`~xmcam.exceptions.DownloadError` if the stream ends well before the
    listed length (connection lost, camera stalled): the footage is then truncated.
    With ``stop_at_length=False`` the listed length is ignored altogether.
    """
    start, end = _times(recording)
    param = {
        "Channel": channel,
        "CombinMode": "NONE",
        "PlayMode": "ByName",
        "FileName": recording.filename,
        "StreamType": stream,
        "TransMode": "TCP",
        "Value": 0,
    }

    def body(action: str) -> dict:
        return {
            "Name": "OPPlayBack",
            "SessionID": cam.session_hex,
            "OPPlayBack": {"Action": action, "StartTime": start, "EndTime": end, "Parameter": param},
        }

    reply = cam.send(CLAIM_MSGID, body("Claim")) or {}
    ret = reply.get("Ret")
    if ret not in OK_CODES:
        hint = " (channel busy: relogin before the next file)" if ret == 103 else ""
        raise DownloadError(
            f"OPPlayBack Claim failed for {recording.filename} " f"(Ret={ret}: {ret_meaning(ret)}){hint}"
        )

    sock = cam.socket
    try:
        if sock is not None:
            sock.settimeout(idle_timeout)
        cam.send(CONTROL_MSGID, body("DownloadStart"), wait_response=False)
        expected = recording.length_bytes if stop_at_length else 0
        received = 0
        while True:
            msgid, payload = cam.read_frame()
            if msgid is None:
                if _is_truncated(received, expected):
                    raise DownloadError(
                        f"download of {recording.filename} ended early ({received} of {expected} bytes)"
                    )
                break
            if msgid == DOWNLOAD_MEDIA_MSGID and payload:
                received += len(payload)
                yield payload
                if expected > 0 and received >= expected:
                    break
    finally:
        try:
            cam.send(CONTROL_MSGID, body("Stop"), wait_response=False)
        except Exception:
            pass
        try:
            if cam.socket is not None:
                cam.socket.settimeout(cam.timeout)
        except Exception:
            pass


def download_recording(
    cam: DVRIPClient,
    recording: Recording,
    out_path,
    progress: Optional[Callable[[int], None]] = None,
    channel: int = 0,
    stream: str = "Main",
    idle_timeout: float = 20,
    stop_at_length: bool = True,
) -> int:
    """Download *recording* to *out_path*; return the number of bytes written.

    If the download breaks off, the error from :func:`iter_recording` is raised and the
    data received so far stays in *out_path*. An existing file is only overwritten once
    data arrives, so a refused download leaves it alone.
    """
    total = 0
    chunks = iter_recording(cam, recording, channel, stream, idle_timeout, stop_at_length)
    try:
        chunk = next(chunks, None)
        with open(out_path, "wb") as fh:
            while chunk is not None:
                fh.write(chunk)
                total += len(chunk)
                if progress is not None:
                    progress(total)
                chunk = next(chunks, None)
    finally:
        chunks.close()  # sends "Stop" also when writing the file failed
    return total
