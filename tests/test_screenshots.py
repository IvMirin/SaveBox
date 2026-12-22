"""Screenshot -> link, the bill ceiling, and the ad network."""
import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from savebox import bot as botmod
from savebox import vision
from savebox.adsgram import parse_ad
from savebox.media import find_urls
from savebox.vision import Shot, VisionError, find_by_title, parse_answer, request_body, same_title
from test_bot import buttons, fake_download, make_app, make_bot, make_msg

USES = (fake_download,)
JPEG = b"\xff\xd8\xff" + b"0" * 50


def answer(**k):
    body = {"links": [], "platform": "other", "title": "", "author": "", **k}
    return {"stop_reason": "end_turn", "content": [{"type": "thinking"}, {"type": "text", "text": json.dumps(body)}]}


def photo_msg(uid=1, chat="private"):
    m = make_msg("", uid=uid, chat=chat)
    m.text, m.document = None, None
    m.photo = [SimpleNamespace(file_id="s", file_size=10), SimpleNamespace(file_id="L", file_size=len(JPEG))]
    return m


def send(app, m, shot, monkeypatch, found=None):
    reader = AsyncMock(side_effect=shot) if isinstance(shot, Exception) else AsyncMock(return_value=shot)
    monkeypatch.setattr(botmod, "read_screenshot", reader)
    monkeypatch.setattr(botmod, "find_by_title", lambda s: found)
    b = make_bot()
    b.download = AsyncMock(return_value=io.BytesIO(JPEG))
    asyncio.run(app.handle_link(m, b))
    return reader, b


# ---- links without https ------------------------------------------------------------
@pytest.mark.parametrize("text,want", [
    ("vm.tiktok.com/ZM12/", ["https://vm.tiktok.com/ZM12/"]),
    ("look: www.instagram.com/reel/C_a-1/?igsh=x, nice", ["https://www.instagram.com/reel/C_a-1/?igsh=x"]),
    ("youtu.be/a1B2 and x.com/u/status/1", ["https://youtu.be/a1B2", "https://x.com/u/status/1"]),
    ("https://a.com/1 b.com/2", ["https://a.com/1"]),
    ("mail me@a.com/x or example.com or 1/2 and и/или", []), ("", []),
])
def test_links_are_found_the_way_people_type_them(text, want):
    assert find_urls(text) == want


