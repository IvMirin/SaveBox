"""Fewer steps for the user: several links, links in captions, resume after payment, one-tap links from the web page,
progress, long audio, and where new users come from."""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import CommandObject

from savebox import bot as botmod
from savebox import media
from savebox.bot import publish_profile, start_source
from savebox.i18n import SUPPORTED, T
from savebox.media import TooLargeError, link_from_start, link_to_start, message_urls, mp3_bitrate
from test_bot import buttons, fake_download, make_app, make_bot, make_msg, run

USES = (fake_download,)
ROOT = Path(__file__).resolve().parent.parent
FULL = "https://www.youtube.com/watch?v=aBcDeF12345"


def payment(uid, product, charge="c1", recurring=False, first=True):
    m = make_msg(uid=uid)
    m.successful_payment = SimpleNamespace(
        invoice_payload=f"buy:{product.id}", currency="XTR", total_amount=product.stars,
        telegram_payment_charge_id=charge, subscription_expiration_date=None,
        is_recurring=recurring, is_first_recurring=first)
    return m


def start(app, arg, uid=1):
    m = make_msg(uid=uid)
    asyncio.run(app.cmd_start(m, CommandObject(command="start", args=arg), make_bot()))
    return m


# ---- finding links ----------------------------------------------------------
def test_links_come_from_text_captions_and_hidden_links_without_repeats():
    msg = lambda **k: SimpleNamespace(**{"text": None, "caption": None, "entities": None, "caption_entities": None, **k})  # noqa: E731
    hidden = [SimpleNamespace(type="bold", url=None), SimpleNamespace(type="text_link", url="https://h.com/1")]
    assert message_urls(msg(text="a https://a.com/1, https://b.com/2 https://a.com/1.")) == ["https://a.com/1", "https://b.com/2"]
    assert message_urls(msg(caption="see https://a.com/1")) == ["https://a.com/1"]
    assert message_urls(msg(text="watch here", entities=hidden)) == ["https://h.com/1"]
    assert message_urls(msg(text="https://a.com/1 more", entities=hidden)) == ["https://a.com/1"]
    assert message_urls(msg()) == [] and message_urls(None) == []


# ---- several links ------------------------------------------------------------
def test_all_links_of_one_message_are_delivered_with_one_offer_at_the_end(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=3)
    m = make_msg("https://a.com/1 https://a.com/2 https://a.com/3")
    run(app, m)
    assert m.reply_video.await_count == 3
    assert m.answer.await_count == 1 and "last free" in m.answer.await_args.args[0]
    assert "waiting: 2" in m.reply.await_args_list[0].args[0]


def test_queue_size_depends_on_the_plan(tmp_path):
    links = " ".join(f"https://a.com/{i}" for i in range(20))
    app = make_app(tmp_path, free_downloads_per_day=100, queue_free=2, queue_pro=5)
    free = make_msg(links)
    run(app, free)
    assert free.reply_video.await_count == 3  # one at once + two waiting
    assert "queue is full: 2" in free.reply.await_args_list[0].args[0]
    app.ensure(SimpleNamespace(id=2, language_code="en"))
    app.db.grant_pro(2, 30)
    pro = make_msg(links, uid=2)
    run(app, pro)
    assert pro.reply_video.await_count == 6


def test_one_paid_link_does_not_stop_the_free_ones(tmp_path):
    app = make_app(tmp_path)
    m = make_msg(f"{FULL} https://a.com/2")
    run(app, m)
    m.reply_video.assert_awaited_once()
    assert app.take_pending(1) == [(FULL, False)]


def test_queue_is_released_after_a_crash(tmp_path):
    app = make_app(tmp_path)
    app.deliver = AsyncMock(side_effect=RuntimeError("x"))
    with pytest.raises(RuntimeError):
        run(app, make_msg("https://a.com/1"))
    assert app.queues == {}


# ---- the payment brings the file --------------------------------------------------
def test_paying_delivers_the_refused_video_without_sending_the_link_again(tmp_path, fake_download):
    app = make_app(tmp_path)
    run(app, make_msg(FULL))
    assert fake_download == []
    m = payment(1, app.s.products["pack"])
    asyncio.run(app.paid(m, make_bot()))
    m.reply_video.assert_awaited_once()
    assert app.db.usage(1, 2)["bonus"] == app.s.pack_downloads - 1
    assert app.db.stats(1)["events"]["resumed"] == 1
    again = payment(1, app.s.products["pack"])  # the same charge delivered twice by Telegram
    asyncio.run(app.paid(again, make_bot()))
    again.reply_video.assert_not_awaited()


def test_after_the_daily_limit_every_remaining_link_waits_for_the_payment(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=1)
    run(app, make_msg("https://a.com/1 https://a.com/2 https://a.com/3"))
    m = payment(1, app.s.products["year"])
    asyncio.run(app.paid(m, make_bot()))
    assert m.reply_video.await_count == 2


