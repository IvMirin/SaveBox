"""The page as a downloader: who may download, one link = one download, files stay private, Telegram copy."""
import asyncio
import threading
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject
from aiohttp.test_utils import TestClient, TestServer

from savebox import media, web
from savebox.db import DB
from savebox.media import NeedsProError, PrivateError, TooLargeError
from savebox.web import WebServer, file_name, plain_text
from test_bot import buttons, fake_download, make_app, make_bot, make_msg

USES = (fake_download,)
SITE = "http://page.test/"
HEAD = {"X-SaveBox": "1"}
FULL = "https://www.youtube.com/watch?v=aBcDeF12345"


@pytest.fixture(autouse=True)
def page_download(monkeypatch):
    calls = []

    def fake(url, out, max_bytes, height, timeout, generic, audio, free_youtube="", on_progress=None):
        calls.append({"url": url, "mb": max_bytes // 1048576, "height": height, "audio": audio, "rule": free_youtube,
                      "timeout": timeout})
        on_progress(0.5)
        path = web.Path(out) / ("v.mp3" if audio else "v.mp4")
        path.write_bytes(b"data" * 10)
        return path, {"title": 'My: "video"/1', "width": 1, "height": 2, "duration": 3, "performer": None}
    monkeypatch.setattr(media, "download", fake)
    monkeypatch.setattr(media, "resolve_url", lambda u: u)
    return calls


def tg_bot():
    bot = make_bot()
    bot.send_video, bot.send_audio, bot.send_document = AsyncMock(), AsyncMock(), AsyncMock()
    return bot


def scenario(tmp_path, story, bot=None, **settings):
    """Runs `story(client, app, bot, server)` against a real HTTP server."""
    async def go():
        app = make_app(tmp_path, web_server=True, web_url=SITE, tmp_dir=str(tmp_path), **settings)
        b = bot or tg_bot()
        app.web = WebServer(app, b, "SaveBoxBot")
        client = TestClient(TestServer(app.web.application()))
        await client.start_server()
        try:
            await client.get("/api/me")  # gives the browser its key
            return await story(client, app, b, app.web)
        finally:
            await client.close()
            await app.web.stop()
    return asyncio.run(go())


async def ask(client, url="https://a.com/v", **more):
    r = await client.post("/api/get", json={"url": url, "lang": "en", **more}, headers=HEAD)
    assert r.status == 200
    return await r.json()


async def finish(client, job, sent=True):
    for _ in range(300):
        state = await (await client.get(f"/api/job/{job['id']}")).json()
        if state["state"] == "error" or (state["state"] == "ready" and not (sent and state["sent"] == "sending")):
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("never finished")


async def login(client, app, uid=1, pro=False):
    app.ensure(SimpleNamespace(id=uid, language_code="en"))
    if pro:
        app.db.grant_pro(uid, 30)
    answer = await (await client.post("/api/connect", json={}, headers=HEAD)).json()
    token = answer["href"].split("start=c_")[1]
    assert app.web.finish_connect(token, uid)
    return answer


# ---- without Telegram ---------------------------------------------------------
def test_visitor_gets_a_file_then_is_asked_to_connect(tmp_path, page_download):
    async def story(client, app, bot, server):
        done = await finish(client, await ask(client))
        r = await client.get(done["file"])
        assert r.status == 200 and await r.read() == b"data" * 10
        assert r.headers["Content-Disposition"].startswith("attachment") and r.headers["Content-Type"] == "video/mp4"
        assert done["sent"] == "" and not bot.send_video.await_count
        again = await ask(client)
        assert again["state"] == "error" and again["action"] == "connect" and "2 a day" in again["message"]
        assert (await (await client.get("/api/me")).json())["left"] == 0
    scenario(tmp_path, story)
    assert page_download == [{"url": "https://a.com/v", "mb": 49, "height": 720, "audio": False, "rule": "shorts",
                              "timeout": 180}]


def test_a_new_cookie_does_not_give_endless_downloads(tmp_path):
    async def story(client, app, bot, server):
        states = []
        for _ in range(4):
            client.session.cookie_jar.clear()
            await client.get("/api/me")
            job = await ask(client)
            states.append(job["state"])
            if "id" in job:
                await finish(client, job)
        assert states == ["wait", "wait", "wait", "error"]
    scenario(tmp_path, story, web_guest_ip_per_day=3)


def test_failed_downloads_are_free_for_a_visitor(tmp_path, monkeypatch):
    def broken(*a):
        raise PrivateError("x")
    monkeypatch.setattr(media, "download", broken)

    async def story(client, app, bot, server):
        for _ in range(3):
            state = await finish(client, await ask(client))
            assert state["state"] == "error" and "private" in state["message"]
        assert (await (await client.get("/api/me")).json())["left"] == 1
        assert server.stored_mb() == 0
    scenario(tmp_path, story)


