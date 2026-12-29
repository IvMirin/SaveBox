"""Plans on the page: signing in to buy, Stars invoices, what turns PRO on, the account, ads from the third free file."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import CommandObject
from aiogram.methods import CreateInvoiceLink

from savebox import bot as botmod
from savebox.config import Settings
from test_bot import buttons, make_app, make_msg
from test_web import HEAD, ask, finish, login, page_download, scenario, tg_bot

USES = (page_download,)


def shop_bot():
    bot = tg_bot()
    bot.create_invoice_link = AsyncMock(side_effect=lambda **kw: "https://t.me/$inv_" + kw["payload"].split(":")[1])
    return bot


async def buy(client, product):
    r = await client.post("/api/buy", json={"product": product}, headers=HEAD)
    return r.status, await r.json() if r.status == 200 else None


async def me(client):
    return await (await client.get("/api/me")).json()


def payment(app, product, charge="c1", expires=None):
    p = app.s.products[product]
    return SimpleNamespace(currency="XTR", invoice_payload=f"buy:{product}", total_amount=p.stars,
                           telegram_payment_charge_id=charge, subscription_expiration_date=expires,
                           is_recurring=bool(expires), is_first_recurring=bool(expires))


def test_page_sells_every_product_for_stars_and_only_the_payment_turns_pro_on(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        for product in ("month", "year", "pack"):
            assert (await buy(client, product))[1]["href"] == f"https://t.me/$inv_{product}"
        sold = {c.kwargs["payload"]: c.kwargs for c in bot.create_invoice_link.await_args_list}
        assert all(kw["currency"] == "XTR" for kw in sold.values())
        assert [sold[f"buy:{p}:1"]["prices"][0].amount for p in ("month", "year", "pack")] == [100, 800, 25]
        assert "subscription_period" in sold["buy:month:1"] and "subscription_period" not in sold["buy:year:1"]
        state = await me(client)
        assert not state["pro"] and state["paid"] == ""  # asking for an invoice gives nothing
        m = make_msg()
        since = (await buy(client, "year"))[1]["since"]
        m.successful_payment = payment(app, "year")
        m.successful_payment.invoice_payload += ":1"
        await app.paid(m, bot)
        await app.paid(m, bot)  # Telegram repeats updates
        state = await me(client)
        assert state["pro"] and state["paid"] > since and state["until"] and not state["renew"]
        bills = await (await client.get("/api/account?lang=ru")).json()
        assert len(bills["payments"]) == 1 and "800 ⭐" in bills["payments"][0]["name"]
    scenario(tmp_path, story, bot=shop_bot())


def test_no_second_subscription(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        m = make_msg()
        m.successful_payment = payment(app, "month", expires=int(botmod.time.time()) + 30 * 86400)
        await app.paid(m, bot)
        assert await buy(client, "month") == (200, {"active": True})
        assert (await buy(client, "pack"))[1]["href"]
    scenario(tmp_path, story, bot=shop_bot())


def test_buying_without_signing_in_leads_through_the_bot_to_the_plans(tmp_path):
    async def story(client, app, bot, server):
        status, answer = await buy(client, "year")
        assert status == 200 and "start=c_" in answer["href"] and answer["code"]
        m = make_msg()
        await app.cmd_start(m, CommandObject(command="start", args=answer["href"].split("start=")[1]), bot)
        yes, _ = buttons(m.answer.await_args.kwargs["reply_markup"])
        message = make_msg()
        message.edit_text = AsyncMock()
        c = SimpleNamespace(data=yes.callback_data, from_user=m.from_user, message=message, answer=AsyncMock())
        shop = app.show_shop = AsyncMock()
        await app.cb_connect(c, bot)
        assert (await me(client))["user"]
        assert shop.await_count == isinstance(message, botmod.Message)
        assert not bot.create_invoice_link.await_count
    scenario(tmp_path, story, bot=shop_bot())


def test_shop_follows_only_a_yes_from_a_buyer(tmp_path):
    app = make_app(tmp_path)
    app.show_shop, app.tell = AsyncMock(), AsyncMock()

    class Msg(botmod.Message):  # a real message type: the handler checks for it
        pass
    for buying, action, times in ((True, "wc", 1), (True, "wn", 0), (False, "wc", 0)):
        app.web = SimpleNamespace(wants_to_buy=lambda t, b=buying: b, finish_connect=lambda t, uid: True)
        c = SimpleNamespace(data=f"{action}:x", from_user=SimpleNamespace(id=1, language_code="en"),
                            message=Msg.model_construct(), answer=AsyncMock())
        app.show_shop.reset_mock()
        asyncio.run(app.cb_connect(c, AsyncMock()))
        assert app.show_shop.await_count == times


def test_bad_requests_and_telegram_trouble(tmp_path):
    async def story(client, app, bot, server):
        assert (await client.get("/api/account")).status == 403
        assert (await buy(client, "free-pro"))[0] == 400
        assert (await client.post("/api/buy", json={"product": "year"})).status == 403  # no header = another site
        await login(client, app)
        bot.create_invoice_link.side_effect = TelegramNetworkError(CreateInvoiceLink.model_construct(), "down")
        assert (await buy(client, "year"))[0] == 503
    scenario(tmp_path, story, bot=shop_bot())


@pytest.mark.parametrize("signed", [False, True])
def test_ads_start_with_the_third_free_file_of_the_day(tmp_path, signed):
    async def story(client, app, bot, server):
        app.db.ad_set_active(app.db.ad_create(placement="file", text="Buy", url="https://s.example"), 1)
        if signed:
            await login(client, app)
        shown = []
        for _ in range(5):
            done = await finish(client, await ask(client))
            shown.append((bool(done["ad"]), done["wait"]))
        assert shown == [(False, 0), (False, 0), (True, 5), (True, 5), (True, 5)]
        if signed:
            app.db.grant_pro(1, 30)
            assert (await finish(client, await ask(client)))["ad"] is None
    scenario(tmp_path, story, ad_from=3, free_downloads_per_day=10, web_guest_per_day=10)


def test_the_bot_counts_the_same_way(tmp_path):
    s = Settings(bot_token="1:x")
    assert s.free_downloads_per_day == 10 and s.web_guest_per_day == 3
    assert [n for n in range(1, 11) if s.ad_due(n)] == list(range(3, 11))
    s = Settings(bot_token="1:x", ad_every=3)
    assert [n for n in range(1, 11) if s.ad_due(n)] == [3, 6, 9]
    assert not any(Settings(bot_token="1:x", ads_enabled=False).ad_due(n) for n in range(1, 11))


def test_network_banner_fills_an_empty_slot_inside_a_sandbox(tmp_path):
    code = tmp_path / "banner.html"
    code.write_text("<script src='https://net.example/b.js'></script>")

    async def story(client, app, bot, server):
        done = await finish(client, await ask(client))
        assert done["ad"]["frame"] == "ad" and "url" not in done["ad"]
        r = await client.get("/ad")
        policy = r.headers["Content-Security-Policy"]
        assert "net.example" in await r.text() and policy.startswith("sandbox allow-scripts")
        assert "allow-same-origin" not in policy and "allow-top-navigation" not in policy
        assert "net.example" not in await (await client.get("/")).text()
        assert "script-src 'self'" in (await client.get("/")).headers["Content-Security-Policy"]
        app.db.ad_set_active(app.db.ad_create(placement="file", text="Direct", url="https://s.example"), 1)
        assert (await finish(client, await ask(client)))["ad"]["text"] == "Direct"  # sponsors come first
        assert app.db.stats(1)["events"]["web_net_ad"] == 1
    scenario(tmp_path, story, web_ad_file=str(code), web_guest_per_day=5)


def test_no_banner_file_means_no_ad_page(tmp_path):
    async def story(client, app, bot, server):
        assert (await client.get("/ad")).status == 404
        assert (await finish(client, await ask(client)))["ad"] is None
    scenario(tmp_path, story)


def test_page_shows_real_plans_in_every_language(tmp_path):
    async def story(client, app, bot, server):
        for lang in ("", "ru/", "ar/", "uz/"):
            page = await (await client.get("/" + lang)).text()
            assert page.count("data-buy=") == 3 and "100 ⭐" in page and "800 ⭐" in page and "25 ⭐" in page
            assert "{" not in page.split('id="plans"')[1].split("</section>")[0]
        assert "10 files a day" in await (await client.get("/")).text()
    scenario(tmp_path, story, free_downloads_per_day=10, web_guest_per_day=3, ad_from=3)


@pytest.mark.parametrize("arg,handler", [("terms", "cmd_terms"), ("privacy", "cmd_privacy"), ("support", "cmd_paysupport")])
def test_links_at_the_bottom_of_the_page_open_the_right_text(tmp_path, arg, handler):
    app = make_app(tmp_path)
    setattr(app, handler, AsyncMock())
    asyncio.run(app.cmd_start(make_msg(), CommandObject(command="start", args=arg), tg_bot()))
    getattr(app, handler).assert_awaited_once()


# ---- defects found by the independent review of 2026-12-29 -------------------
MONTH = 30 * 86400


def one_time(app, product, charge):
    m = make_msg()
    m.successful_payment = payment(app, product, charge)
    asyncio.run(app.paid(m, tg_bot()))


def subscribe(app, charge, end, first=True):
    m = make_msg()
    m.successful_payment = payment(app, "month", charge, expires=end)
    m.successful_payment.is_first_recurring = first
    asyncio.run(app.paid(m, tg_bot()))


def days_left(app):
    return round((app.db.usage(1, 3)["pro_until"] - botmod.now()).total_seconds() / 86400)


def allowed(app, payload, uid=1):
    q = SimpleNamespace(invoice_payload=payload, currency="XTR", total_amount=app.product_of(payload).stars,
                        from_user=SimpleNamespace(id=uid), answer=AsyncMock())
    asyncio.run(app.pre_checkout(q))
    return q.answer.await_args.kwargs["ok"]


def test_a_year_bought_on_top_keeps_the_subscription_known(tmp_path):
    app, t0 = make_app(tmp_path), int(botmod.time.time())
    subscribe(app, "s1", t0 + MONTH)
    one_time(app, "year", "y1")
    assert days_left(app) == 395 and app.db.usage(1, 3)["auto_renew"]
    assert not allowed(app, "buy:month") and not allowed(app, "buy:month:1") and allowed(app, "buy:year:1")
    subscribe(app, "s2", t0 + 2 * MONTH, first=False)  # Telegram charges again: the month is really added
    assert days_left(app) == 425
    assert app.db.expiring(1000) == []  # no reminders while the subscription runs


def test_a_month_bought_after_a_year_is_not_swallowed(tmp_path):
    app, t0 = make_app(tmp_path), int(botmod.time.time())
    one_time(app, "year", "y1")
    subscribe(app, "s1", t0 + MONTH)
    assert days_left(app) == 395


def test_an_ended_subscription_is_not_running_and_can_be_bought_again(tmp_path):
    app, t0 = make_app(tmp_path), int(botmod.time.time())
    one_time(app, "year", "y1")
    subscribe(app, "s1", t0 + MONTH)
    with app.db._tx() as c:  # cancelled in Telegram, its month is over; the year still runs
        c.execute("UPDATE users SET sub_until=?", ((botmod.now() - timedelta(days=1)).isoformat(),))
    u = app.db.usage(1, 3)
    assert u["pro"] and not u["auto_renew"] and allowed(app, "buy:month:1")
    assert len(app.db.expiring(1000)) == 1 and app.db.stats(1)["subs_active"] == 0


def test_the_renewal_itself_is_never_refused(tmp_path):
    app = make_app(tmp_path)
    subscribe(app, "s1", int(botmod.time.time()) + 3600)
    assert allowed(app, "buy:month")


def test_refund_of_a_year_does_not_forget_the_subscription(tmp_path):
    app = make_app(tmp_path)
    subscribe(app, "s1", int(botmod.time.time()) + MONTH)
    one_time(app, "year", "y1")
    app.db.mark_refunded("y1")
    assert app.db.usage(1, 3)["auto_renew"] and days_left(app) == 30
    app.db.mark_refunded("s1")
    assert not app.db.is_pro(1)


def test_another_telegram_account_cannot_pay_the_page_invoice(tmp_path):
    app = make_app(tmp_path)
    assert allowed(app, "buy:year:1", uid=1) and not allowed(app, "buy:year:1", uid=2)
    assert allowed(app, "buy:year", uid=2)  # invoices of the bot itself are not tied to an account


def test_privacy_tells_about_the_banner_only_when_there_is_one(tmp_path):
    app, said = make_app(tmp_path), []
    for banner in ("", "<b>x</b>"):
        app.web, m = SimpleNamespace(banner=banner), make_msg()
        asyncio.run(app.cmd_privacy(m))
        said.append("banner of an ad network" in m.answer.await_args.args[0])
    assert said == [False, True]


def test_subscribing_again_after_a_refund_gives_the_whole_month(tmp_path):
    app, t0 = make_app(tmp_path), int(botmod.time.time())
    subscribe(app, "s1", t0 + MONTH)
    app.db.mark_refunded("s1")
    assert allowed(app, "buy:month:1")
    one_time(app, "year", "y1")
    subscribe(app, "s2", t0 + MONTH)
    assert days_left(app) == 395
