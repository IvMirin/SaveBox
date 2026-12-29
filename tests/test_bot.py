import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

from savebox import bot as botmod
from savebox.bot import App, build_dispatcher
from savebox.config import Settings
from savebox.db import DB, now
from savebox.media import MediaError, PrivateError, TooLargeError, UnsupportedError

ME = SimpleNamespace(id=100, username="SaveBoxBot")
SUB_LINK = "https://t.me/$invoice"


def make_app(tmp_path, **kw):
    kw.setdefault("free_downloads_per_day", 2)
    kw.setdefault("ad_from", 1)  # the start of ads has its own tests: tests/test_plans.py
    kw.setdefault("web_guest_per_day", 1)
    kw.setdefault("web_ad_file", "")
    s = Settings(bot_token="x:y", database_path=str(tmp_path / "t.db"), **kw)
    return App(s, DB(s.database_path))


def make_msg(text="", uid=1, chat="private", reply_to=None):
    status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    sent_video = SimpleNamespace(video=SimpleNamespace(file_id="VID"), animation=None, document=None)
    sent_audio = SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))
    sent_doc = SimpleNamespace(document=SimpleNamespace(file_id="DOC"))
    m = MagicMock(spec=Message)
    m.text, m.caption, m.reply_to_message = text, None, reply_to
    m.entities = m.caption_entities = m.media_group_id = None
    m.chat = SimpleNamespace(type=chat, id=-5 if chat != "private" else uid)
    m.from_user = SimpleNamespace(id=uid, language_code="en")
    m.reply = AsyncMock(return_value=status)
    m.reply_video = AsyncMock(return_value=sent_video)
    m.reply_audio = AsyncMock(return_value=sent_audio)
    m.reply_document = AsyncMock(return_value=sent_doc)
    m.reply_animation = AsyncMock()
    m.answer = AsyncMock()
    m.answer_photo = AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PIC")]))
    m.status = status
    return m


def make_bot():
    return SimpleNamespace(
        me=AsyncMock(return_value=ME), send_message=AsyncMock(), send_chat_action=AsyncMock(),
        send_invoice=AsyncMock(), create_invoice_link=AsyncMock(return_value=SUB_LINK),
        refund_star_payment=AsyncMock(), edit_user_star_subscription=AsyncMock(),
    )


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


@pytest.fixture(autouse=True)
def fake_download(monkeypatch, tmp_path):
    calls = []
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    audio = tmp_path / "v.mp3"
    audio.write_bytes(b"x" * 10)

    def fake(url, out, max_bytes, max_height, timeout, generic, is_audio, free_youtube="", on_progress=None):
        calls.append({"max_bytes": max_bytes, "height": max_height, "audio": is_audio, "free_youtube": free_youtube})
        return (audio if is_audio else video), {"title": "T", "domain": "a.com", "width": 640, "height": 360,
                                                 "duration": 5, "performer": None}

    monkeypatch.setattr(botmod, "resolve_url", lambda u: u)
    monkeypatch.setattr(botmod, "download", fake)
    return calls


def run(app, m, b=None):
    asyncio.run(app.handle_link(m, b or make_bot()))