def test_full_youtube_needs_pro_by_link_and_by_metadata(tmp_path, monkeypatch):
    async def by_link(client, app, bot, server):
        answer = await ask(client, FULL)
        assert answer["action"] == "pro"
        token = re.search(r"start=l_(.+)", answer["href"]).group(1)
        assert app.recall(token) == (FULL, False)  # the bot continues with the same link
    scenario(tmp_path, by_link)

    def deny(*a):
        raise NeedsProError()
    monkeypatch.setattr(media, "download", deny)

    async def by_metadata(client, app, bot, server):
        state = await finish(client, await ask(client, "https://mirror.example/v"))
        assert state["action"] == "pro" and (await (await client.get("/api/me")).json())["left"] == 1
    scenario(tmp_path / "b", by_metadata)


# ---- connected ------------------------------------------------------------------
def test_connected_person_spends_one_download_and_gets_both(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        state = await finish(client, await ask(client))
        assert state["sent"] == "yes" and state["file"]
        assert bot.send_video.await_args.args[0] == 1
        assert app.db.get_user(1)["daily_count"] == 1 and app.db.get_user(1)["total_downloads"] == 1
        assert 1 not in app.active
        me = await (await client.get("/api/me")).json()
        assert me.items() >= {"user": True, "pro": False, "left": 1}.items()
        quiet = await finish(client, await ask(client, copy=False))
        assert quiet["sent"] == "" and bot.send_video.await_count == 1
    scenario(tmp_path, story)


def test_limit_and_paywall_links_wait_for_the_payment_in_the_bot(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        assert (await ask(client, FULL))["action"] == "pro"
        assert app.take_pending(1) == [(FULL, False)]
        await finish(client, await ask(client))
        answer = await ask(client, "https://a.com/2")
        assert answer["action"] == "pro" and app.take_pending(1) == [("https://a.com/2", False)]
        assert app.db.get_user(1)["daily_count"] == 1
    scenario(tmp_path, story, free_downloads_per_day=1)


def test_pro_gets_big_files_here_and_no_ads(tmp_path, page_download):
    async def story(client, app, bot, server):
        ad = app.db.ad_create(placement="file", text="<b>Buy</b> &amp; go", url="https://s.example")
        app.db.ad_set_active(ad, 1)
        visitor = await finish(client, await ask(client))
        assert visitor["ad"]["text"] == "Buy & go" and app.db.ad_get(ad)["views"] == 1
        await login(client, app, pro=True)
        state = await finish(client, await ask(client, FULL))
        assert state["state"] == "ready" and state["ad"] is None
    scenario(tmp_path, story)
    assert page_download[1]["mb"] == 500 and page_download[1]["rule"] == "" and page_download[1]["timeout"] == 540


def test_file_too_big_for_telegram_still_reaches_the_browser(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app, pro=True)
        state = await finish(client, await ask(client))
        assert state["state"] == "ready" and state["sent"] == "no" and not bot.send_video.await_count
    scenario(tmp_path, story, pro_max_mb=0)


@pytest.mark.parametrize("error,document,sent", [
    (TelegramForbiddenError(method=MagicMock(), message="blocked"), 0, "no"),
    (TelegramBadRequest(method=MagicMock(), message="bad video"), 1, "yes"),
])
def test_telegram_trouble_never_costs_the_file(tmp_path, error, document, sent):
    bot = tg_bot()
    bot.send_video.side_effect = error

    async def story(client, app, b, server):
        await login(client, app)
        state = await finish(client, await ask(client))
        assert state["sent"] == sent and b.send_document.await_count == document
        assert (await client.get(state["file"])).status == 200
    scenario(tmp_path, story, bot)


def test_failure_gives_the_quota_back_and_offers_the_page_limit(tmp_path, monkeypatch):
    def big(*a):
        raise TooLargeError()
    monkeypatch.setattr(media, "download", big)

    async def story(client, app, bot, server):
        await login(client, app)
        state = await finish(client, await ask(client))
        assert state["action"] == "pro" and "500 MB" in state["message"]
        assert app.db.get_user(1)["daily_count"] == 0 and 1 not in app.active
    scenario(tmp_path, story)


def test_one_download_at_a_time_shared_with_the_bot(tmp_path, monkeypatch):
    asked, real = threading.Event(), media.download

    def slow(*a, **kw):  # the first download must still run when the second one is asked for
        asked.wait(5)
        return real(*a, **kw)
    monkeypatch.setattr(media, "download", slow)

    async def story(client, app, bot, server):
        await login(client, app)
        app.active.add(1)
        assert (await ask(client))["state"] == "error"
        app.active.discard(1)
        both = await asyncio.gather(ask(client), ask(client))
        asked.set()
        assert sorted(j["state"] for j in both) == ["error", "wait"]
        await finish(client, next(j for j in both if "id" in j))
        assert app.db.get_user(1)["daily_count"] == 1
    scenario(tmp_path, story)


# ---- privacy and safety ------------------------------------------------------------
def test_files_and_jobs_belong_to_one_browser(tmp_path):
    async def story(client, app, bot, server):
        job = await ask(client)
        done = await finish(client, job)
        client.session.cookie_jar.clear()
        for path in (done["file"], f"/api/job/{job['id']}"):
            assert (await client.get(path)).status == 404
        await client.get("/api/me")  # another browser with its own key
        assert (await client.get(done["file"])).status == 404
    scenario(tmp_path, story)


def test_files_are_deleted_on_time(tmp_path):
    async def story(client, app, bot, server):
        job = await ask(client)
        await finish(client, job)
        folder = server.jobs[job["id"]].folder
        server.sweep()
        assert web.Path(folder).exists()
        server.jobs[job["id"]].expires = 0
        server.sweep()
        assert not web.Path(folder).exists() and not server.jobs
    scenario(tmp_path, story)


def test_other_sites_cannot_post_and_headers_are_strict(tmp_path):
    async def story(client, app, bot, server):
        assert (await client.post("/api/get", json={"url": "https://a.com/v"})).status == 403
        page = await client.get("/ru/")
        text = await page.text()
        assert page.status == 200 and "script-src 'self'" in page.headers["Content-Security-Policy"]
        assert "onchange" not in text and "{{" not in text and 'data-api="1"' in text
        for path in ("/../savebox.db", "/%2e%2e/t.db", "/ru", "/nothing"):
            assert (await client.get(path)).status == 404
        for bad in ("[]", "x", '{"url": 5}'):
            r = await client.post("/api/get", data=bad, headers=HEAD)
            assert r.status in (200, 400)
            assert r.status == 400 or (await r.json())["state"] == "error"
        codes = [(await client.post("/api/logout", headers=HEAD)).status for _ in range(45)]
        assert codes[-1] == 429
    scenario(tmp_path, story)


def test_private_addresses_are_refused(tmp_path, monkeypatch):
    def refuse(url):
        raise ValueError("private network blocked")
    monkeypatch.setattr(media, "resolve_url", refuse)

    async def story(client, app, bot, server):
        assert (await ask(client, "http://127.0.0.1/x"))["state"] == "error"
        assert (await (await client.get("/api/me")).json())["left"] == 1 and not server.busy
    scenario(tmp_path, story)


# ---- connecting ------------------------------------------------------------------------
def test_the_bot_shows_the_same_code_and_connects_only_after_yes(tmp_path):
    async def story(client, app, bot, server):
        answer = await (await client.post("/api/connect", json={}, headers=HEAD)).json()
        arg = answer["href"].split("start=")[1]
        assert len(arg) <= 64
        m = make_msg()
        await app.cmd_start(m, CommandObject(command="start", args=arg), bot)
        assert answer["code"] in m.answer.await_args.args[0]
        yes, no = buttons(m.answer.await_args.kwargs["reply_markup"])
        assert not (await (await client.get("/api/me")).json())["user"]

        def tap(data):
            c = SimpleNamespace(data=data, from_user=m.from_user, message=make_msg(), answer=AsyncMock())
            c.message.edit_text = AsyncMock()
            return c
        await app.cb_connect(tap(yes.callback_data), bot)
        assert (await (await client.get("/api/me")).json())["user"]
        old = tap(yes.callback_data)
        await app.cb_connect(old, bot)  # a second tap changes nothing
        assert "too old" in old.answer.await_args.args[0] and not old.message.edit_text.await_count
        await client.post("/api/logout", json={}, headers=HEAD)
        assert not (await (await client.get("/api/me")).json())["user"]
        refused = await (await client.post("/api/connect", json={}, headers=HEAD)).json()
        await app.cb_connect(tap("wn:" + refused["href"].split("c_")[1]), bot)
        assert not (await (await client.get("/api/me")).json())["user"]
    scenario(tmp_path, story)


def test_browser_keys_are_not_stored(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        key = next(c.value for c in client.session.cookie_jar if c.key == "sb")
        with app.db._conn() as c:
            row = c.execute("SELECT token_hash,user_id FROM web_sessions").fetchone()
        assert row["user_id"] == 1 and key not in row["token_hash"]
    scenario(tmp_path, story)


def test_a_link_of_any_length_goes_to_the_bot(tmp_path):
    async def story(client, app, bot, server):
        long = "https://a.com/v?x=" + "y" * 900
        href = (await (await client.post("/api/handoff", json={"url": long}, headers=HEAD)).json())["href"]
        m = make_msg()
        app.route = AsyncMock()
        await app.cmd_start(m, CommandObject(command="start", args=href.split("start=")[1]), bot)
        assert app.route.await_args.args[3] == [long]
    scenario(tmp_path, story)


def test_web_needs_its_address(tmp_path):
    with pytest.raises(RuntimeError, match="WEB_URL"):
        WebServer(make_app(tmp_path, web_server=True), tg_bot(), "SaveBoxBot")


def test_names_and_ad_text_are_clean():
    assert file_name('a/b\\c: "x"?\n', ".mp4") == "a b c x.mp4" and file_name("...", ".mp3") == "savebox.mp3"
    assert plain_text("<a href='x'>Hi</a> &lt;b&gt;") == "Hi <b>"


def test_stats_count_the_page_separately(tmp_path):
    d = DB(str(tmp_path / "s.db"))
    d.log_event(0, "download_ok", "a.com", "web")
    d.log_event(1, "download_ok", "a.com", "web")
    s = d.stats(1)
    assert (s["web_files"], s["web_guest_files"], s["group_downloads"], s["active"]) == (2, 1, 0, 1)
