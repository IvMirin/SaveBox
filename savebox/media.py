import base64
import binascii
import hashlib
import ipaddress
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import yt_dlp


class MediaError(Exception):
    pass


class TooLargeError(MediaError):
    pass


class UnsupportedError(MediaError):
    """No extractor for this site, or the page has no downloadable media."""


class PrivateError(MediaError):
    """Needs a login, is private, or is blocked in the server's region. We never bypass that."""


class NeedsProError(MediaError):
    """YouTube content outside the free plan (a full video). Nothing was downloaded; give the quota back."""
    user_key = "yt_pro"  # i18n key of the answer


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}»\"'"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ALLOWED_PORTS = {None, 80, 443}
_TRACKING = re.compile(r"^(utm_\w+|si|igsh|igshid|fbclid|gclid|feature|ref|ref_src|ref_url|share_id|is_from_webapp|sender_device)$")
_TEMP_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp"}
_FIT = 0.97  # head-room for container overhead when sizes are estimates
_UNSUPPORTED = re.compile(r"unsupported url|no suitable extractor|no video formats|no media found|no video could be found",
                          re.IGNORECASE)
_PRIVATE = re.compile(r"private|log ?in|sign in|authenticat|cookies|members?[- ]only|age[- ]restrict|not available in your"
                      r"|geo[- ]?restrict|requires payment|premium|subscriber", re.IGNORECASE)


# ---- URLs ----------------------------------------------------------------
def extract_url(text):
    """First http(s) URL anywhere in a message (users often paste 'look at this https://...')."""
    match = URL_RE.search(text or "")
    return match.group(0).rstrip(_TRAILING) if match else None


# "vm.tiktok.com/ZM123/" typed or copied without https://. A path is required, so "example.com" stays plain text.
_BARE = re.compile(r"(?<![\w@./:-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}/[^\s<>]+", re.IGNORECASE)


def find_urls(text: str) -> list:
    """Every link in a text, in order: with https:// or, when there is none, as people type them: youtu.be/abc."""
    urls = [u for u in (extract_url(part) for part in URL_RE.findall(text or "")) if u]
    return urls or ["https://" + part.rstrip(_TRAILING) for part in _BARE.findall(text or "")]


def link_path(url: str) -> str:
    """Path and query: longer than "/" means the link points at something, not at a home page."""
    p = urlparse(url)
    return p.path + (f"?{p.query}" if p.query else "")


def message_urls(message) -> list:
    """Every link of a message, in order, without repeats: plain links in the text or in a photo/video caption,
    and links hidden under words (forwarded channel posts). A hidden link counts only when no plain one exists."""
    if message is None:
        return []
    text = message.text or message.caption or ""
    urls = find_urls(text)
    if not urls:
        entities = (message.entities if message.text else message.caption_entities) or []
        urls = [e.url for e in entities if e.type == "text_link" and extract_url(e.url or "")]
    return list(dict.fromkeys(urls))


START_PREFIX = "u_"
START_MAX = 64  # Telegram: a start parameter is at most 64 characters of A-Z a-z 0-9 _ -


def link_to_start(url: str):
    """https link -> t.me/<bot>?start=<this>, or None when it does not fit. web/app.js does the same."""
    if not url.lower().startswith("https://"):
        return None
    rest = re.sub(r"^www\.", "", url[8:], flags=re.IGNORECASE)
    token = START_PREFIX + base64.urlsafe_b64encode(rest.encode()).decode().rstrip("=")
    return token if len(token) <= START_MAX else None


def link_from_start(arg: str):
    """The link packed into a start parameter, or None. It is untrusted input: the caller validates it as any link."""
    if not (arg or "").startswith(START_PREFIX):
        return None
    raw = arg[len(START_PREFIX):]
    try:
        rest = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True).decode()
    except (binascii.Error, ValueError):  # UnicodeDecodeError is a ValueError
        return None
    url = extract_url("https://" + rest)
    return url if url and domain_of(url) else None


def domain_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:  # "https://[": not a link at all
        return ""
    return host[4:] if host.startswith("www.") else host


SHORTS_MAX_S = 180  # FACT: YouTube Shorts are up to 3 minutes (support.google.com/youtube/answer/15424877)
_YT_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com", "youtubekids.com", "youtube.googleapis.com",
             "hooktube.com"}
_YT_SHORT_HOSTS = {"youtube.com", "m.youtube.com"}
_YT_SHORT_PATH = re.compile(r"^/shorts/[\w-]{6,}/?$")