# ---- link -> file --------------------------------------------------------
def test_success_sends_video_with_metadata_buttons_and_tag(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg("hi https://a.com/v")
    run(app, m)
    kw = m.reply_video.await_args.kwargs
    assert (kw["width"], kw["height"], kw["duration"]) == (640, 360, 5)
    assert kw["caption"] == "T\n\n@SaveBoxBot"  # free users carry the bot tag
    audio_btn, share_btn = buttons(kw["reply_markup"])
    assert audio_btn.callback_data.startswith("a:") and "ref_1" in share_btn.url
    m.status.delete.assert_awaited_once()
    assert app.db.get_user(1)["daily_count"] == 1 and 1 not in app.active
    # free daily downloads carry the YouTube rule into yt-dlp's metadata check
    assert fake_download == [{"max_bytes": 49 * 1024 * 1024, "height": 720, "audio": False, "free_youtube": "shorts"}]


def test_pro_gets_higher_quality_bigger_files_and_no_tag(tmp_path, fake_download):
    app = make_app(tmp_path, pro_max_mb=1900, bot_api_url="http://x")
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.grant_pro(1, 30)
    m = make_msg("https://a.com/v")
    run(app, m)
    assert fake_download[0] == {"max_bytes": 1900 * 1024 * 1024, "height": 1080, "audio": False, "free_youtube": ""}
    assert m.reply_video.await_args.kwargs["caption"] == "T"


def test_second_request_is_served_from_cache_without_downloading(tmp_path, fake_download):
    app = make_app(tmp_path, free_downloads_per_day=5)
    run(app, make_msg("https://a.com/v?utm_source=tg"))
    m = make_msg("https://a.com/v", uid=2)
    run(app, m)
    assert len(fake_download) == 1
    assert m.reply_video.await_args.args[0] == "VID"
    m.reply.assert_not_awaited()  # no "downloading" message: the file comes at once
    assert app.db.stats(1)["events"]["cache_hit"] == 1 and app.db.get_user(2)["daily_count"] == 1


def test_stale_cache_entry_is_dropped_and_downloaded_again(tmp_path, fake_download):
    app = make_app(tmp_path, free_downloads_per_day=5)
    run(app, make_msg("https://a.com/v"))
    m = make_msg("https://a.com/v")
    good = m.reply_video.return_value
    m.reply_video.side_effect = [TelegramBadRequest(method=MagicMock(), message="wrong file identifier"), good]
    run(app, m)
    assert len(fake_download) == 2 and m.reply_video.await_count == 2


def test_video_rejected_falls_back_to_document(tmp_path):
    app = make_app(tmp_path)
    m = make_msg("https://a.com/v")
    m.reply_video.side_effect = TelegramBadRequest(method=MagicMock(), message="bad")
    run(app, m)
    m.reply_document.assert_awaited_once()
    assert app.db.cache_get(botmod.cache_key("https://a.com/v", "video:720:49"), 30)["kind"] == "document"


@pytest.mark.parametrize("exc,key", [
    (MediaError("x"), "failed"), (TooLargeError(), "too_large"), (RuntimeError("x"), "failed"),
    (UnsupportedError("x"), "unsupported"), (PrivateError("x"), "private"),
])
def test_failures_are_free_and_reported(tmp_path, monkeypatch, exc, key):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(botmod, "download", boom)
    app = make_app(tmp_path)
    m = make_msg("https://a.com/v")
    run(app, m)
    assert app.db.get_user(1)["daily_count"] == 0  # refunded
    assert m.status.edit_text.await_args.args[0].startswith(botmod.t("en", key, mb=49))
    assert 1 not in app.active


def test_too_large_for_free_user_sells_pro_when_pro_allows_bigger_files(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise TooLargeError()
    monkeypatch.setattr(botmod, "download", boom)
    app = make_app(tmp_path, pro_max_mb=1900, bot_api_url="http://x")
    m = make_msg("https://a.com/v")
    run(app, m)
    assert "1900" in m.status.edit_text.await_args.args[0]
    assert buttons(m.status.edit_text.await_args.kwargs["reply_markup"])
    assert app.db.stats(1)["events"]["too_large_upsell"] == 1


def test_limit_shows_shop_and_last_free_download_offers_pro(tmp_path):
    app = make_app(tmp_path)
    first = make_msg("https://a.com/1")
    run(app, first)
    first.answer.assert_not_awaited()
    second = make_msg("https://a.com/2")
    run(app, second)
    assert "last free" in second.answer.await_args.args[0]  # shown once, when the quota runs out
    third = make_msg("https://a.com/3")
    b = make_bot()
    run(app, third, b)
    labels = [x.text for x in buttons(third.reply.await_args.kwargs["reply_markup"])]
    assert len(labels) == 3 and "100" in labels[0] and "−33%" in labels[1] and "+10" in labels[2]
    assert buttons(third.reply.await_args.kwargs["reply_markup"])[0].url == SUB_LINK
    assert app.db.stats(1)["events"]["limit_hit"] == 1


def test_pack_credits_are_used_after_the_free_quota(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=0)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.apply_payment(1, "p", 25, app.s.products["pack"])
    m = make_msg("https://a.com/v")
    run(app, m)
    m.reply_video.assert_awaited_once()
    assert app.db.get_user(1)["bonus_credits"] == 9


def test_pro_fair_use_cap(tmp_path):
    app = make_app(tmp_path, pro_daily_cap=1)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.grant_pro(1, 30)
    run(app, make_msg("https://a.com/1"))
    m = make_msg("https://a.com/2")
    run(app, m)
    assert "fair-use" in m.reply.await_args.args[0]


def test_busy_user_is_rejected_without_charge(tmp_path):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.active.add(1)
    object.__setattr__(app.s, "download_timeout_seconds", -120)  # do not wait for the (never ending) guest download
    m = make_msg("https://a.com/v")
    run(app, m)
    assert app.db.get_user(1)["daily_count"] == 0
    assert "previous download" in m.reply.await_args.args[0]


def test_no_link_in_private_gets_hint(tmp_path):
    app = make_app(tmp_path)
    m = make_msg("hello")
    run(app, m)
    assert "Copy link" in m.reply.await_args.args[0]


def test_group_ignores_plain_links_but_handles_dl_mention_and_reply(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=9)
    m = make_msg("https://a.com/v", chat="supergroup")
    run(app, m)
    m.reply.assert_not_awaited()
    for text in ("/dl https://a.com/1", "@SaveBoxBot https://a.com/2"):
        m = make_msg(text, chat="supergroup")
        run(app, m)
        m.reply_video.assert_awaited_once()
    original = SimpleNamespace(text="watch https://a.com/3", caption=None, from_user=SimpleNamespace(id=5))
    m = make_msg("@SaveBoxBot", chat="group", reply_to=original)
    run(app, m)
    m.reply_video.assert_awaited_once()


def test_group_paywall_links_to_private_chat_and_is_shown_only_to_the_asker(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=0)
    m = make_msg("/dl https://a.com/v", chat="supergroup")
    run(app, m)
    kw = m.answer.await_args.kwargs
    assert kw["ephemeral_message_parameters"].receiver_user_id == 1  # the group does not see it
    (button,) = buttons(kw["reply_markup"])
    assert button.url == "https://t.me/SaveBoxBot?start=pro"
    m.reply.assert_not_awaited()


def test_group_notice_falls_back_to_a_reply_when_telegram_refuses_ephemeral(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=0)
    m = make_msg("/dl https://a.com/v", chat="supergroup")
    m.answer.side_effect = TelegramBadRequest(method=MagicMock(), message="ephemeral not allowed")
    run(app, m)
    (button,) = buttons(m.reply.await_args.kwargs["reply_markup"])
    assert button.url == "https://t.me/SaveBoxBot?start=pro"


def test_group_notice_is_public_when_ephemeral_is_switched_off(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=0, ephemeral_in_groups=False)
    m = make_msg("/dl https://a.com/v", chat="supergroup")
    run(app, m)
    m.reply.assert_awaited_once()
    m.answer.assert_not_awaited()


def test_redirect_into_a_private_network_is_answered_as_bad_link(tmp_path, monkeypatch, fake_download):
    def refuse(url):
        raise ValueError("private network blocked")
    monkeypatch.setattr(botmod, "resolve_url", refuse)
    app = make_app(tmp_path)
    m = make_msg("https://short.example/x")
    run(app, m)
    assert "valid public link" in m.reply.await_args.args[0]
    assert fake_download == [] and app.db.get_user(1)["daily_count"] == 0


def test_resolved_link_is_what_gets_downloaded_and_cached(tmp_path, monkeypatch, fake_download):
    monkeypatch.setattr(botmod, "resolve_url", lambda u: "https://a.com/watch?v=1")
    app = make_app(tmp_path, free_downloads_per_day=5)
    run(app, make_msg("https://sho.rt/abc"))
    run(app, make_msg("https://a.com/watch?v=1&utm_source=x"))
    assert len(fake_download) == 1  # the short and the full link are the same file


def test_telegram_upload_error_is_free_and_leaves_no_files(tmp_path, monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    kept = {}

    def fake(url, out, *a):
        path = __import__("pathlib").Path(out) / "v.mkv"
        path.write_bytes(b"x")
        kept["dir"] = path.parent
        return path, {"title": "T", "domain": "a.com"}

    monkeypatch.setattr(botmod, "download", fake)
    app = make_app(tmp_path)
    m = make_msg("https://a.com/v")
    m.reply_document.side_effect = TelegramNetworkError(method=MagicMock(), message="timeout")
    run(app, m)
    assert app.db.get_user(1)["daily_count"] == 0 and not kept["dir"].exists()
    assert botmod.t("en", "failed") == m.status.edit_text.await_args.args[0]


def test_temp_files_are_removed_after_success(tmp_path, monkeypatch):
    kept = {}

    def fake(url, out, *a):
        path = __import__("pathlib").Path(out) / "v.mp4"
        path.write_bytes(b"x")
        kept["dir"] = path.parent
        return path, {"title": "T", "domain": "a.com"}

    monkeypatch.setattr(botmod, "download", fake)
    app = make_app(tmp_path)
    run(app, make_msg("https://a.com/v"))
    assert not kept["dir"].exists()
    assert app.db.stats(1)["median_s"] is not None  # time to file is measured


def test_a_link_sent_during_a_download_waits_and_is_delivered_next(tmp_path, monkeypatch):
    import threading
    gate = threading.Event()
    video = tmp_path / "p.mp4"
    video.write_bytes(b"x")

    def slow(*a):
        gate.wait(5)
        return video, {"title": "T", "domain": "a.com"}

    monkeypatch.setattr(botmod, "download", slow)
    app = make_app(tmp_path, free_downloads_per_day=5)
    first, second = make_msg("https://a.com/1"), make_msg("https://a.com/2")

    async def both():
        b = make_bot()
        task = asyncio.create_task(app.handle_link(first, b))
        await asyncio.sleep(0.05)
        await app.handle_link(second, b)
        assert "waiting: 1" in second.reply.await_args.args[0]
        second.reply_video.assert_not_awaited()
        gate.set()
        await task

    asyncio.run(both())
    first.reply_video.assert_awaited_once()
    second.reply_video.assert_awaited_once()
    assert app.db.get_user(1)["daily_count"] == 2 and not app.queues


def test_expired_pro_falls_back_to_the_free_tier(tmp_path, fake_download):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    with app.db._tx() as c:
        c.execute("UPDATE users SET pro_until=?, auto_renew=1 WHERE user_id=1", ((now() - timedelta(hours=1)).isoformat(),))
    run(app, make_msg("https://a.com/v"))
    assert fake_download[0]["height"] == 720
    assert app.db.usage(1, 2) == {"pro": False, "pro_until": None, "auto_renew": False, "sub_until": None, "left": 1, "bonus": 0}
    assert "Plan: Free" in app.status_text("en", 1)


# ---- audio ---------------------------------------------------------------
def test_mp3_button_under_a_video_sends_audio(tmp_path, fake_download):
    app = make_app(tmp_path, free_downloads_per_day=5)
    m = make_msg("https://a.com/v")
    run(app, m)
    token = buttons(m.reply_video.await_args.kwargs["reply_markup"])[0].callback_data
    c = SimpleNamespace(data=token, from_user=SimpleNamespace(id=1, language_code="en"), message=m, answer=AsyncMock())
    asyncio.run(app.cb_audio(c, make_bot()))
    m.reply_audio.assert_awaited_once()
    assert fake_download[-1]["audio"] is True
    assert len(buttons(m.reply_audio.await_args.kwargs["reply_markup"])) == 1  # share only
    assert app.db.stats(1)["events"]["audio_ok"] == 1 and app.db.get_user(1)["daily_count"] == 2


def test_expired_mp3_button_asks_for_the_link_again(tmp_path):
    app = make_app(tmp_path)
    c = SimpleNamespace(data="a:gone", from_user=SimpleNamespace(id=1, language_code="en"), message=make_msg(),
                        answer=AsyncMock())
    asyncio.run(app.cb_audio(c, make_bot()))
    assert c.answer.await_args.kwargs["show_alert"] is True


def test_mp3_command(tmp_path, fake_download):
    app = make_app(tmp_path)
    m = make_msg("/mp3 https://a.com/v")
    asyncio.run(app.cmd_mp3(m, make_bot()))
    m.reply_audio.assert_awaited_once()


# ---- growth --------------------------------------------------------------
def test_referral_reward_notifies_referrer(tmp_path):
    app = make_app(tmp_path)
    app.db.ensure_user(1, "en")
    app.ensure(SimpleNamespace(id=2, language_code="en"))
    assert app.db.add_referral(2, 1)
    b = make_bot()
    run(app, make_msg("https://a.com/v", uid=2), b)
    b.send_message.assert_awaited_once()
    assert app.db.get_user(1)["bonus_credits"] == 1


def test_start_shows_menu_and_deep_link_opens_shop(tmp_path):
    app = make_app(tmp_path)
    m = make_msg("/start")
    asyncio.run(app.cmd_start(m, SimpleNamespace(args=None), make_bot()))
    assert len(buttons(m.answer_photo.await_args.kwargs["reply_markup"])) == 3
    m = make_msg("/start pro")
    asyncio.run(app.cmd_start(m, SimpleNamespace(args="pro"), make_bot()))
    assert "SaveBox PRO" in m.answer.await_args.args[0] and "Left today: 2 of 2" in m.answer.await_args.args[0]
    assert app.db.stats(1)["events"]["pro_view"] == 1


# ---- payments ------------------------------------------------------------
def pay(app, product, charge="c1", uid=1, **extra):
    fields = dict(currency="XTR", invoice_payload=f"buy:{product}", total_amount=app.s.products[product].stars,
                  telegram_payment_charge_id=charge, subscription_expiration_date=None, is_recurring=None,
                  is_first_recurring=None)
    fields.update(extra)
    m = make_msg(uid=uid)
    m.successful_payment = SimpleNamespace(**fields)
    asyncio.run(app.paid(m, make_bot()))
    return m


def test_pre_checkout_checks_product_price_and_currency(tmp_path):
    app = make_app(tmp_path)

    def check(**kw):
        q = SimpleNamespace(currency="XTR", invoice_payload="buy:year", total_amount=800,
                            from_user=SimpleNamespace(id=1), answer=AsyncMock())
        q.__dict__.update(kw)
        asyncio.run(app.pre_checkout(q))
        return q.answer.await_args.kwargs["ok"]

    assert check() is True
    assert check(total_amount=1) is False          # price changed or forged
    assert check(invoice_payload="buy:nope") is False
    assert check(invoice_payload="pro:1") is False  # payload of the old version
    assert check(currency="USD") is False


def test_one_time_purchases(tmp_path):
    app = make_app(tmp_path)
    m = pay(app, "year")
    assert app.db.is_pro(1) and "PRO is active" in m.answer.await_args.args[0]
    assert pay(app, "year").answer.await_count == 0  # duplicate delivery of the same charge
    m = pay(app, "pack", charge="c2")
    assert "+10" in m.answer.await_args.args[0] and app.db.get_user(1)["bonus_credits"] == 10
    assert app.db.stats(1)["events"]["payment"] == 2


def test_subscription_first_payment_and_renewal(tmp_path):
    app = make_app(tmp_path)
    first = int((now() + timedelta(days=30)).timestamp())
    pay(app, "month", "s1", subscription_expiration_date=first, is_recurring=True, is_first_recurring=True)
    u = app.db.usage(1, 2)
    assert u["auto_renew"] and int(u["pro_until"].timestamp()) == first
    pay(app, "month", "s2", subscription_expiration_date=first + 30 * 86400, is_recurring=True, is_first_recurring=False)
    assert int(app.db.usage(1, 2)["pro_until"].timestamp()) == first + 30 * 86400
    events = app.db.stats(1)["events"]
    assert events["payment"] == 1 and events["renewal"] == 1
    # a subscriber is not offered a second subscription
    labels = [b.text for b in buttons(asyncio.run(app.shop_kb(make_bot(), "en", 1, True)))]
    assert len(labels) == 2 and not any("month" in x for x in labels)


def test_buy_buttons_send_invoice_and_subscription_falls_back_to_one_time(tmp_path):
    app = make_app(tmp_path)
    b = make_bot()
    c = SimpleNamespace(data="buy:pack", from_user=SimpleNamespace(id=1, language_code="en"), answer=AsyncMock())
    asyncio.run(app.cb_buy(c, b))
    kw = b.send_invoice.await_args.kwargs
    assert kw["currency"] == "XTR" and kw["payload"] == "buy:pack" and kw["prices"][0].amount == 25
    assert len(kw["title"]) <= 32
    b.create_invoice_link.side_effect = TelegramBadRequest(method=MagicMock(), message="no")
    month = buttons(asyncio.run(app.shop_kb(b, "en", 1, True)))[0]
    assert month.callback_data == "buy:month" and month.url is None
    assert b.create_invoice_link.await_args.kwargs["subscription_period"] == 2592000


def test_refund_and_grant_are_admin_only(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    pay(app, "month", "s1", subscription_expiration_date=int((now() + timedelta(days=30)).timestamp()),
        is_recurring=True, is_first_recurring=True)
    b = make_bot()
    stranger = make_msg(uid=1)
    asyncio.run(app.cmd_refund(stranger, SimpleNamespace(args="s1"), b))
    b.refund_star_payment.assert_not_awaited()
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_refund(admin, SimpleNamespace(args="s1"), b))
    b.refund_star_payment.assert_awaited_once()
    b.edit_user_star_subscription.assert_awaited_once()  # the subscription is cancelled too
    assert not app.db.is_pro(1) and "Refunded 100" in admin.answer.await_args.args[0]
    asyncio.run(app.cmd_refund(admin, SimpleNamespace(args="s1"), b))
    assert b.refund_star_payment.await_count == 1  # never refunded twice
    asyncio.run(app.cmd_grant(admin, SimpleNamespace(args="1 7"), b))
    assert app.db.is_pro(1)
    asyncio.run(app.cmd_grant(admin, SimpleNamespace(args="oops"), b))
    assert "Usage" in admin.answer.await_args.args[0]


def test_refund_failure_keeps_the_purchase(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    pay(app, "year")
    b = make_bot()
    b.refund_star_payment.side_effect = TelegramBadRequest(method=MagicMock(), message="CHARGE_ALREADY_REFUNDED")
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_refund(admin, SimpleNamespace(args="c1"), b))
    assert app.db.is_pro(1) and "refused" in admin.answer.await_args.args[0]


def test_renewal_reminder_is_sent_once(tmp_path):
    app = make_app(tmp_path)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    app.db.grant_pro(1, 2)
    b = make_bot()
    assert asyncio.run(app.remind_expiring(b)) == 1
    assert buttons(b.send_message.await_args.kwargs["reply_markup"])
    assert asyncio.run(app.remind_expiring(b)) == 0


def test_stats_show_cost_and_margin_when_server_cost_is_set(tmp_path):
    app = make_app(tmp_path, admin_id=9, server_cost_usd_month=6.0)
    pay(app, "year")
    run(app, make_msg("https://a.com/v"))
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_stats(admin, SimpleNamespace(args="30")))
    text = admin.answer.await_args.args[0]
    assert "800⭐ ≈ $10.40" in text and "$6.0000 per downloaded file" in text and "gross margin 42%" in text
    stranger = make_msg(uid=1)
    asyncio.run(app.cmd_stats(stranger, SimpleNamespace(args=None)))
    stranger.answer.assert_not_awaited()


def test_dispatcher_builds_and_commands_fit_telegram_limits(tmp_path):
    build_dispatcher(make_app(tmp_path))
    for code in botmod.SUPPORTED:
        assert all(1 <= len(c.description) <= 256 for c in botmod.commands(code))
