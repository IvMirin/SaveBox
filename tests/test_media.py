import functools
import http.server
import os
import shutil
import socket
import subprocess
import threading

import pytest

from savebox import media
from savebox.media import (MediaError, PrivateError, TooLargeError, UnsupportedError, cache_key, domain_of,
                           extract_url, pick_formats, validate_url)

MB = 1024 * 1024


def resolver(ip):
    return lambda host, port: [(socket.AF_INET, 0, 0, "", (ip, 0))]


# ---- URL safety ----------------------------------------------------------
def test_valid_public():
    assert validate_url("https://example.com/x", resolver("93.184.216.34")).startswith("https://")


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/x", "http://localhost:8080/x", "http://user:pw@example.com/",
    "https://example.com:8443/", "http://printer.local/", "https://", "notaurl",
])
def test_rejected_urls(url):
    with pytest.raises(ValueError):
        validate_url(url, resolver("93.184.216.34"))


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "100.64.0.1"])
def test_non_public_ips_blocked(ip):
    with pytest.raises(ValueError):
        validate_url("https://example.com/", resolver(ip))


def test_unresolvable_host_rejected():
    def boom(host, port):
        raise socket.gaierror()
    with pytest.raises(ValueError):
        validate_url("https://nonexistent.invalid/", boom)


def test_extract_url():
    assert extract_url("look https://youtu.be/abc, wow") == "https://youtu.be/abc"
    assert extract_url("(https://example.com/a)") == "https://example.com/a"
    assert extract_url("no link here") is None and extract_url(None) is None
    assert domain_of("https://www.TikTok.com/@a/video/1") == "tiktok.com"


def test_redact_hides_urls():
    assert "example.com" not in media.redact("ERROR: unable to open https://example.com/secret?token=1")


def test_cache_key_ignores_tracking_but_not_content():
    a = cache_key("https://www.Example.com/watch?v=1&utm_source=x&si=abc", "video:720:49")
    assert a == cache_key("http://example.com/watch/?v=1", "video:720:49")
    assert a != cache_key("https://example.com/watch?v=2", "video:720:49")
    assert a != cache_key("https://example.com/watch?v=1", "audio")
    assert "example" not in a and len(a) == 64


# ---- format choice -------------------------------------------------------
def v(fid, height, size, codec="avc1.64", ext="mp4"):
    return {"format_id": fid, "height": height, "filesize": size, "vcodec": codec, "acodec": "none", "ext": ext, "url": "u"}