def youtube_kind(url: str):
    """First layer of the YouTube plan rule, by the link alone, before any quota is taken:
    None (not YouTube), 'shorts' (youtube.com/shorts/<id>) or 'full' (watch, youtu.be, music, studio, kids,
    embed, playlists...). It is only a fast pre-check: mirrors and sites that embed YouTube are caught by the
    second layer, the metadata check in _fetch (extractor and duration), which a rewritten link cannot fool."""
    host = domain_of(url)
    if host not in _YT_HOSTS and not host.endswith(".youtube.com"):
        return None
    if host in _YT_SHORT_HOSTS and _YT_SHORT_PATH.match(urlparse(url).path or ""):
        return "shorts"
    return "full"


def free_youtube_filter(free_youtube: str, blocked: dict):
    """yt-dlp match_filter: runs after the metadata is known and before anything is downloaded.
    free_youtube: '' (no rule: PRO or a paid download) | 'shorts' (only <= 3 min) | 'none' (no YouTube).
    Sets blocked['youtube'] so the caller can answer 'needs PRO' instead of 'no media'."""
    live = yt_dlp.utils.match_filter_func("!is_live")  # a live stream never ends

    def check(info, *, incomplete=False):
        reason = live(info, incomplete=incomplete)
        if reason or incomplete or not free_youtube:
            return reason
        if str(info.get("extractor_key") or "").lower().startswith("youtube"):
            duration = info.get("duration")
            short = isinstance(duration, (int, float)) and 0 < duration <= SHORTS_MAX_S
            if free_youtube == "none" or not short:
                blocked["youtube"] = True
                return "full YouTube video on the free plan"
        return None
    return check


def redact(text: str) -> str:
    """Strip URLs from error text before logging."""
    return URL_RE.sub("<url>", text or "")[:200]


def cache_key(url: str, variant: str) -> str:
    """Anonymous fingerprint of a link + delivery variant. The link itself is never stored."""
    p = urlparse(url.strip())
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)))
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    normalized = urlunparse(("https", host, p.path.rstrip("/"), "", query, ""))
    return hashlib.sha256(f"{variant}|{normalized}".encode()).hexdigest()


def validate_url(url: str, resolver=socket.getaddrinfo) -> str:
    """Reject non-http(s), credentials, odd ports and hosts resolving to non-public addresses.
    NOTE: yt-dlp may follow redirects; the generic extractor is therefore off by default."""
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("invalid URL")
    if parsed.username or parsed.password:
        raise ValueError("credentials in URL")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("invalid port")
    if port not in _ALLOWED_PORTS:
        raise ValueError("port blocked")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        raise ValueError("local host blocked")
    try:
        infos = resolver(host, None)
    except socket.gaierror:
        raise ValueError("host not resolvable")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ValueError("private network blocked")
    return url


# ---- redirects -----------------------------------------------------------
MAX_REDIRECTS = 5
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_WALL = re.compile(r"/(login|signin|sign_in|accounts|consent|challenge|checkpoint|auth)\b", re.IGNORECASE)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never follow automatically: every hop must be validated first


def _next_hop(url: str, timeout: float):
    """Location of a redirect, or None when the URL answers by itself. The body is never read."""
    opener = urllib.request.build_opener(_NoRedirect)
    for method, headers in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):  # some sites reject HEAD
        request = urllib.request.Request(url, method=method, headers={"User-Agent": _UA, **headers})
        try:
            with opener.open(request, timeout=timeout):
                return None
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location") if 300 <= e.code < 400 else None
            e.close()
            if location:
                return urljoin(url, location.strip())
            if e.code in (400, 403, 405, 501) and method == "HEAD":
                continue
            return None
    return None


def resolve_url(url: str, validator=None, timeout: float = 6.0, hop=_next_hop) -> str:
    """Follow short links and redirects by hand, validating EVERY hop against SSRF.
    A redirect into a private network raises ValueError. If the network fails, the last
    validated URL is returned: resolution must never break a link that would work."""
    validator = validator or validate_url
    current = validator(url)
    deadline = time.monotonic() + timeout * 2
    for _ in range(MAX_REDIRECTS):
        try:
            target = hop(current, min(timeout, max(0.5, deadline - time.monotonic())))
        except (OSError, ValueError):
            return current
        if not target or time.monotonic() > deadline:
            return current
        target = validator(target)  # raises ValueError for a forbidden target
        if _WALL.search(urlparse(target).path):
            return current  # a login/consent wall is not the media page: keep the link we had
        current = target
    raise ValueError("too many redirects")


# ---- format choice -------------------------------------------------------
def _has(f, key) -> bool:
    return f.get(key) not in (None, "none")


def _size(f):
    return f.get("filesize") or f.get("filesize_approx")


