"""Defects found by the independent review of 2026-12-22 (the page, the bot around it). Each test failed before its fix."""
import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import CommandObject

REPO = Path(__file__).resolve().parent.parent

from savebox import bot as botmod
from savebox import media
from savebox.media import TooLargeError
from savebox.web import WebServer
from test_bot import buttons, make_app, make_bot, make_msg
from test_web import FULL, SITE, ask, finish, login, scenario


@pytest.fixture(autouse=True)
def downloads(monkeypatch, tmp_path):
    def page(url, out, max_bytes, height, timeout, generic, audio, free_youtube="", on_progress=None):
        path = Path(out) / ("v.mp3" if audio else "v.mp4")
        path.write_bytes(b"data")
        return path, {"title": "T", "width": 1, "height": 2, "duration": 3, "performer": None}
    monkeypatch.setattr(media, "download", page)
    monkeypatch.setattr(media, "resolve_url", lambda u: u)
    monkeypatch.setattr(botmod, "resolve_url", lambda u: u)
    monkeypatch.setattr(botmod, "download", page)


# 1 ---------------------------------------------------------------------------
def test_pro_button_keeps_the_mp3_choice_and_delivers_once(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        answer = await ask(client, FULL, audio=True)  # "Music, MP3", full YouTube video, free plan
        assert answer["action"] == "pro"
        m = make_msg()
        await app.cmd_start(m, CommandObject(command="start", args=answer["href"].split("start=")[1]), make_bot())
        m.successful_payment = SimpleNamespace(
            currency="XTR", invoice_payload="buy:pack", total_amount=app.s.pack_stars, telegram_payment_charge_id="c1",
            subscription_expiration_date=None, is_recurring=False, is_first_recurring=False)
        await app.paid(m, make_bot())
        got = (m.reply_audio.await_count, m.reply_video.await_count)
        assert got == (1, 0), f"one MP3 was asked for, delivered (mp3, video) = {got}; " \
                              f"credits left {app.db.get_user(1)['bonus_credits']} of {app.s.pack_downloads}"
    scenario(tmp_path, story)


# 2 ---------------------------------------------------------------------------
NODE = r"""
const real = setTimeout;
globalThis.setTimeout = (f) => real(f, 2);
const els = new Map(), winL = {};
const el = (id) => {
  if (!els.has(id)) els.set(id, { id, value: "", textContent: "", hidden: false, checked: true, clicks: 0, l: {},
    dataset: new Proxy({}, { get: (_, k) => String(k) }), children: [{}, {}, {}],
    addEventListener(t, f) { this.l[t] = f; }, click() { this.clicks++; }, focus() {}, removeAttribute() {},
    scrollIntoView() {} });
  return els.get(id);
};
globalThis.document = { getElementById: el, documentElement: { lang: "en", dataset: {} }, hidden: false,
  querySelector: () => ({ value: "video" }), querySelectorAll: () => [] };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.addEventListener = (t, f) => { winL[t] = f; };
globalThis.open = () => ({ close() {} });
globalThis.location = {};
const calls = [], state = { user: false, meFails: 0, busy: false, polls: 0, key: false };
const reply = (body, status = 200) => ({ ok: status === 200, status, json: async () => body });
globalThis.fetch = async (url, opts) => {
  const path = url.split("/api/")[1];
  const body = opts?.body ? JSON.parse(opts.body) : null;
  calls.push([path, body?.url]);
  if (path === "me") {
    if (state.meFails-- > 0) throw new Error("offline");
    state.key = true; // the answer that sets the cookie
    return reply({ user: state.user, pro: false, left: 1 });
  }
  if (path === "connect") { state.user = true; return reply({ code: "1234", href: "https://t.me/x" }); }
  if (path === "get") {
    if (!state.key) return reply({}, 400); // web.py: no cookie
    if (body.url.includes("refused")) return reply({ state: "error", message: "limit", action: "connect" });
    if (state.busy) return reply({ state: "error", message: "busy", action: "" });
    state.busy = true;
    return reply({ id: "j1", state: "wait" });
  }
  if (++state.polls < 6) return reply({ state: "work", done: 0.1 });
  state.busy = false;
  return reply({ state: "ready", file: "/file/j1", name: "v.mp4", size: 1, sent: "", ad: null });
};
const pause = (ms) => new Promise((d) => real(d, ms));
const SCENARIO = process.argv[2];
const link = (u) => winL["savebox:link"]({ detail: { link: u, member: SCENARIO === "from_bot" } });
if (SCENARIO === "offline_first") state.meFails = 1;
await import("./download.js");
if (SCENARIO === "second_click") {
  link("https://a.com/one"); await pause(3);
  link("https://a.com/one"); await pause(200);   // Paste pressed again while the first one is loading
  console.log(el("save").clicks);
} else if (SCENARIO === "stale_retry") {
  link("https://a.com/refused"); await pause(30);
  link("https://a.com/other"); await pause(200);
  el("connect").l.click(); await pause(200);
  console.log(calls.filter((c) => c[1] === "https://a.com/refused").length);
} else if (SCENARIO === "from_bot") {
  link("https://a.com/big"); await pause(100);
  const before = calls.filter((c) => c[0] === "get").length;
  el("connect").l.click(); await pause(200);
  console.log(before, calls.filter((c) => c[0] === "get").length);
} else {
  link("https://a.com/one"); await pause(200);
  console.log(calls.filter((c) => c[0] === "me").length > 1 ? "retried" : "never retried");
}
process.exit(0);
"""


def node(tmp_path, scenario_name):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    for name in ("download.js", "link.js"):
        shutil.copy(REPO / "web" / name, tmp_path / name)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    (tmp_path / "run.js").write_text(NODE)
    done = subprocess.run(["node", "run.js", scenario_name], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_js_second_request_does_not_lose_the_running_file(tmp_path):
    assert node(tmp_path, "second_click") == "1", "the quota is spent but the file is never given to the browser"


# 3 ---------------------------------------------------------------------------
def test_disk_limit_counts_files_being_downloaded(tmp_path, monkeypatch):
    def big(url, out, *a):
        path = Path(out) / "v.mp4"
        with open(path, "wb") as f:
            f.truncate(45 * 1048576)  # sparse, no real disk
        return path, {"title": "T"}
    monkeypatch.setattr(media, "download", big)

    async def story(client, app, bot, server):
        jobs = []
        await app.slots.acquire(0)  # both slots are taken: nothing finishes while requests arrive
        await app.slots.acquire(0)
        for _ in range(5):
            client.session.cookie_jar.clear()
            await client.get("/api/me")
            job = await ask(client)
            jobs.append(job["state"])
        assert jobs == ["wait", "wait", "error", "error", "error"]
        app.slots.release()
        app.slots.release()
        for _ in range(200):
            if all(j.state in ("ready", "error") for j in server.jobs.values()):
                break
            await asyncio.sleep(0.01)
        assert server.stored_mb() <= app.s.web_store_mb, f"{server.stored_mb():.0f} MB kept, limit 100"
    scenario(tmp_path, story, web_store_mb=100)


# 4 ---------------------------------------------------------------------------
def test_bot_starts_when_the_page_cannot(tmp_path, monkeypatch):
    app = make_app(tmp_path, web_server=True, web_url="")  # WEB_URL=http://... also ends up empty
    polling = AsyncMock()
    fake = make_bot()
    fake.delete_webhook, fake.session = AsyncMock(), SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(botmod, "load_settings", lambda: app.s)
    monkeypatch.setattr(botmod, "make_bot", lambda s: fake)
    monkeypatch.setattr(botmod, "publish_profile", AsyncMock())
    monkeypatch.setattr(botmod, "build_dispatcher", lambda a: SimpleNamespace(start_polling=polling))
    asyncio.run(botmod.main())
    polling.assert_awaited_once()


# 5 ---------------------------------------------------------------------------
def test_too_large_does_not_sell_a_pack_that_cannot_help(tmp_path, monkeypatch):
    def huge(*a):
        raise TooLargeError()
    monkeypatch.setattr(botmod, "download", huge)
    app = make_app(tmp_path, web_server=True, web_url=SITE)
    m = make_msg("https://a.com/v")
    asyncio.run(app.handle_link(m, make_bot()))
    offered = [b.callback_data for b in buttons(m.status.edit_text.await_args.kwargs["reply_markup"])]
    assert "buy:pack" not in offered, f"a pack keeps the 49 MB limit, yet it is offered: {offered}"


# 6 ---------------------------------------------------------------------------
@pytest.mark.parametrize("one,two", [("2001:db8::1", "2001:db8::2"), ("2a00:1::aaaa", "2a00:1::bbbb")])
def test_one_ipv6_network_is_one_address(one, two):
    request = lambda ip: SimpleNamespace(headers={"X-Forwarded-For": ip}, remote=None)  # noqa: E731
    assert WebServer.address(request(one)) == WebServer.address(request(two))


# 7 ---------------------------------------------------------------------------
def test_js_an_old_refused_link_is_not_downloaded_after_connect(tmp_path):
    assert node(tmp_path, "stale_retry") == "1", "the old refused link is requested again and spends a download"


# 8 ---------------------------------------------------------------------------
def test_js_browser_without_a_key_recovers(tmp_path):
    assert node(tmp_path, "offline_first") == "retried", "no cookie: every Download says 'No connection' until reload"


# 9 ---------------------------------------------------------------------------
def test_polling_a_job_cannot_evict_other_peoples_buttons(tmp_path, monkeypatch):
    def huge(*a):
        raise TooLargeError()
    monkeypatch.setattr(media, "download", huge)

    async def story(client, app, bot, server):
        victim = app.remember("https://a.com/someone-elses")  # the MP3 button under another person's file
        job = await ask(client)
        assert (await finish(client, job))["action"] == "pro"
        for _ in range(botmod.LINK_MAX):  # GET is not rate limited
            await client.get(f"/api/job/{job['id']}")
        assert app.recall(victim), "one visitor's polling removed every remembered link"
    scenario(tmp_path, story)


# 10 --------------------------------------------------------------------------
def test_page_respects_ad_every(tmp_path):
    async def story(client, app, bot, server):
        ad = app.db.ad_create(placement="file", text="Buy", url="https://x.test")
        app.db.ad_set_active(ad, 1)
        done = await finish(client, await ask(client))
        assert done["ad"] is None, "ads start with file 5, but the very first file already carries an ad"
    scenario(tmp_path, story, ad_from=5)


# 11 --------------------------------------------------------------------------
def test_an_expired_page_link_says_so(tmp_path):
    app = make_app(tmp_path)  # after a restart or 6 hours the l_ key is gone
    m = make_msg()
    asyncio.run(app.cmd_start(m, CommandObject(command="start", args="l_gone1234567"), make_bot()))
    text = m.answer.await_args.args[0]
    assert text != botmod.t("en", "welcome", free=2), "the person only gets the generic welcome"


# added with the fixes ---------------------------------------------------------
def test_js_pro_user_sent_by_the_bot_connects_first(tmp_path):
    assert node(tmp_path, "from_bot") == "0 1", "the link must wait for Telegram and then start by itself"


def test_a_browser_can_be_disconnected_from_the_bot(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        m = make_msg("/me")
        await app.cmd_me(m, make_bot())
        assert "wx" in [b.callback_data for b in buttons(m.answer.await_args.kwargs["reply_markup"])]
        await app.cb_disconnect(SimpleNamespace(data="wx", from_user=m.from_user, message=None, answer=AsyncMock()))
        assert not (await (await client.get("/api/me")).json())["user"]
    scenario(tmp_path, story)


def test_stopping_gives_the_quota_back_and_removes_files(tmp_path):
    async def story(client, app, bot, server):
        await login(client, app)
        await app.slots.acquire(0)
        await app.slots.acquire(0)
        await ask(client)
        assert app.db.get_user(1)["daily_count"] == 1
        await server.stop()
        assert app.db.get_user(1)["daily_count"] == 0 and not Path(server.root).exists() and 1 not in app.active
    scenario(tmp_path, story)