# ---- the model's answer is only data ---------------------------------------------------
def test_request_is_cheap_and_strict():
    body = request_body(JPEG, "claude-haiku-5-5")
    assert body["model"] == "claude-haiku-5-5" and body["thinking"] == {"type": "disabled"} and body["max_tokens"] <= 1000
    assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert not {"tools", "temperature"} & set(body)
    assert body["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"


def test_cut_off_links_and_home_pages_are_dropped():
    shot = parse_answer(answer(links=["youtube.com/watch?v=dQw4w9…", "https://www.tiktok.com/", "tiktok.com/@a/video/1...",
                                      "x.com/u/status/12", "javascript:alert(1)", "https://x.com/u/status/12"], platform="x"))
    assert shot.links == ["https://x.com/u/status/12"] and shot.platform == "x"


@pytest.mark.parametrize("bad", [
    {"stop_reason": "refusal", "content": []}, {"stop_reason": "max_tokens", "content": []},
    {"stop_reason": "end_turn", "content": [{"type": "text", "text": "no json"}]},
    {"stop_reason": "end_turn", "content": [{"type": "text", "text": "[]"}]}, {},
])
def test_strange_answers_are_an_error_not_a_crash(bad):
    with pytest.raises(VisionError):
        parse_answer(bad)


# ---- search by title --------------------------------------------------------------------
def test_title_search_takes_a_close_match_only():
    shot = Shot(platform="youtube", title="How to bake bread at home", author="Baker")
    hits = [{"id": "AAAAAAAAAAA", "title": "How to bake bread at home", "channel": "Copycat", "duration": 700},
            {"id": "BBBBBBBBBBB", "title": "How to bake bread at home!", "channel": "Baker", "duration": 700},
            {"id": "CCCCCCCCCCC", "title": "Ten cat videos", "channel": "Baker", "duration": 60}]
    asked = []
    found = find_by_title(shot, lambda q: asked.append(q) or hits)
    assert found == ("https://www.youtube.com/watch?v=BBBBBBBBBBB", "How to bake bread at home!")
    assert asked == ["ytsearch5:How to bake bread at home Baker"]
    assert find_by_title(shot, lambda q: hits[2:]) is None
    short = [dict(hits[1], duration=40)]
    assert "/shorts/BBBBBBBBBBB" in find_by_title(shot, lambda q: short)[0]  # Shorts stay free
    assert find_by_title(Shot(platform="tiktok", title="How to bake bread"), lambda q: 1 / 0) is None  # no open search


def test_titles_cut_off_on_the_screen_still_match():
    assert same_title("How to bake bread at…", "How to bake bread at home in ten steps") > 0.95
    assert same_title("How to bake bread", "How to bake bread at home in ten steps") < 0.8


# ---- in the chat ---------------------------------------------------------------------------
def test_link_from_a_screenshot_is_downloaded_at_once(tmp_path, monkeypatch):
    app = make_app(tmp_path, anthropic_api_key="k")
    m = photo_msg()
    reader, b = send(app, m, Shot(links=["https://a.com/v"]), monkeypatch)
    m.reply_video.assert_awaited_once()
    assert b.download.await_args.args[0].file_id == "L"  # the biggest size
    assert reader.await_args.args == (JPEG, "k", "claude-haiku-5-5")


def test_a_match_by_title_is_confirmed_first(tmp_path, monkeypatch):
    app = make_app(tmp_path, anthropic_api_key="k")
    m = photo_msg()
    send(app, m, Shot(platform="youtube", title="T"), monkeypatch, found=("https://a.com/v", "Bread"))
    m.reply_video.assert_not_awaited()
    text, markup = m.status.edit_text.await_args.args[0], m.status.edit_text.await_args.kwargs["reply_markup"]
    assert "Bread" in text and app.db.get_user(1)["daily_count"] == 0
    c = SimpleNamespace(data=buttons(markup)[0].callback_data, from_user=m.from_user, message=make_msg(), answer=AsyncMock())
    asyncio.run(app.cb_shot(c, make_bot()))
    c.message.reply_video.assert_awaited_once()


def test_nothing_readable_gives_a_hint_for_that_app(tmp_path, monkeypatch):
    app = make_app(tmp_path, anthropic_api_key="k")
    m = photo_msg()
    send(app, m, Shot(platform="tiktok", title="x"), monkeypatch)
    assert "TikTok" in m.status.edit_text.await_args.args[0]
    m = photo_msg()
    send(app, m, VisionError("HTTP 529"), monkeypatch)
    assert "Copy link" in m.status.edit_text.await_args.args[0]
    assert app.db.stats(1)["events"]["shot_fail"] == 1


def test_the_bill_has_a_ceiling(tmp_path, monkeypatch):
    app = make_app(tmp_path, anthropic_api_key="k", shots_free=2, shots_total=3)
    read = [send(app, photo_msg(uid), Shot(), monkeypatch)[0].await_count for uid in (1, 1, 1, 2, 3)]
    assert read == [1, 1, 0, 1, 0]


def test_pictures_are_not_sent_anywhere_without_a_key_or_a_call(tmp_path, monkeypatch):
    m = photo_msg()
    assert send(make_app(tmp_path), m, Shot(), monkeypatch)[0].await_count == 0
    assert "Copy link" in m.reply.await_args.args[0]
    group = photo_msg(chat="group")
    assert send(make_app(tmp_path, anthropic_api_key="k"), group, Shot(), monkeypatch)[0].await_count == 0


def test_only_pictures_the_api_accepts():
    assert vision.image_type(JPEG) == "image/jpeg" and vision.image_type(b"GIF89a") is None
    with pytest.raises(VisionError):
        asyncio.run(vision.read_screenshot(b"GIF89a", "k", "m"))


# ---- big files go to the page ------------------------------------------------------------------
def test_too_big_for_telegram_offers_the_page(tmp_path, monkeypatch):
    from savebox.media import TooLargeError

    def big(*a):
        raise TooLargeError()
    monkeypatch.setattr(botmod, "download", big)
    app = make_app(tmp_path, web_server=True, web_url="https://p.example/")
    free = make_msg("https://a.com/v?x=1&y=2")
    asyncio.run(app.handle_link(free, make_bot()))
    assert "500 MB" in free.status.edit_text.await_args.args[0]
    assert app.take_pending(1)
    app.db.grant_pro(1, 30)
    pro = make_msg("https://a.com/v?x=1&y=2")
    asyncio.run(app.handle_link(pro, make_bot()))
    links = [b.url for b in buttons(pro.status.edit_text.await_args.kwargs["reply_markup"]) if b.url]
    assert links == ["https://p.example/?pro=1&url=https%3A%2F%2Fa.com%2Fv%3Fx%3D1%26y%3D2"]


# ---- ad network ------------------------------------------------------------------------------------
AD = {"text_html": "<b>Play</b> Ad. 18+", "click_url": "https://api.adsgram.ai/short/x", "button_name": "Go",
      "image_url": "https://images.adsgram.ai/1", "button_reward_name": "Claim", "reward_url": "https://api.adsgram.ai/r"}


def test_only_a_complete_ad_is_an_ad():
    ad = parse_ad(AD)
    assert [b[0] for b in ad.buttons] == ["Go", "Claim"] and ad.image
    for bad in (None, [], "no ads", {}, {**AD, "click_url": "javascript:1"}, {**AD, "text_html": None}):
        assert parse_ad(bad) is None


def net_bot():
    b = make_bot()
    b.send_photo = AsyncMock()
    return b


def test_network_fills_only_the_empty_slot(tmp_path, monkeypatch):
    fetch = AsyncMock(return_value=parse_ad(AD))
    monkeypatch.setattr(botmod, "fetch_ad", fetch)
    app = make_app(tmp_path, free_downloads_per_day=9, adsgram_block=77, adsgram_token="tok")
    b = net_bot()
    asyncio.run(app.handle_link(make_msg("https://a.com/1"), b))
    assert fetch.await_args.args == (77, "tok", 1, "en")
    kw = b.send_photo.await_args.kwargs
    assert kw["protect_content"] and "📢" in kw["caption"] and buttons(kw["reply_markup"])[-1].callback_data == "m:pro"
    ad = app.db.ad_create(placement="file", text="Direct", url="https://s.example")
    app.db.ad_set_active(ad, 1)
    asyncio.run(app.handle_link(make_msg("https://a.com/2"), b))
    assert fetch.await_count == 1 and app.db.ad_get(ad)["views"] == 1  # a direct sponsor comes first
    app.db.grant_pro(1, 30)
    asyncio.run(app.handle_link(make_msg("https://a.com/3"), b))
    assert fetch.await_count == 1 and app.db.stats(1)["events"]["net_ad_view"] == 1


def test_a_broken_picture_does_not_lose_the_ad(tmp_path):
    app, b = make_app(tmp_path), net_bot()
    b.send_photo.side_effect = TelegramBadRequest(method=MagicMock(), message="wrong file")
    asyncio.run(app.send_net_ad(b, 1, parse_ad(AD), "en"))
    assert b.send_message.await_args.kwargs["protect_content"]


def test_privacy_names_every_service_that_is_on(tmp_path):
    m = make_msg("/privacy")
    asyncio.run(make_app(tmp_path).cmd_privacy(m))
    assert not any(w in m.answer.await_args.args[0] for w in ("Anthropic", "AdsGram"))
    app = make_app(tmp_path, anthropic_api_key="k", adsgram_block=1, web_server=True, web_url="https://p.example/")
    asyncio.run(app.cmd_privacy(m))
    assert all(w in m.answer.await_args.args[0] for w in ("Anthropic", "AdsGram", "10 minutes"))