AUDIO = {"format_id": "a", "filesize": 3 * MB, "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 128, "url": "u"}
OPUS = {"format_id": "o", "filesize": 3 * MB, "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160, "url": "u"}
PROGRESSIVE = {"format_id": "18", "height": 360, "filesize": 8 * MB, "vcodec": "avc1.42", "acodec": "mp4a.40.2",
               "ext": "mp4", "url": "u"}
LADDER = [PROGRESSIVE, AUDIO, OPUS, v("1080", 1080, 80 * MB), v("720", 720, 40 * MB), v("480", 480, 20 * MB),
          v("vp9-1080", 1080, 30 * MB, "vp09.00", "webm")]


def ids(chosen):
    return [f["format_id"] for f in chosen]


def test_best_quality_that_fits_with_h264_and_aac():
    assert ids(pick_formats(LADDER, 49 * MB, 1080)) == ["720", "a"]  # 1080p h264 is too big, vp9 is not preferred
    assert ids(pick_formats(LADDER, 2000 * MB, 1080)) == ["1080", "a"]
    assert ids(pick_formats(LADDER, 30 * MB, 1080)) == ["480", "a"]


def test_height_cap_for_the_free_tier():
    assert ids(pick_formats(LADDER, 2000 * MB, 480)) == ["480", "a"]


def test_falls_back_to_progressive_when_nothing_else_fits():
    assert ids(pick_formats(LADDER, 10 * MB, 1080)) == ["18"]


def test_known_too_large_is_refused_before_any_download():
    with pytest.raises(TooLargeError):
        pick_formats(LADDER, 5 * MB, 1080)


def test_unknown_sizes_take_a_modest_quality():
    formats = [v("1080", 1080, None), v("720", 720, None), v("360", 360, None), AUDIO]
    assert ids(pick_formats(formats, 49 * MB, 1080)) == ["720", "a"]
    direct = [{"format_id": "0", "url": "u", "ext": "mp4"}]  # plain file link: nothing is known
    assert ids(pick_formats(direct, 49 * MB, 720)) == ["0"]
    assert pick_formats([], 49 * MB, 720) is None


# ---- real downloads from a local server ----------------------------------
@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-f", "lavfi", "-i",
         "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(path)], check=True, timeout=120)
    return path


@pytest.fixture()
def server(tmp_path, clip):
    shutil.copy(clip, tmp_path / "clip.mp4")
    (tmp_path / "big.mp4").write_bytes(os.urandom(3_000_000))
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_fetch_video(server, tmp_path, clip):
    path, meta = media._fetch(f"{server}/clip.mp4", tmp_path / "o", MB, 720, 60, True)
    assert path.suffix == ".mp4" and path.stat().st_size == clip.stat().st_size and meta["title"]


def test_fetch_audio_only(server, tmp_path):
    path, meta = media._fetch(f"{server}/clip.mp4", tmp_path / "a", MB, 720, 60, True, audio=True)
    assert path.suffix == ".mp3" and path.stat().st_size > 1000
    assert [p.name for p in (tmp_path / "a").iterdir()] == [path.name]  # the video is not kept


def test_separate_video_and_audio_streams_are_merged_into_one_mp4(tmp_path):
    """A DASH stream (video-only + audio-only, two resolutions) exercises the real selector and the FFmpeg merge."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg not installed")
    site = tmp_path / "site"
    site.mkdir()
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10", "-f", "lavfi", "-i",
         "sine=frequency=440", "-t", "4", "-map", "0:v", "-map", "0:v", "-map", "1:a", "-s:v:0", "640x360",
         "-s:v:1", "320x180", "-b:v:0", "400k", "-b:v:1", "100k", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-f", "dash", "-seg_duration", "2", "-adaptation_sets", "id=0,streams=v id=1,streams=a",
         "manifest.mpd"], check=True, timeout=120, cwd=site)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/manifest.mpd"

    def streams(path):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height", "-of",
                              "csv=p=0", str(path)], capture_output=True, text=True, timeout=60).stdout
        return sorted(out.split())

    try:
        path, meta = media._fetch(url, tmp_path / "hd", 49 * MB, 720, 60, True)
        assert streams(path) == ["aac", "h264,360"] and meta["height"] == 360   # best quality under the cap
        path, meta = media._fetch(url, tmp_path / "sd", 49 * MB, 200, 60, True)
        assert streams(path) == ["aac", "h264,180"] and meta["height"] == 180   # free-tier height cap
        with pytest.raises(TooLargeError):
            media._fetch(url, tmp_path / "tiny", 20_000, 720, 60, True)          # size unknown: the guard stops it
    finally:
        httpd.shutdown()


def test_fetch_too_large(server, tmp_path):
    with pytest.raises(TooLargeError):
        media._fetch(f"{server}/big.mp4", tmp_path / "o2", MB, 720, 60, True)


def test_page_without_media_is_reported_as_unsupported(server, tmp_path):
    (tmp_path / "page.html").write_text("<html><body>just text</body></html>")
    with pytest.raises(UnsupportedError):
        media._fetch(f"{server}/page.html", tmp_path / "o5", MB, 720, 60, True)


def test_missing_page_is_a_plain_failure(server, tmp_path):
    with pytest.raises(MediaError) as e:
        media._fetch(f"{server}/nope.mp4", tmp_path / "o6", MB, 720, 60, True)
    assert type(e.value) is MediaError and "127.0.0.1" not in str(e.value)  # no URL in the error text


def test_timeout_stops_the_download(server, tmp_path):
    with pytest.raises(MediaError):
        media._fetch(f"{server}/big.mp4", tmp_path / "o7", 10 * MB, 720, 0, True)
    assert not [p for p in (tmp_path / "o7").iterdir() if p.suffix == ".mp4"]


def test_generic_extractor_is_off_by_default(server, tmp_path):
    with pytest.raises(UnsupportedError):
        media._fetch(f"{server}/clip.mp4", tmp_path / "o3", MB, 720, 60, False)


def test_download_blocks_local_target(server, tmp_path):
    with pytest.raises(ValueError):
        media.download(f"{server}/clip.mp4", tmp_path / "o4", MB, 720, 60, True)


@pytest.mark.parametrize("text,expected", [
    ("ERROR: [site] abc: Private video. Sign in if you've been granted access", PrivateError),
    ("ERROR: [site] abc: This video is not available in your country", PrivateError),
    ("ERROR: [site] abc: Use --cookies for the authentication", PrivateError),
    ("ERROR: Unsupported URL: https://example.com/x", UnsupportedError),
    ("ERROR: [site] abc: HTTP Error 500: Internal Server Error", MediaError),
])
def test_errors_are_classified_without_leaking_details(tmp_path, monkeypatch, text, expected):
    import yt_dlp

    class FakeYDL:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download): raise yt_dlp.utils.DownloadError(text)

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    with pytest.raises(MediaError) as e:
        media._fetch("https://example.com/v", tmp_path, 1000, 720, 10, False)
    assert type(e.value) is expected and "example.com" not in str(e.value)


def test_playlists_and_live_streams_are_bounded(tmp_path, monkeypatch):
    import yt_dlp
    seen = {}

    class FakeYDL:
        def __init__(self, opts): seen.update(opts)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download):
            (tmp_path / "v.mp4").write_bytes(b"x")
            return {"_type": "playlist", "entries": [{"title": "First", "duration": 3}]}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    _, meta = media._fetch("https://example.com/list", tmp_path, 1000, 720, 10, False)
    assert seen["playlist_items"] == "1" and seen["noplaylist"] is True
    assert seen["match_filter"]({"is_live": True}, incomplete=False) is not None  # live is skipped
    assert seen["match_filter"]({"is_live": False}, incomplete=False) is None
    assert meta["title"] == "First" and meta["duration"] == 3


def test_title_is_not_mangled_and_metadata_is_passed(tmp_path, monkeypatch):
    import yt_dlp

    class FakeYDL:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download):
            (tmp_path / "v.mp4").write_bytes(b"x" * 10)
            return {"title": "Video 2024 ABC\x00\x1f title", "width": 1280, "height": 720, "duration": 12.7,
                    "uploader": "Chan"}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    _, meta = media._fetch("https://example.com/v", tmp_path, 1000, 720, 10, False)
    assert meta["title"] == "Video 2024 ABC title"
    assert (meta["width"], meta["height"], meta["duration"], meta["performer"]) == (1280, 720, 12, "Chan")