def _video_rank(f) -> tuple:
    codec = (f.get("vcodec") or "").lower()
    h264 = codec.startswith(("avc", "h264")) or not codec  # unknown codec on direct links: assume playable
    return (h264, f.get("height") or 0, f.get("ext") == "mp4", f.get("tbr") or 0)


def _audio_rank(f) -> tuple:
    aac = (f.get("acodec") or "").lower().startswith(("mp4a", "aac")) or f.get("ext") == "m4a"
    return (aac, min(f.get("abr") or f.get("tbr") or 0, 160))


def pick_formats(formats: list, max_bytes: int, max_height: int):
    """Best quality that fits the upload limit: H.264/AAC first (plays inline in Telegram),
    then the highest resolution up to max_height. Returns [video, audio], [combined] —
    or raises TooLargeError when every option is known to be too big (nothing is downloaded)."""
    formats = [f for f in formats if f.get("url") or f.get("fragments") or f.get("manifest_url")] or list(formats)
    video_only = [f for f in formats if _has(f, "vcodec") and f.get("acodec") == "none"]
    audio_only = [f for f in formats if _has(f, "acodec") and f.get("vcodec") == "none"]
    combined = [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none"]

    options = [[f] for f in combined]
    if video_only and audio_only:
        audio = max(audio_only, key=_audio_rank)
        options += [[v, audio] for v in video_only]
    if not options:
        options = [[f] for f in formats]
    if not options:
        return None

    def total(opt):
        sizes = [_size(f) for f in opt]
        return None if any(s is None for s in sizes) else sum(sizes)

    in_range = [o for o in options if (o[0].get("height") or 0) <= max_height] or options
    ranked = sorted(in_range, key=lambda o: _video_rank(o[0]), reverse=True)
    limit = max_bytes * _FIT
    for opt in ranked:  # best option whose size is known to fit
        size = total(opt)
        if size is not None and size <= limit:
            return opt
    unknown = [o for o in ranked if total(o) is None]
    if unknown:  # size unknown: take a moderate quality; the progress guard stops it if it grows too big
        modest = [o for o in unknown if (o[0].get("height") or 0) <= 720]
        return (modest or unknown[::-1])[0]
    raise TooLargeError()


def _selector(max_bytes: int, max_height: int):
    def select(ctx):
        chosen = pick_formats(ctx.get("formats") or [], max_bytes, max_height)
        if not chosen:
            return
        if len(chosen) == 1:
            yield chosen[0]
            return
        video, audio = chosen
        yield {
            "format_id": f"{video['format_id']}+{audio['format_id']}",
            "ext": "mp4",
            "requested_formats": [video, audio],
            "protocol": f"{video.get('protocol')}+{audio.get('protocol')}",
            "width": video.get("width"),
            "height": video.get("height"),
            "vcodec": video.get("vcodec"),
            "acodec": audio.get("acodec"),
        }

    return select


# ---- audio ---------------------------------------------------------------
MP3_KBPS = (192, 160, 128, 96, 64, 48)
AUDIO_SOURCE_FACTOR = 4  # the source may be this much bigger than the MP3 we send


def mp3_bitrate(duration, max_bytes: int):
    """Best MP3 bitrate that still fits the upload limit, so a two-hour talk is delivered instead of refused.
    None = too long even at the lowest one. Unknown duration: the default, the final size check decides."""
    if not isinstance(duration, (int, float)) or duration <= 0:
        return MP3_KBPS[0]
    fits = max_bytes * 8 * _FIT / duration / 1000
    return next((k for k in MP3_KBPS if k <= fits), None)


def shrink_mp3(path: Path, kbps: int, timeout_s: int) -> None:
    """yt-dlp leaves a source that already is MP3 as it is, however big. Re-encode it in place."""
    small = path.with_name("small.mp3")
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(path), "-vn", "-b:a", f"{kbps}k",
                        str(small)], check=True, timeout=timeout_s, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        small.replace(path)
    except (OSError, subprocess.SubprocessError):
        small.unlink(missing_ok=True)  # the size check that follows gives the honest answer


# ---- download ------------------------------------------------------------
class _Capture:
    """yt-dlp logger: silent, but remembers whether it skipped a file for being above max_filesize
    (that case does not raise)."""

    too_large = False

    def _see(self, msg):
        if "max-filesize" in str(msg):
            self.too_large = True

    debug = info = warning = error = _see


