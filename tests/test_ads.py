"""Sponsor ads after files, PRO offers to frequent users, weekly promo pushes and the admin panel."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from savebox.bot import App, format_stats
from savebox.db import DB, now
from test_bot import buttons, make_app, make_msg, run
from test_bot import fake_download

USES = (fake_download,)  # autouse fixture from test_bot: no real downloads here


def bot_():
    return SimpleNamespace(
        me=AsyncMock(return_value=SimpleNamespace(id=100, username="SaveBoxBot")), send_message=AsyncMock(),
        send_photo=AsyncMock(), send_chat_action=AsyncMock(), send_invoice=AsyncMock(),
        create_invoice_link=AsyncMock(return_value="https://t.me/$invoice"),
    )


def user(app, uid, lang="en", days_old=3, active=True):
    app.db.ensure_user(uid, lang)
    with app.db._tx() as c:
        c.execute("UPDATE users SET created_at=? WHERE user_id=?", ((now() - timedelta(days=days_old)).isoformat(), uid))
    if active:
        app.db.log_event(uid, "download_ok", "a.com", "private")


def new_ad(app, placement="file", **kw):
    fields = dict(placement=placement, text="<b>Buy</b> things", url="https://sponsor.example", sponsor="Acme")
    fields.update(kw)
    ad_id = app.db.ad_create(**fields)
    app.db.ad_set_active(ad_id, 1)
    return ad_id


def forbidden():
    return TelegramForbiddenError(method=MagicMock(), message="Forbidden: bot was blocked by the user")


# ---- db --------------------------------------------------------------------
def test_ads_are_created_paused_rotate_evenly_and_respect_language_and_paid_views(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    a = d.ad_create(placement="file", text="A", lang="ru", max_views=2)
    assert d.ad_pick("file", "ru") is None  # paused until the admin activates it
    d.ad_set_active(a, 1)
    b = d.ad_create(placement="file", text="B")
    d.ad_set_active(b, 1)
    assert d.ad_pick("file", "en")["id"] == b  # "ru" ad is not shown to English users
    picks = []
    for _ in range(4):
        ad = d.ad_pick("file", "ru")
        picks.append(ad["id"])
        d.ad_viewed(ad["id"], 1)
    assert picks.count(a) == 2 and picks.count(b) == 2
    assert d.ad_get(a)["active"] == 0 and d.ad_get(a)["views"] == 2  # paid limit reached -> paused by itself
    d.ad_set_active(b, -1)
    assert [x["id"] for x in d.ad_list()] == [a]  # archived ads are hidden from the list
    assert d.ad_set_active(b, 1) is False  # and cannot be revived by accident


def test_push_targets_only_reachable_free_recent_users(tmp_path):
    app = make_app(tmp_path)
    for uid in range(1, 9):
        user(app, uid)
    user(app, 9, days_old=0)              # brand new: a day of peace
    user(app, 10, active=False)           # not active for 30 days
    user(app, 11, lang="ru")              # other language
    app.db.grant_pro(2, 30)               # PRO never gets ads
    app.db.set_ads_off(3)                 # opted out
    app.db.set_blocked(4)                 # blocked the bot
    ad = new_ad(app, "push", lang="en")
    other = new_ad(app, "push")
    app.db.push_sent(other, 5)            # got a push this week
    app.db.push_sent(ad, 6)               # already got this ad
    with app.db._tx() as c:              # 6 got it long ago: the weekly cap is over, but it is the same ad
        c.execute("UPDATE users SET last_push_at=? WHERE user_id=6", ((now() - timedelta(days=30)).isoformat(),))
    got = [r["user_id"] for r in app.db.push_targets(ad, "en", 7, 30)]
    assert got == [1, 7, 8]
    assert [r["user_id"] for r in app.db.push_targets(other, "", 7, 30)] == [1, 6, 7, 8, 11]
    aud = app.db.push_audience(7, 30)
    assert aud["ads_off"] == 1 and aud["blocked"] == 1


def test_writing_to_the_bot_again_clears_the_blocked_flag(tmp_path):
    d = DB(str(tmp_path / "a.db"))
    d.ensure_user(1, "en")
    d.set_blocked(1)
    d.ensure_user(1, "en")
    assert d.get_user(1)["blocked"] == 0


def test_upgrade_from_schema_4_adds_the_new_columns(tmp_path):
    path = str(tmp_path / "old.db")
    DB(path).ensure_user(1, "en")
    import sqlite3
    c = sqlite3.connect(path)
    for col in ("ads_off", "blocked", "last_push_at"):
        c.execute(f"ALTER TABLE users DROP COLUMN {col}")
    c.execute("DROP TABLE ads")
    c.execute("PRAGMA user_version=4")
    c.commit()
    c.close()
    d = DB(path)
    assert d.get_user(1)["ads_off"] == 0 and d.ad_list() == []


# ---- after a file ---------------------------------------------------------
def test_free_file_is_followed_by_a_labelled_sponsor_message(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=5)
    ad = new_ad(app)
    b = bot_()
    run(app, make_msg("https://a.com/v"), b)
    kw = b.send_message.await_args.kwargs
    text = b.send_message.await_args.args[1]
    assert text.startswith("📢 Ad") and "<b>Buy</b>" in text and kw["parse_mode"] == "HTML"
    open_btn, no_ads = buttons(kw["reply_markup"])
    assert open_btn.url == "https://sponsor.example" and no_ads.callback_data == "m:pro"
    assert app.db.ad_get(ad)["views"] == 1 and app.db.stats(1)["events"]["ad_view"] == 1


def test_photo_ads_are_sent_as_photos(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=5)
    new_ad(app, photo="PHOTO_ID", text="caption")
    b = bot_()
    run(app, make_msg("https://a.com/v"), b)
    assert b.send_photo.await_args.args[1] == "PHOTO_ID" and "caption" in b.send_photo.await_args.kwargs["caption"]


@pytest.mark.parametrize("who", ["pro", "pack", "group", "off"])
def test_no_ads_for_pro_paid_downloads_groups_or_when_switched_off(tmp_path, who):
    app = make_app(tmp_path, free_downloads_per_day=0 if who == "pack" else 5, ads_enabled=who != "off")
    new_ad(app)
    app.ensure(SimpleNamespace(id=1, language_code="en"))
    if who == "pro":
        app.db.grant_pro(1, 30)
    if who == "pack":
        app.db.apply_payment(1, "p", 25, app.s.products["pack"])
    m = make_msg("/dl https://a.com/v" if who == "group" else "https://a.com/v", chat="supergroup" if who == "group" else "private")
    b = bot_()
    run(app, m, b)
    m.reply_video.assert_awaited()
    b.send_message.assert_not_awaited()


def test_frequent_users_get_a_pro_offer_at_10_then_every_5_files_instead_of_an_ad(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=100)
    new_ad(app)
    shown = []
    for n in range(1, 17):
        m, b = make_msg(f"https://a.com/{n}"), bot_()
        run(app, m, b)
        if m.answer.await_count:
            assert "10 files" in m.answer.await_args.args[0] or "15 files" in m.answer.await_args.args[0]
            assert buttons(m.answer.await_args.kwargs["reply_markup"])  # shop buttons
            assert b.send_message.await_count == 0  # one extra message at most
            shown.append(n)
    assert shown == [10, 15]
    assert app.db.stats(1)["events"]["upsell_shown"] == 2 and app.db.stats(1)["events"]["ad_view"] == 14


def test_last_free_download_message_wins_over_the_ad(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=1)
    new_ad(app)
    m, b = make_msg("https://a.com/v"), bot_()
    run(app, m, b)
    assert "last free" in m.answer.await_args.args[0]
    b.send_message.assert_not_awaited()


def test_ad_failure_does_not_break_the_download(tmp_path):
    app = make_app(tmp_path, free_downloads_per_day=5)
    new_ad(app)
    b = bot_()
    b.send_message.side_effect = forbidden()
    m = make_msg("https://a.com/v")
    run(app, m, b)
    m.reply_video.assert_awaited_once()
    assert app.db.get_user(1)["daily_count"] == 1  # the file was delivered and counted


# ---- weekly push ------------------------------------------------------------
def test_push_round_sends_once_per_week_and_handles_blocked_users(tmp_path, monkeypatch):
    monkeypatch.setattr("savebox.bot.asyncio.sleep", AsyncMock())
    app = make_app(tmp_path, push_enabled=True)
    for uid in (1, 2, 3):
        user(app, uid)
    app.db.grant_pro(3, 30)
    ad = new_ad(app, "push")
    b = bot_()
    b.send_message.side_effect = [None, forbidden()]
    assert asyncio.run(app.push_once(b, force=True)) == 1
    unsub = buttons(b.send_message.await_args_list[0].kwargs["reply_markup"])[-1]
    assert unsub.callback_data == "unsub"
    assert app.db.get_user(2)["blocked"] == 1 and app.db.ad_get(ad)["views"] == 1
    b.send_message.side_effect = None
    new_ad(app, "push")  # a second campaign must wait for the weekly cap
    assert asyncio.run(app.push_once(b, force=True)) == 0


def test_push_respects_the_time_window_and_the_switch(tmp_path):
    app = make_app(tmp_path, push_hours=(9, 10), push_enabled=True)
    user(app, 1)
    new_ad(app, "push")
    assert app.push_window_open(9) and not app.push_window_open(10)
    app.push_window_open = lambda hour=None: False
    assert asyncio.run(app.push_once(bot_())) == 0
    off = make_app(tmp_path / "off")  # off by default until the legal check
    assert asyncio.run(off.push_once(bot_(), force=True)) == 0


def test_ad_rejected_by_telegram_is_paused_not_blamed_on_users(tmp_path, monkeypatch):
    monkeypatch.setattr("savebox.bot.asyncio.sleep", AsyncMock())
    app = make_app(tmp_path, push_enabled=True)
    for uid in (1, 2):
        user(app, uid)
    ad = new_ad(app, "push")
    b = bot_()
    b.send_message.side_effect = TelegramBadRequest(method=MagicMock(), message="can't parse entities")
    assert asyncio.run(app.push_once(b, force=True)) == 0
    assert b.send_message.await_count == 1 and app.db.ad_get(ad)["active"] == 0
    assert app.db.get_user(1)["blocked"] == 0


def test_unsubscribe_button(tmp_path):
    app = make_app(tmp_path)
    c = SimpleNamespace(data="unsub", from_user=SimpleNamespace(id=1, language_code="ru"), answer=AsyncMock())
    asyncio.run(app.cb_unsub(c))
    assert app.db.get_user(1)["ads_off"] == 1
    assert c.answer.await_args.kwargs["show_alert"] and len(c.answer.await_args.args[0]) <= 200


# ---- admin panel --------------------------------------------------------------
def cb(data, uid=9, message=None):
    msg = message or make_msg(uid=uid)
    msg.edit_text = AsyncMock()
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid, language_code="en"), message=msg,
                           answer=AsyncMock())


def test_admin_panel_is_admin_only(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    stranger = make_msg(uid=1)
    asyncio.run(app.cmd_admin(stranger))
    stranger.answer.assert_not_awaited()
    c = cb("adm:stats:7", uid=1)
    asyncio.run(app.cb_admin(c, bot_()))
    c.message.edit_text.assert_not_awaited()
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_admin(admin))
    assert "SaveBox admin" in admin.answer.await_args.args[0]
    assert len(buttons(admin.answer.await_args.kwargs["reply_markup"])) == 6


@pytest.mark.parametrize("data,expect", [
    ("adm:stats:30", "last 30 days"), ("adm:ads", "No ads yet"), ("adm:push", "Reachable"),
    ("adm:help", "/ad_new"), ("adm:home", "SaveBox admin"),
])
def test_admin_screens(tmp_path, data, expect):
    app = make_app(tmp_path, admin_id=9)
    c = cb(data)
    asyncio.run(app.cb_admin(c, bot_()))
    assert expect in c.message.edit_text.await_args.args[0]


def test_admin_creates_previews_activates_and_archives_an_ad(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    b = bot_()
    src = SimpleNamespace(html_text="<b>Sale</b> −50%", photo=None)
    admin = make_msg(uid=9, reply_to=src)
    args = 'file lang=ru max=1000 cpm=2.5 url=https://shop.example button="Go now" sponsor="Shop Ltd"'
    asyncio.run(app.cmd_ad_new(admin, SimpleNamespace(args=args), b))
    ad = app.db.ad_list()[0]
    assert (ad["placement"], ad["lang"], ad["max_views"], ad["cpm_usd"], ad["button"], ad["active"]) == \
        ("file", "ru", 1000, 2.5, "Go now", 0)
    assert "Реклама" in b.send_message.await_args.args[1]  # preview in the ad's language
    activate = buttons(admin.answer.await_args.kwargs["reply_markup"])[0]
    asyncio.run(app.cb_admin(cb(activate.callback_data), b))
    assert app.db.ad_get(ad["id"])["active"] == 1
    c = cb("adm:ads")
    asyncio.run(app.cb_admin(c, b))
    assert "Shop Ltd" in c.message.edit_text.await_args.args[0] and "CPM $2.5" in c.message.edit_text.await_args.args[0]
    asyncio.run(app.cb_admin(cb(f"adm:ad:{ad['id']}:del"), b))
    assert app.db.ad_list() == []


def test_admin_ad_rejected_by_telegram_is_not_kept(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    b = bot_()
    b.send_message.side_effect = TelegramBadRequest(method=MagicMock(), message="can't parse entities")
    admin = make_msg(uid=9, reply_to=SimpleNamespace(html_text="<b>broken", photo=None))
    asyncio.run(app.cmd_ad_new(admin, SimpleNamespace(args="push"), b))
    assert "rejected" in admin.answer.await_args.args[0] and app.db.ad_list() == []


@pytest.mark.parametrize("args,error", [
    ("", "placement"), ("banner", "placement"), ("file lang=xx", "language"), ("file url=ftp://x", "url"),
    ("file color=red", "unknown option"), ("file oops", "key=value"),
])
def test_ad_arguments_are_validated(args, error):
    with pytest.raises(ValueError, match=error):
        App.parse_ad_args(args)


def test_ad_new_needs_a_reply_and_text(tmp_path):
    app = make_app(tmp_path, admin_id=9)
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_ad_new(admin, SimpleNamespace(args="file"), bot_()))
    assert "Reply to the ad text" in admin.answer.await_args.args[0]
    long = make_msg(uid=9, reply_to=SimpleNamespace(html_text="x" * 5000, photo=None))
    asyncio.run(app.cmd_ad_new(long, SimpleNamespace(args="file"), bot_()))
    assert "too long" in long.answer.await_args.args[0] and app.db.ad_list() == []


def test_admin_push_run_now_and_user_card(tmp_path, monkeypatch):
    monkeypatch.setattr("savebox.bot.asyncio.sleep", AsyncMock())
    app = make_app(tmp_path, admin_id=9, push_enabled=True)
    user(app, 1)
    new_ad(app, "push")
    app.db.apply_payment(1, "ch_1", 25, app.s.products["pack"])
    c = cb("adm:push:run")
    asyncio.run(app.cb_admin(c, bot_()))
    assert "1 sent" in c.message.answer.await_args.args[0]
    admin = make_msg(uid=9)
    asyncio.run(app.cmd_user(admin, SimpleNamespace(args="1")))
    card = admin.answer.await_args.args[0]
    assert "ch_1" in card and "Plan: Free" in card and "extra 10" in card
    asyncio.run(app.cmd_user(admin, SimpleNamespace(args="nope")))
    assert "Usage" in admin.answer.await_args.args[0]


def test_stats_count_ad_revenue_into_the_margin(tmp_path):
    app = make_app(tmp_path)
    ad = new_ad(app, cpm_usd=2.0)
    for uid in range(1000):
        app.db.ad_viewed(ad, uid)
    text = format_stats(app.db.stats(30), server_cost_usd_month=1.0)
    assert "#1 Acme file 1000 views ≈ $2.00; total ≈ $2.00" in text
    assert "gross margin 50%" in text  # $2 ads revenue against $1 of server
