from datetime import datetime

import pytest
from conftest import build_frame, json_frame

from xmcam.dvrip import DVRIPClient
from xmcam.exceptions import DownloadError, XMCamError, XMConnectionError
from xmcam.models import Recording
from xmcam.playback import MEDIA_MSGID, download_recording, iter_recording

REC = Recording(
    filename="/idea0/2026-11-10/001/00.00.00-00.05.00[R].h264",
    begin_time=datetime(2026, 11, 10, 0, 0, 0),
    end_time=datetime(2026, 11, 10, 0, 5, 0),
    raw={"BeginTime": "2026-11-10 00:00:00", "EndTime": "2026-11-10 00:05:00"},
)


def _cam(factory, inbound):
    sock = factory(inbound)
    cam = DVRIPClient("192.0.2.10")
    cam.connect()
    cam.session = 0xAB
    return cam, sock


def test_download(fake_socket_factory, tmp_path):
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"AAAA") + build_frame(1426, b"BBBB")
    cam, sock = _cam(fake_socket_factory, inbound)
    seen = []
    out = tmp_path / "out.xmraw"
    n = download_recording(cam, REC, out, progress=seen.append)
    assert n == 8
    assert out.read_bytes() == b"AAAABBBB"
    assert seen == [4, 8]
    sent = bytes(sock.sent)
    assert b"Claim" in sent and b"DownloadStart" in sent and b"Stop" in sent
    assert b"0x000000AB" in sent
    assert b"ByName" in sent


def test_non_media_ignored(fake_socket_factory, tmp_path):
    inbound = (
        json_frame(1425, {"Ret": 100})
        + build_frame(1426, b"AAAA")
        + build_frame(1400, b"ctrl")
        + build_frame(1426, b"BBBB")
    )
    cam, _ = _cam(fake_socket_factory, inbound)
    out = tmp_path / "o.bin"
    assert download_recording(cam, REC, out) == 8
    assert out.read_bytes() == b"AAAABBBB"


def test_claim_busy(fake_socket_factory, tmp_path):
    cam, _ = _cam(fake_socket_factory, json_frame(1425, {"Ret": 103}))
    with pytest.raises(DownloadError, match="relogin"):
        download_recording(cam, REC, tmp_path / "x")


def test_iter_and_constants(fake_socket_factory):
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"ZZ")
    cam, _ = _cam(fake_socket_factory, inbound)
    assert list(iter_recording(cam, REC)) == [b"ZZ"]
    assert MEDIA_MSGID["DownloadStart"] == 1426


def _sized(length):
    return Recording(
        filename=REC.filename,
        begin_time=REC.begin_time,
        end_time=REC.end_time,
        length_bytes=length,
        raw=REC.raw,
    )


def test_stops_once_listed_length_is_received(fake_socket_factory, tmp_path):
    """The camera keeps the stream open after the last byte; don't wait for it to close."""
    inbound = (
        json_frame(1425, {"Ret": 100})
        + build_frame(1426, b"AAAA")
        + build_frame(1426, b"BBBB")
        + build_frame(1426, b"CCCC")
    )
    cam, sock = _cam(fake_socket_factory, inbound)
    out = tmp_path / "o.bin"
    assert download_recording(cam, _sized(8), out) == 8
    assert out.read_bytes() == b"AAAABBBB"
    assert b"Stop" in bytes(sock.sent)
    assert len(sock.inbound) > 0  # the third frame was never read


def test_stop_at_length_can_be_disabled(fake_socket_factory, tmp_path):
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"AAAA") + build_frame(1426, b"BBBB")
    cam, _ = _cam(fake_socket_factory, inbound)
    out = tmp_path / "o.bin"
    assert download_recording(cam, _sized(4), out, stop_at_length=False) == 8


def test_unknown_length_reads_until_stream_ends(fake_socket_factory, tmp_path):
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"AAAA") + build_frame(1426, b"BBBB")
    cam, _ = _cam(fake_socket_factory, inbound)
    assert download_recording(cam, _sized(0), tmp_path / "o.bin") == 8


def test_stream_ending_early_is_an_error(fake_socket_factory, tmp_path):
    """The connection dropped half-way: the file is truncated, which must not look like success."""
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"A" * 5000)
    cam, sock = _cam(fake_socket_factory, inbound)
    with pytest.raises(DownloadError, match="5000 of 10240 bytes"):
        download_recording(cam, _sized(10240), tmp_path / "o.bin")
    assert b"Stop" in bytes(sock.sent)


def test_listed_length_is_rounded_to_kilobytes(fake_socket_factory, tmp_path):
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"A" * 9300)
    cam, _ = _cam(fake_socket_factory, inbound)
    assert download_recording(cam, _sized(10240), tmp_path / "o.bin") == 9300


def test_stream_cut_inside_a_frame_is_an_error(fake_socket_factory, tmp_path):
    """Detected even when the listed length is unknown."""
    inbound = json_frame(1425, {"Ret": 100}) + build_frame(1426, b"A" * 1000)[:-300]
    cam, _ = _cam(fake_socket_factory, inbound)
    with pytest.raises(XMCamError, match="cut inside a frame"):
        download_recording(cam, _sized(0), tmp_path / "o.bin")


def test_connection_reset_is_an_xmcam_error(fake_socket_factory, tmp_path):
    cam, sock = _cam(fake_socket_factory, json_frame(1425, {"Ret": 100}) + build_frame(1426, b"AAAA"))
    plain_recv = sock.recv

    def recv(n):
        if not sock.inbound:
            raise ConnectionResetError("reset by peer")
        return plain_recv(n)

    sock.recv = recv
    with pytest.raises(XMConnectionError, match="reset by peer"):
        download_recording(cam, _sized(0), tmp_path / "o.bin")


@pytest.mark.parametrize("after_claim", [None, b""])
def test_failed_start_keeps_the_existing_file(fake_socket_factory, tmp_path, after_claim):
    """Claim refused, or no data at all: what an earlier attempt saved must survive."""
    out = tmp_path / "o.bin"
    out.write_bytes(b"EARLIER")
    ret = 103 if after_claim is None else 100
    cam, _ = _cam(fake_socket_factory, json_frame(1425, {"Ret": ret}) + (after_claim or b""))
    with pytest.raises(DownloadError):
        download_recording(cam, _sized(10240), out)
    assert out.read_bytes() == b"EARLIER"


def test_empty_stream_still_creates_an_empty_file(fake_socket_factory, tmp_path):
    cam, _ = _cam(fake_socket_factory, json_frame(1425, {"Ret": 100}))
    assert download_recording(cam, _sized(0), tmp_path / "o.bin") == 0
    assert (tmp_path / "o.bin").read_bytes() == b""
