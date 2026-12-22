"""YouTube plan rule: Shorts on the free plan, full videos and music with PRO or extra (paid/bonus) downloads."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aiogram.types import SentGuestMessage

from savebox import bot as botmod
from savebox.bot import build_dispatcher
from savebox.db import DB
from savebox.media import NeedsProError, free_youtube_filter, youtube_kind
from test_bot import buttons, make_app, make_bot, make_msg, run
from test_bot import fake_download

USES = (fake_download,)  # autouse fixture from test_bot: no real downloads

SHORT = "https://www.youtube.com/shorts/aBcDeF12345"
FULL = "https://www.youtube.com/watch?v=aBcDeF12345"


@pytest.mark.parametrize("url,kind", [
    (SHORT, "shorts"),
    ("https://youtube.com/shorts/aBcDeF12345?si=xyz", "shorts"),
    ("https://m.youtube.com/shorts/aBcDeF12345/", "shorts"),
    (FULL, "full"),
    ("https://youtu.be/aBcDeF12345", "full"),
    ("https://music.youtube.com/watch?v=aBcDeF12345", "full"),
    ("https://www.youtube.com/embed/aBcDeF12345", "full"),
    ("https://www.youtube.com/playlist?list=PL123", "full"),
    ("https://music.youtube.com/shorts/aBcDeF12345", "full"),  # music is never "Shorts"
    ("https://www.youtube.com/shorts/", "full"),
    ("https://studio.youtube.com/watch?v=aBcDeF12345", "full"),  # review finding: alias hosts
    ("https://gaming.youtube.com/watch?v=aBcDeF12345", "full"),
    ("https://www.youtubekids.com/watch?v=aBcDeF12345", "full"),
    ("https://youtube.googleapis.com/v/aBcDeF12345", "full"),
    ("https://YOUTUBE.com/shorts/aBcDeF12345", "shorts"),
    ("https://notyoutube.com/shorts/aBcDeF12345", None),
    ("https://vimeo.com/123", None),
])
def test_youtube_links_are_classified_by_the_link_alone(url, kind):
    assert youtube_kind(url) == kind


def test_paid_only_reservation_never_touches_the_free_quota(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    d.ensure_user(1, "en")
    assert d.reserve_download(1, 3, paid_only=True) == "need_pro"
    assert d.usage(1, 3)["left"] == 3
    d.grant_pro(1, 30)
    assert d.reserve_download(1, 3, paid_only=True) == "pro"


def test_free_user_downloads_shorts(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg(SHORT)
    run(app, m)
    m.reply_video.assert_awaited_once()
    assert fake_download[0]["height"] == app.s.free_max_height


def test_free_user_gets_a_pro_offer_for_a_full_video_and_keeps_the_quota(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg(FULL)
    run(app, m)
    assert fake_download == []
    text = m.reply.await_args.args[0]
    assert "Full YouTube videos" in text
    shop = buttons(m.reply.await_args.kwargs["reply_markup"])
    assert len(shop) == 3 and "100 ⭐" in shop[0].text  # month, year, pack
    assert app.db.usage(1, app.s.free_downloads_per_day)["left"] == app.s.free_downloads_per_day
    assert app.db.stats(1)["events"]["yt_pro_gate"] == 1


def test_full_video_mp3_is_paid_too(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg("/mp3 " + FULL)
    asyncio.run(app.cmd_mp3(m, make_bot()))
    assert fake_download == []
    assert "Full YouTube videos" in m.reply.await_args.args[0]


def test_extra_downloads_unlock_one_full_video(tmp_path, fake_download):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.apply_payment(1, "c1", 25, app.s.products["pack"])
    m = make_msg(FULL)
    run(app, m)
    m.reply_video.assert_awaited_once()
    u = app.db.usage(1, app.s.free_downloads_per_day)
    assert u["bonus"] == app.s.pack_downloads - 1 and u["left"] == app.s.free_downloads_per_day


def test_pro_downloads_full_videos_in_pro_quality(tmp_path, fake_download):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.grant_pro(1, 30)
    m = make_msg(FULL)
    run(app, m)
    m.reply_video.assert_awaited_once()
    assert fake_download[0]["height"] == app.s.pro_max_height


def test_failed_full_video_gives_the_extra_download_back(tmp_path, monkeypatch):
    from savebox import bot as botmod
    from savebox.media import MediaError

    def boom(*a):
        raise MediaError("x")
    monkeypatch.setattr(botmod, "download", boom)
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.apply_payment(1, "c1", 25, app.s.products["pack"])
    run(app, make_msg(FULL))
    assert app.db.usage(1, app.s.free_downloads_per_day)["bonus"] == app.s.pack_downloads


@pytest.mark.parametrize("mode,url,allowed", [("all", FULL, True), ("none", SHORT, False), ("shorts", SHORT, True)])
def test_yt_free_switch(tmp_path, fake_download, mode, url, allowed):
    app = make_app(tmp_path, youtube_free=mode)
    m = make_msg(url)
    run(app, m)
    assert bool(fake_download) is allowed


def test_other_sites_are_not_affected(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg("https://vimeo.com/123")
    run(app, m)
    m.reply_video.assert_awaited_once()


def test_youtube_notice_in_a_group_is_private_to_the_asker(tmp_path):
    app = make_app(tmp_path)
    m = make_msg("/dl " + FULL, chat="supergroup")
    run(app, m)
    kw = m.answer.await_args.kwargs
    assert kw["ephemeral_message_parameters"].receiver_user_id == 1
    assert buttons(kw["reply_markup"])[0].url.endswith("?start=pro")


# ---- guest mode adapter ---------------------------------------------------
def test_guest_reserve_applies_the_youtube_rule_and_refunds(tmp_path):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=7, language_code="en"), "guest")
    assert asyncio.run(app._g_reserve(7, FULL)) == "yt_pro"
    assert asyncio.run(app._g_reserve(7, SHORT)) is True
    assert app.db.usage(7, app.s.free_downloads_per_day)["left"] == app.s.free_downloads_per_day - 1
    assert asyncio.run(app._g_reserve(7, SHORT)) == "busy"  # one job per user
    asyncio.run(app._g_release(7))
    asyncio.run(app._g_done(7, False))
    assert 7 not in app.active
    assert app.db.usage(7, app.s.free_downloads_per_day)["left"] == app.s.free_downloads_per_day
    assert app.db.stats(1)["events"]["new_user"] == 1


def test_guest_download_uses_its_own_directory_and_counts_success(tmp_path, fake_download):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=7, language_code="en"), "guest")
    asyncio.run(app._g_reserve(7, SHORT))
    path, title = asyncio.run(app._g_download(SHORT, 7))
    assert title == "T" and fake_download[0]["height"] == app.s.free_max_height
    assert fake_download[0]["free_youtube"] == "shorts"
    asyncio.run(app._g_done(7, True))
    assert app.db.get_user(7)["total_downloads"] == 1 and app.db.stats(1)["events"]["guest_ok"] == 1


def test_guest_handler_translates_core_keys(tmp_path):
    app = make_app(tmp_path, guest_mode=True, guest_staging_chat_id=-100)
    h = app.guest_handler(SimpleNamespace(answer_guest_query=AsyncMock()))
    assert h.t("ru", "error") == app.guest_handler(None).t("ru", "failed")
    assert "Shorts" in h.t("en", "yt_pro") and "{" not in h.t("en", "limit")


@pytest.mark.parametrize("enabled,staging,registered", [(False, -100, False), (True, 0, False), (True, -100, True)])
def test_guest_mode_is_registered_only_when_switched_on_and_configured(tmp_path, enabled, staging, registered):
    app = make_app(tmp_path, guest_mode=enabled, guest_staging_chat_id=staging)
    dp = build_dispatcher(app)
    assert bool(dp.guest_message.handlers) is registered


# ---- second layer: metadata check inside yt-dlp (review findings 1 and 2) ----------
@pytest.mark.parametrize("rule,info,allowed", [
    ("shorts", {"extractor_key": "Youtube", "duration": 59}, True),
    ("shorts", {"extractor_key": "Youtube", "duration": 180}, True),
    ("shorts", {"extractor_key": "Youtube", "duration": 181}, False),   # /shorts/<id of a long video>
    ("shorts", {"extractor_key": "Youtube"}, False),                    # unknown length: not free
    ("shorts", {"extractor_key": "YoutubeTab", "duration": 3600}, False),
    ("none", {"extractor_key": "Youtube", "duration": 30}, False),
    ("", {"extractor_key": "Youtube", "duration": 3600}, True),          # PRO / paid download
    ("shorts", {"extractor_key": "Vimeo", "duration": 3600}, True),      # other sites unaffected
    ("shorts", {"extractor_key": "Youtube", "duration": 3600, "is_live": True}, False),
])
def test_metadata_rule(rule, info, allowed):
    blocked = {}
    reason = free_youtube_filter(rule, blocked)(info, incomplete=False)
    assert (reason is None) is allowed
    if not allowed and not info.get("is_live"):
        assert blocked == {"youtube": True}


def test_incomplete_playlist_entries_are_not_judged_early():
    assert free_youtube_filter("shorts", {})({"extractor_key": "Youtube"}, incomplete=True) is None


def test_long_video_behind_a_shorts_link_is_refunded_and_offered_pro(tmp_path, monkeypatch):
    def long_video(*a):
        assert a[7] == "shorts"  # the free download carried the rule
        raise NeedsProError()
    monkeypatch.setattr(botmod, "download", long_video)
    app = make_app(tmp_path)
    m = make_msg(SHORT)
    run(app, m)
    assert "Full YouTube videos" in m.reply.await_args.args[0]
    m.status.delete.assert_awaited_once()
    assert app.db.usage(1, app.s.free_downloads_per_day)["left"] == app.s.free_downloads_per_day
    assert app.db.stats(1)["events"]["yt_pro_gate"] == 1


def test_paid_youtube_files_are_cached_apart_from_free_ones(tmp_path, fake_download):
    """A long video behind a /shorts/ link downloaded with a PAID credit must not reach free users from cache."""
    app = make_app(tmp_path, free_downloads_per_day=1)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.apply_payment(1, "c1", 25, app.s.products["pack"])
    run(app, make_msg("https://www.youtube.com/shorts/OtHeR123456"))  # user 1: free daily download
    run(app, make_msg(SHORT))                                           # user 1: paid credit, no YouTube rule
    assert fake_download[1]["free_youtube"] == ""
    run(app, make_msg(SHORT, uid=2))                                    # user 2: free -> must not hit that cache
    assert len(fake_download) == 3 and fake_download[2]["free_youtube"] == "shorts"


# ---- guest mode: language, one job per user, answers (review findings 3-5) ----------
def guest_message(uid, lang, text):
    m = SimpleNamespace(text=text, caption=None, guest_query_id=f"q{uid}",
                        from_user=SimpleNamespace(id=uid, language_code=lang))
    return m


def guest_bot():
    b = SimpleNamespace(answer_guest_query=AsyncMock(return_value=SentGuestMessage(inline_message_id="i")),
                        send_video=AsyncMock(), edit_message_media=AsyncMock(), edit_message_text=AsyncMock(),
                        delete_message=AsyncMock())
    return b


def test_guest_user_keeps_the_language_from_telegram(tmp_path):
    app = make_app(tmp_path, guest_mode=True, guest_staging_chat_id=-100)
    asyncio.run(app.on_guest(guest_message(8, "ru", FULL), guest_bot()))
    assert app.db.get_user(8)["language"] == "ru"
    assert app.db.stats(1)["events"]["new_user"] == 1


def test_guest_request_waits_for_a_running_private_download(tmp_path, fake_download):
    app = make_app(tmp_path, guest_mode=True, guest_staging_chat_id=-100)
    app.ensure(SimpleNamespace(id=9, language_code="en"))
    app.active.add(9)
    b = guest_bot()
    asyncio.run(app.on_guest(guest_message(9, "en", SHORT), b))
    assert fake_download == []
    assert "previous download" in b.answer_guest_query.await_args.kwargs["result"].input_message_content.message_text


def test_guest_cap_text_has_no_raw_placeholders(tmp_path):
    app = make_app(tmp_path, guest_mode=True, guest_staging_chat_id=-100)
    assert "{" not in app.guest_handler(None).t("en", "cap")


def test_bad_bot_settings_in_env_do_not_stop_the_start(monkeypatch):
    monkeypatch.setenv("TG_SYNC_SETTINGS", "1")
    monkeypatch.setenv("TG_CAN_JOIN_GROUPS", "maybe")
    assert asyncio.run(botmod.apply_bot_settings(SimpleNamespace())) is False
