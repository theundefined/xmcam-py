"""CLI behaviour with the camera layer mocked (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from xmcam import cli, files, media, playback
from xmcam.exceptions import DownloadError, XMConnectionError
from xmcam.models import Recording


class _Cam:
    def __init__(self):
        self.relogin_errors = []

    def relogin(self):
        if self.relogin_errors:
            raise self.relogin_errors.pop()
        return True

    def close(self):
        pass


def _rec(n):
    begin = datetime(2026, 11, 10, 8, 0, 0) + timedelta(minutes=5 * n)
    return Recording(filename=f"/idea0/{n}[R].h264", begin_time=begin, end_time=begin, length_bytes=4)


@pytest.fixture
def cam(monkeypatch):
    cam = _Cam()
    monkeypatch.setattr(cli, "_connect", lambda args: cam)
    monkeypatch.setattr(files, "list_recordings_range", lambda *a, **kw: [_rec(1), _rec(2), _rec(3)])
    monkeypatch.setattr(media, "have_ffmpeg", lambda: True)
    monkeypatch.setattr(playback, "download_recording", _download)
    return cam


def _download(cam, rec, path, **kwargs):
    with open(path, "wb") as fh:
        fh.write(b"DATA")
    return 4


def _pull(tmp_path, *extra):
    cli.main(["pull", "192.0.2.10", "--password", "x", "--out", str(tmp_path), *extra])


def test_interrupted_raw_download_is_fetched_again(cam, monkeypatch, tmp_path):
    def broken(cam, rec, path, **kwargs):
        _download(cam, rec, path)
        raise DownloadError("cut")

    monkeypatch.setattr(playback, "download_recording", broken)
    _pull(tmp_path, "--raw-only")
    assert not list(tmp_path.glob("*.xmraw"))

    monkeypatch.setattr(playback, "download_recording", _download)
    _pull(tmp_path, "--raw-only")
    assert len(list(tmp_path.glob("*.xmraw"))) == 3
    assert not list(tmp_path.glob("*.part"))


def test_interrupted_conversion_leaves_no_mp4(cam, monkeypatch, tmp_path):
    def interrupted(raw, out, keep_raw=False, framerate=None):
        out.write_bytes(b"half an mp4")
        raise KeyboardInterrupt

    monkeypatch.setattr(media, "convert_raw", interrupted)
    with pytest.raises(SystemExit):
        _pull(tmp_path)
    assert not list(tmp_path.glob("*.mp4"))


def test_pull_to_mp4(cam, monkeypatch, tmp_path):
    def convert(raw, out, keep_raw=False, framerate=None):
        assert raw.read_bytes() == b"DATA"
        assert out.suffix == ".mp4"  # ffmpeg picks the container from the extension
        out.write_bytes(b"MP4")
        if not keep_raw:
            raw.unlink()
        return True

    monkeypatch.setattr(media, "convert_raw", convert)
    _pull(tmp_path)
    assert len(list(tmp_path.iterdir())) == 3
    assert all(p.read_bytes() == b"MP4" and ".part" not in p.name for p in tmp_path.iterdir())


def test_failed_conversion_keeps_the_raw_file(cam, monkeypatch, tmp_path):
    def convert(raw, out, keep_raw=False, framerate=None):
        out.write_bytes(b"broken")
        return False

    monkeypatch.setattr(media, "convert_raw", convert)
    _pull(tmp_path)
    assert {p.suffix for p in tmp_path.iterdir()} == {".xmraw"}


def test_connection_error_between_files_does_not_abort_the_rest(cam, tmp_path, capsys):
    cam.relogin_errors = [XMConnectionError("camera rebooting")]
    _pull(tmp_path, "--raw-only")
    out = capsys.readouterr().out
    assert "ERROR" in out and "Downloaded 2/3" in out


@pytest.mark.parametrize("argv", [["list", "h", "--start", "2026-11-10"], ["synctime", "h", "--set", "noon"]])
def test_bad_time_is_a_usage_error(cam, argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert "YYYY-MM-DD HH:MM:SS" in capsys.readouterr().err


def _short(size, error=DownloadError):
    """A download that delivers *size* bytes and then ends early (0 = the claim was refused)."""

    def download(cam, rec, path, progress=None, **kwargs):
        if size:
            with open(path, "wb") as fh:
                fh.write(b"x" * size)
            progress(size)
        raise error("ended early")

    return download


@pytest.mark.parametrize(
    "first, second, error, accepted",
    [
        (50, 50, DownloadError, True),
        (50, 40, DownloadError, False),
        (50, 50, XMConnectionError, False),  # the connection broke: never complete
        (50, 0, DownloadError, False),  # claim refused, the earlier data is still there
    ],
)
def test_second_identical_short_download_is_accepted(
    cam, monkeypatch, tmp_path, capsys, first, second, error, accepted
):
    monkeypatch.setattr(files, "list_recordings_range", lambda *a, **kw: [_rec(1)])
    monkeypatch.setattr(playback, "download_recording", _short(first))
    _pull(tmp_path, "--raw-only")
    out = capsys.readouterr().out
    assert [p.suffix for p in tmp_path.iterdir()] == [".part"]
    assert "xmcam convert" in out and ".xmraw.part" in out

    monkeypatch.setattr(playback, "download_recording", _short(second, error))
    _pull(tmp_path, "--raw-only")
    out = capsys.readouterr().out
    assert [p.suffix for p in tmp_path.iterdir()] == [".xmraw" if accepted else ".part"]
    assert ("WARNING" in out) is accepted
    assert f"Downloaded {int(accepted)}/1" in out