def _fetch(url: str, out_dir, max_bytes: int, max_height: int = 720, timeout_s: int = 180,
           allow_generic: bool = False, audio: bool = False, free_youtube: str = "", on_progress=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    capture = _Capture()
    progress: dict = {}
    blocked: dict = {}
    source_limit = max_bytes * AUDIO_SOURCE_FACTOR if audio else max_bytes
    plan_rule = free_youtube_filter(free_youtube, blocked)
    to_mp3 = yt_dlp.postprocessor.FFmpegExtractAudioPP(None, preferredcodec="mp3", preferredquality="192")

    def match(info, *, incomplete=False):
        reason = plan_rule(info, incomplete=incomplete)
        if reason or incomplete or not audio:
            return reason
        kbps = mp3_bitrate(info.get("duration"), max_bytes)
        if kbps is None:
            blocked["too_large"] = True
            return "audio too long for the upload limit"
        to_mp3._preferredquality = float(kbps)  # known only now; covered by test_long_audio_*
        return None

    def guard(status):
        # max_filesize is not enforced for streams of unknown size, so enforce size and time here.
        if time.monotonic() > deadline:
            raise yt_dlp.utils.DownloadCancelled("timeout")
        progress[status.get("filename")] = status.get("downloaded_bytes") or 0
        if sum(progress.values()) > source_limit:
            raise TooLargeError()
        whole = status.get("total_bytes") or status.get("total_bytes_estimate")
        if on_progress and whole:
            on_progress(min(1.0, (status.get("downloaded_bytes") or 0) / whole))

    opts = {
        "outtmpl": str(out / "%(id).80B.%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",  # a playlist/gallery link must not download everything: first item only
        "match_filter": match,  # no live streams; YouTube plan rule; audio length
        "max_filesize": source_limit,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "cachedir": False,  # the container file system is read-only
        "progress_hooks": [guard],
        "logger": capture,
    }
    if audio:
        opts["format"] = "ba[ext=m4a]/ba/b"
    else:
        opts["format"] = _selector(max_bytes, max_height)
        opts["merge_output_format"] = "mp4"
    if not allow_generic:
        opts["allowed_extractors"] = ["default", "-generic"]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            if audio:
                ydl.add_post_processor(to_mp3, when="post_process")
            info = ydl.extract_info(url, download=True) or {}
    except TooLargeError:
        raise
    except yt_dlp.utils.DownloadCancelled as e:
        raise MediaError("download cancelled: %s" % e) from e
    except yt_dlp.utils.DownloadError as e:
        cause = e.exc_info[1] if e.exc_info else None
        text = str(e)
        if isinstance(cause, TooLargeError) or "max-filesize" in text:
            raise TooLargeError() from e
        if isinstance(cause, yt_dlp.utils.UnsupportedError) or _UNSUPPORTED.search(text):
            raise UnsupportedError(redact(text)) from e
        if isinstance(cause, yt_dlp.utils.GeoRestrictedError) or _PRIVATE.search(text):
            raise PrivateError(redact(text)) from e
        raise MediaError(redact(text)) from e

    if "youtube" in blocked:
        raise NeedsProError()
    if "too_large" in blocked:
        raise TooLargeError()
    if info.get("_type") == "playlist":  # yt-dlp returns the playlist wrapper; the media is its first entry
        info = next((entry for entry in info.get("entries") or [] if entry), {})
    files = [p for p in out.iterdir() if p.is_file() and p.suffix not in _TEMP_SUFFIXES]
    if not files:
        raise TooLargeError() if capture.too_large else UnsupportedError("no media")
    path = max(files, key=lambda p: p.stat().st_size)
    if audio and path.suffix == ".mp3" and path.stat().st_size > max_bytes:
        kbps = mp3_bitrate(info.get("duration"), max_bytes)
        if kbps and info.get("duration"):
            shrink_mp3(path, kbps, timeout_s)
    if path.stat().st_size > max_bytes:
        path.unlink(missing_ok=True)
        raise TooLargeError()
    title = _CONTROL.sub("", info.get("title") or "media")[:100].strip() or "media"
    number = lambda key: int(info[key]) if isinstance(info.get(key), (int, float)) and info[key] > 0 else None  # noqa: E731
    return path, {
        "title": title,
        "domain": domain_of(url),
        "width": number("width"),
        "height": number("height"),
        "duration": number("duration"),
        "performer": (info.get("artist") or info.get("uploader") or "")[:64] or None,
    }


def download(url: str, out_dir, max_bytes: int, max_height: int = 720, timeout_s: int = 180,
             allow_generic: bool = False, audio: bool = False, free_youtube: str = "", on_progress=None):
    """Blocking. Run it with asyncio.to_thread(). on_progress(0..1) is called from that thread."""
    validate_url(url)
    return _fetch(url, out_dir, max_bytes, max_height, timeout_s, allow_generic, audio, free_youtube, on_progress)