def test_renewals_and_old_links_do_not_resume(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    run(app, make_msg(FULL))
    m = payment(1, app.s.products["month"], recurring=True, first=False)
    asyncio.run(app.paid(m, make_bot()))
    m.reply_video.assert_not_awaited()
    app.hold_for_payment(1, [(FULL, False)])
    monkeypatch.setattr(botmod, "PENDING_TTL", -1)
    app.hold_for_payment(1, [(FULL, False)])
    assert app.take_pending(1) == []


def test_confirmation_survives_a_refused_message_effect(tmp_path):
    app = make_app(tmp_path)
    m = payment(1, app.s.products["pack"])
    m.answer.side_effect = [TelegramBadRequest(method=MagicMock(), message="EFFECT_ID_INVALID"), None]
    asyncio.run(app.paid(m, make_bot()))
    assert "+10 downloads" in m.answer.await_args.args[0] and "message_effect_id" not in m.answer.await_args.kwargs


# ---- too large -> audio ---------------------------------------------------------------
def test_too_large_video_offers_the_sound(tmp_path, monkeypatch):
    def big(*a):
        raise TooLargeError()
    monkeypatch.setattr(botmod, "download", big)
    app = make_app(tmp_path)
    m = make_msg("https://a.com/long")
    run(app, m)
    (button,) = buttons(m.status.edit_text.await_args.kwargs["reply_markup"])
    assert button.text == "🎵 MP3" and app.recall(button.callback_data[2:]) == "https://a.com/long"


@pytest.mark.parametrize("minutes,kbps", [(3, 192), (40, 160), (60, 96), (120, 48), (300, None)])
def test_long_audio_gets_a_bitrate_that_fits(minutes, kbps):
    limit = 49 * 1024 * 1024
    assert mp3_bitrate(minutes * 60, limit) == kbps
    if kbps:
        assert kbps * 1000 / 8 * minutes * 60 < limit
    assert mp3_bitrate(None, limit) == 192


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_long_audio_is_really_encoded_smaller(tmp_path, monkeypatch):
    """The bitrate is chosen after yt-dlp has read the metadata: check it reaches ffmpeg."""
    import functools
    import http.server
    import threading

    import yt_dlp
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=60", "-b:a", "128k",
                    str(tmp_path / "talk.m4a")], check=True)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = yt_dlp.YoutubeDL.process_video_result

    def with_duration(self, info, download=True):
        info["duration"] = 60  # direct files carry no duration, real sites do
        return real(self, info, download)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "process_video_result", with_duration)
    monkeypatch.setattr(media, "shrink_mp3", lambda *a: pytest.fail("encoded twice"))  # the first pass must fit
    url = f"http://127.0.0.1:{server.server_port}/talk.m4a"
    seen = []
    try:
        limit = 500_000  # 192 kbps would need 1.4 MB, 64 kbps fits
        path, _ = media._fetch(url, tmp_path / "out", limit, allow_generic=True, audio=True, on_progress=seen.append)
        assert path.suffix == ".mp3" and 400_000 < path.stat().st_size <= limit
        assert seen and 0 < seen[-1] <= 1
        with pytest.raises(TooLargeError):
            media._fetch(url, tmp_path / "out2", 200_000, allow_generic=True, audio=True)
    finally:
        server.shutdown()


# ---- progress ---------------------------------------------------------------------------
def test_progress_bar_is_shown_and_stops(tmp_path, monkeypatch):
    import time
    video = tmp_path / "p.mp4"
    video.write_bytes(b"x")

    def slow(*a):
        a[8](0.42)
        time.sleep(0.15)
        a[8](0.10)  # the audio track starts from zero: the bar must not go back
        time.sleep(0.05)
        return video, {"title": "T", "domain": "a.com"}
    monkeypatch.setattr(botmod, "download", slow)
    monkeypatch.setattr(botmod, "PROGRESS_EVERY", 0.02)
    app = make_app(tmp_path)
    m = make_msg("https://a.com/v")
    run(app, m)
    texts = [c.args[0] for c in m.status.edit_text.await_args_list]
    assert texts == ["⏳ Downloading…\n▰▰▰▰▱▱▱▱▱▱ 42%", "📤 Sending the file…"]


# ---- web page -> bot ------------------------------------------------------------------------
@pytest.mark.parametrize("url,back", [
    ("https://www.youtube.com/shorts/aBcDeF12345", "https://youtube.com/shorts/aBcDeF12345"),
    ("https://vm.tiktok.com/ZMabc123", "https://vm.tiktok.com/ZMabc123"),
    ("https://a.com/ж?x=1", "https://a.com/ж?x=1"),
])
def test_links_survive_the_trip_through_a_start_parameter(url, back):
    token = link_to_start(url)
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token) and link_from_start(token) == back


@pytest.mark.parametrize("arg", ["", "pro", "u_", "u_%%%", "u_a", "u_" + "_" * 10, "ref_1"])
def test_bad_start_parameters_are_not_links(arg):
    assert link_from_start(arg) is None or link_from_start(arg).startswith("https://")


