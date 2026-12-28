import json
import struct
import subprocess
import threading
import wave

import pytest
from conftest import build_frame, json_frame

from xmcam import audio
from xmcam.dvrip import DVRIPClient
from xmcam.exceptions import AudioError

LOGIN_OK = json_frame(1001, {"Ret": 100, "SessionID": "0x00000007", "AliveInterval": 30})


def sent_frames(sock):
    data, out = bytes(sock.sent), []
    while data:
        *_x, msgid, length = struct.unpack_from("BB2xIIBBHI", data)
        out.append((msgid, data[20 : 20 + length]))
        data = data[20 + length :]
    return out


@pytest.fixture
def open_talk(monkeypatch):
    """The fake socket hits EOF at once; a real camera keeps the talk open."""
    monkeypatch.setattr(audio.TalkSession, "_drain", lambda self: None)
    monkeypatch.setattr(audio, "FRAME_SECONDS", 0.0)


def test_alaw_round_trip_is_identity():
    for code in range(256):
        assert audio._alaw_encode(audio._DECODED[code]) == code


def test_alaw_known_values():
    assert audio._DECODED[0xD5] == 8
    assert audio._DECODED[0x55] == -8
    assert audio._DECODED[0xAA] == 32256


def test_gain_table():
    assert audio.gain_table(1) == bytes(range(256))
    assert set(audio.gain_table(0)) == {0xD5}
    half = audio.gain_table(0.5)
    assert audio._DECODED[half[0xAA]] == pytest.approx(16128, rel=0.05)
    assert audio._DECODED[half[0x2A]] == pytest.approx(-16128, rel=0.05)


def test_play_sends_claim_start_audio_stop(fake_socket_factory, open_talk):
    sock = fake_socket_factory(LOGIN_OK + json_frame(1435, {"Ret": 100}))
    started = []
    chunks = [b"\x01" * 500, b"\x02" * 200]
    seconds = audio.play_alaw(DVRIPClient("h", password="p"), chunks, on_start=lambda: started.append(1), lead=0)
    frames = sent_frames(sock)
    assert [m for m, _ in frames[:3]] == [1000, 1434, 1430]
    assert json.loads(frames[1][1][:-2])["OPTalk"]["Action"] == "Claim"
    media = [p for m, p in frames if m == 1432]
    assert all(len(p) == 328 and p[:8] == b"\x00\x00\x01\xfa\x0e\x02\x40\x01" for p in media)
    assert media[0][8:] == b"\x01" * 320
    assert media[2][8:] == b"\x02" * 60 + b"\xd5" * 260
    assert json.loads(frames[-1][1][:-2])["OPTalk"]["Action"] == "Stop"
    assert started == [1] and seconds == 0.0 and sock.closed


def test_claim_refused(fake_socket_factory, open_talk):
    sock = fake_socket_factory(LOGIN_OK + json_frame(1435, {"Ret": 103}))
    with pytest.raises(AudioError, match="another talk session"):
        audio.play_alaw(DVRIPClient("h", password="p"), [b"\x01" * 320])
    assert sock.closed


def test_empty_source_never_connects(fake_socket_factory):
    sock = fake_socket_factory(b"")
    assert audio.play_alaw(DVRIPClient("h", password="p"), []) == 0.0
    assert not sock.sent


def test_stop_ends_playback(fake_socket_factory, open_talk):
    sock = fake_socket_factory(LOGIN_OK + json_frame(1435, {"Ret": 100}))
    stop = threading.Event()

    def endless():
        while True:
            yield b"\x01" * 320

    audio.play_alaw(DVRIPClient("h", password="p"), endless(), stop, on_start=stop.set)
    assert not [m for m, _ in sent_frames(sock) if m == 1432]


def test_drain_forwards_microphone(fake_socket_factory):
    fa = b"\x00\x00\x01\xfa\x0e\x02\x04\x00abcd"
    sock = fake_socket_factory(build_frame(1433, fa) + json_frame(1007, {"Ret": 100}) + build_frame(1433, fa))
    cam = DVRIPClient("h")
    cam.socket = sock
    heard = []
    audio.TalkSession(cam, heard.append)._drain()
    assert heard == [b"abcd", b"abcd"]


def test_record_wav(fake_socket_factory, tmp_path):
    fa = b"\x00\x00\x01\xfa" + struct.pack("<BBH", 14, 2, 320) + b"\xaa" * 320
    fake_socket_factory(LOGIN_OK + json_frame(1414, {"Ret": 100}) + build_frame(1412, fa) * 3)
    out = tmp_path / "a.wav"
    assert audio.record_wav(DVRIPClient("h", password="p"), out, 0.1) == pytest.approx(0.1)
    with wave.open(str(out)) as wav:
        assert (wav.getframerate(), wav.getnframes()) == (8000, 800)
        assert struct.unpack("<h", wav.readframes(1))[0] == 32256


def test_relogin_skips_known_bad_scheme(fake_socket_factory):
    sock = fake_socket_factory(json_frame(1001, {"Ret": 203}) + LOGIN_OK + LOGIN_OK)
    cam = DVRIPClient("h", password="secret")
    assert cam.login() and cam.relogin()
    passwords = [json.loads(p[:-2])["PassWord"] for m, p in sent_frames(sock) if m == 1000]
    assert passwords[1:] == ["secret", "secret"] and passwords[0] != "secret"


def test_ffmpeg_missing():
    with pytest.raises(AudioError):
        audio.ffmpeg_alaw("x", ffmpeg="/nonexistent/ffmpeg")


def test_ffmpeg_bad_source(monkeypatch):
    real = subprocess.Popen
    monkeypatch.setattr(audio.subprocess, "Popen", lambda cmd, **kw: real(["false"], **kw))
    with pytest.raises(AudioError, match="could not decode"):
        list(audio.ffmpeg_alaw("x"))
