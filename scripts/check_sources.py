#!/usr/bin/env python3
"""Fill the source matrix (docs/engineering/SOURCES.md) with REAL results from your server.

Usage:
    python scripts/check_sources.py docs/engineering/sources.txt            # probe + download
    python scripts/check_sources.py docs/engineering/sources.txt --probe    # metadata only, nothing is downloaded

sources.txt: one "label | url" per line, '#' starts a comment. Use public links you have the right to download.
Prints a Markdown table to paste into docs/engineering/SOURCES.md. Sending to Telegram is checked separately through the bot.
"""
import datetime
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yt_dlp  # noqa: E402

from savebox import media  # noqa: E402

MAX_BYTES = 49 * 1024 * 1024
MAX_HEIGHT = 720


def probe(url: str) -> str:
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "playlist_items": "1", "socket_timeout": 20}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    count = len(info.get("entries") or []) if info.get("_type") == "playlist" else 1
    if info.get("_type") == "playlist":
        info = next(iter(info.get("entries") or []), {}) or {}
    kind = "live" if info.get("is_live") else ("audio" if info.get("vcodec") == "none" else "video")
    return f"{info.get('extractor_key', '?')}, {kind}, items {count}, formats {len(info.get('formats') or [])}"


def check(label: str, url: str, probe_only: bool) -> str:
    cells = {"label": label, "resolve": "-", "probe": "-", "download": "-", "audio": "-", "note": ""}
    try:
        final = media.resolve_url(url)
        cells["resolve"] = "ok" + (" (redirect)" if final != url else "")
        cells["probe"] = probe(final)
        if not probe_only:
            for key, audio in (("download", False), ("audio", True)):
                started = time.monotonic()
                with tempfile.TemporaryDirectory() as tmp:
                    path, meta = media.download(final, tmp, MAX_BYTES, MAX_HEIGHT, 180, False, audio)
                    size = path.stat().st_size / 1024 / 1024
                    cells[key] = f"ok {size:.1f} MB, {meta.get('height') or '?'}p, {time.monotonic() - started:.0f} s"
    except media.TooLargeError:
        cells["note"] = "over 49 MB"
    except media.UnsupportedError:
        cells["note"] = "unsupported / no media"
    except media.PrivateError:
        cells["note"] = "private / login / region"
    except (media.MediaError, ValueError) as e:
        cells["note"] = media.redact(str(e))[:80]
    except Exception as e:  # a checker must report every link, not stop at the first surprise
        cells["note"] = f"{type(e).__name__}: {media.redact(str(e))[:60]}"
    return "| {label} | {resolve} | {probe} | {download} | {audio} | {note} |".format(**cells)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    today = datetime.date.today().isoformat()
    print(f"Checked {today}, yt-dlp {yt_dlp.version.__version__}, limit 49 MB / {MAX_HEIGHT}p\n")
    print("| Source / link type | Redirects | Metadata | Video download | Audio download | Limitation |")
    print("|---|---|---|---|---|---|")
    for line in Path(args[0]).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        label, url = (part.strip() for part in line.split("|", 1))
        print(check(label, url, "--probe" in sys.argv), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