def test_long_or_plain_http_links_do_not_fit():
    assert link_to_start("https://a.com/" + "x" * 60) is None and link_to_start("http://a.com/") is None


def test_start_with_a_link_downloads_at_once_and_records_the_source(tmp_path):
    app = make_app(tmp_path)
    m = start(app, link_to_start("https://vm.tiktok.com/ZMabc123"))
    m.reply_video.assert_awaited_once()
    s = app.db.stats(1)
    assert s["sources"] == [("web", 1, 0)] and s["events"]["web_open"] == 1


def test_start_with_a_link_to_a_private_address_is_refused(tmp_path, monkeypatch, fake_download):
    monkeypatch.setattr(botmod, "resolve_url", media.resolve_url)
    m = start(make_app(tmp_path), link_to_start("https://127.0.0.1/x"))
    assert "valid public link" in m.reply.await_args.args[0] and fake_download == []


@pytest.mark.skipif(not shutil.which("deno"), reason="needs deno")
def test_the_page_packs_links_exactly_like_the_bot_reads_them():
    links = ["https://www.youtube.com/shorts/aBcDeF12345?si=q", "https://vm.tiktok.com/ZMabc123/", "https://a.com/%D0%B6?b=1&utm_source=x",
             "https://www.instagram.com/reel/ABCDEFGHIJK/?igsh=zz", "https://a.com/" + "x" * 60, "http://a.com/v"]
    code = (f'import {{findLink,toStart}} from "{(ROOT / "web/link.js").as_uri()}";'
            f"console.log(JSON.stringify({json.dumps(links)}.map(l=>toStart(findLink(l)))))")
    out = json.loads(subprocess.run(["deno", "eval", code], capture_output=True, text=True, check=True).stdout)
    assert [link_from_start(x) if x else None for x in out] == [
        "https://youtube.com/shorts/aBcDeF12345", "https://vm.tiktok.com/ZMabc123", "https://a.com/%D0%B6?b=1",
        "https://instagram.com/reel/ABCDEFGHIJK", None, None]


def test_web_page_builds_in_every_language(tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_web
    langs = build_web.build("SaveBoxBot", "https://x.github.io/SaveBox", tmp_path / "site")
    assert set(langs) == set(SUPPORTED)
    for lang in langs:
        page = (tmp_path / "site" / ("" if lang == "en" else lang) / "index.html").read_text(encoding="utf-8")
        assert "{{" not in page and f'lang="{lang}"' in page and 'data-bot="SaveBoxBot"' in page
    assert json.loads((tmp_path / "site/manifest.webmanifest").read_text())["share_target"]["method"] == "GET"
    for bad in ('x"><script>', "", "ab"):
        with pytest.raises(ValueError):
            build_web.build(bad, "https://x.github.io/", tmp_path / "bad")


# ---- sources, shop, profile --------------------------------------------------------------------
@pytest.mark.parametrize("arg,source", [("", "direct"), ("src_TikTok", "tiktok"), ("src_<b>", "b"), ("src_", "other"),
                                        ("ref_5", "referral"), ("_tgr_abc", "affiliate"), ("u_abc", "web"), ("zzz", "other")])
def test_start_source(arg, source):
    assert start_source(arg) == source


def test_stats_show_stars_per_source(tmp_path):
    app = make_app(tmp_path)
    start(app, "src_tiktok", uid=1)
    start(app, "src_tiktok", uid=2)
    start(app, "", uid=3)
    asyncio.run(app.paid(payment(2, app.s.products["pack"]), make_bot()))
    assert app.db.stats(1)["sources"] == [("tiktok", 2, 25), ("direct", 1, 0)]
    assert "tiktok 2 (25⭐)" in botmod.format_stats(app.db.stats(1))


def test_shop_promises_only_what_pro_really_has(tmp_path):
    same = make_app(tmp_path).shop_text("en")
    assert "MB" not in same and "up to 10 links" in same and "{" not in same
    assert "up to 500 MB" in make_app(tmp_path, pro_max_mb=500).shop_text("en")
    for lang in SUPPORTED:
        assert "{" not in make_app(tmp_path, pro_max_mb=500).shop_text(lang)


def test_profile_texts_are_published_and_never_break_the_start():
    b = SimpleNamespace(set_my_commands=AsyncMock(), set_my_description=AsyncMock(), set_my_short_description=AsyncMock())
    asyncio.run(publish_profile(b))
    assert b.set_my_description.await_count == len(SUPPORTED)
    b.set_my_description.side_effect = TelegramRetryAfter(method=MagicMock(), message="x", retry_after=900)
    b.set_my_commands.reset_mock()
    asyncio.run(publish_profile(b))
    assert b.set_my_commands.await_count == 1
    for lang in SUPPORTED:
        assert len(T[lang]["about"]) <= 512 and len(T[lang]["short_about"]) <= 120
