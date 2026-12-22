"""Real aiogram Dispatcher + real Update objects; only the network session and the downloader are replaced.
Catches wrong handler signatures, filters and routing that direct handler calls cannot see."""
import asyncio
import datetime as dt

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (AnswerPreCheckoutQuery, CreateInvoiceLink, EditMessageText, GetMe, SendInvoice,
                             SendMessage, SendPhoto, SendVideo)
from aiogram.types import Chat, Message, PhotoSize, Update, User, Video

from savebox import bot as botmod
from savebox.bot import App, build_dispatcher
from savebox.config import Settings
from savebox.db import DB

NOW = dt.datetime(2026, 11, 14, tzinfo=dt.timezone.utc)
BOT_USER = User(id=100, is_bot=True, first_name="SaveBox", username="SaveBoxBot")


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *a, **k):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        result = self._answer(method)
        return result.as_(bot) if isinstance(result, Message) else result  # the real session mounts the bot too

    def _answer(self, method):
        self.calls.append(method)
        chat = Chat(id=getattr(method, "chat_id", 1) or 1, type="private")
        base = dict(message_id=len(self.calls) + 1000, date=NOW, chat=chat, from_user=BOT_USER)
        if isinstance(method, GetMe):
            return BOT_USER
        if isinstance(method, SendVideo):
            return Message(**base, video=Video(file_id="VID", file_unique_id="u", width=1, height=1, duration=1))
        if isinstance(method, SendPhoto):
            return Message(**base, photo=[PhotoSize(file_id="PIC", file_unique_id="p", width=1, height=1)])
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(**base, text="x")
        if isinstance(method, SendInvoice):
            return Message(**base)
        if isinstance(method, CreateInvoiceLink):
            return "https://t.me/$sub"
        return True


@pytest.fixture()
def env(tmp_path, monkeypatch):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(botmod, "resolve_url", lambda u: u)
    monkeypatch.setattr(botmod, "download", lambda *a: (video, {"title": "T", "domain": "a.com"}))
    s = Settings(bot_token="1:x", database_path=str(tmp_path / "i.db"), admin_id=9, free_downloads_per_day=1)
    app = App(s, DB(s.database_path))
    session = FakeSession()
    return app, build_dispatcher(app), Bot("1:x", session=session), session


def user(uid=1):
    return {"id": uid, "is_bot": False, "first_name": "U", "language_code": "en"}


def message(n, text=None, uid=1, chat_type="private", **extra):
    chat = {"id": uid if chat_type == "private" else -100, "type": chat_type}
    body = {"message_id": n, "date": int(NOW.timestamp()), "chat": chat, "from": user(uid), **extra}
    if text is not None:
        body["text"] = text
        if text.startswith("/"):
            body["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return {"update_id": n, "message": body}


def callback(n, data, uid=1):
    msg = message(n, "menu")["message"]
    msg["from"] = {"id": 100, "is_bot": True, "first_name": "SaveBox"}
    return {"update_id": n, "callback_query": {"id": str(n), "from": user(uid), "chat_instance": "c", "data": data,
                                               "message": msg}}


def feed(dp, bot, raw):
    asyncio.run(dp.feed_update(bot, Update.model_validate(raw)))


def kinds(session):
    return [type(c).__name__ for c in session.calls]


def test_main_path_link_to_file_through_the_dispatcher(env):
    app, dp, bot, session = env
    feed(dp, bot, message(1, "/start"))
    feed(dp, bot, message(2, "look https://a.com/v"))
    names = kinds(session)
    assert names.count("SendVideo") == 1 and "SendChatAction" in names and "DeleteMessage" in names
    video = next(c for c in session.calls if isinstance(c, SendVideo))
    assert video.reply_markup and video.caption.startswith("T")
    assert "last free" in session.calls[-1].text  # free quota of 1 is used up -> offer shown once
    feed(dp, bot, message(3, "https://a.com/other"))
    assert session.calls[-1].reply_markup.inline_keyboard[0][0].url == "https://t.me/$sub"  # paywall


@pytest.mark.parametrize("command", ["/help", "/pro", "/buy", "/me", "/referral", "/language", "/privacy", "/terms",
                                     "/paysupport", "/support", "/start pro", "/start ref_5"])
def test_every_user_command_answers(env, command):
    app, dp, bot, session = env
    feed(dp, bot, message(1, command))
    assert any(getattr(c, "text", None) or getattr(c, "caption", None) for c in session.calls), command


def test_admin_commands_are_closed_to_others(env):
    app, dp, bot, session = env
    for command in ("/stats", "/refund abc", "/grant 1 5"):
        feed(dp, bot, message(1, command, uid=1))
    assert not any(isinstance(c, SendMessage) for c in session.calls)
    feed(dp, bot, message(2, "/stats 30", uid=9))
    assert "SaveBox, last 30 days" in session.calls[-1].text


def test_buttons_and_full_payment_cycle(env):
    app, dp, bot, session = env
    feed(dp, bot, message(1, "/start"))
    for data in ("m:pro", "m:ref", "m:lang", "lang:ru", "buy:pack"):
        feed(dp, bot, callback(10, data))
    names = kinds(session)
    assert names.count("AnswerCallbackQuery") == 5 and "SendInvoice" in names and "EditMessageText" in names
    assert app.lang(1) == "ru"
    assert app.db.get_user(1)["bonus_credits"] == 0  # an invoice alone grants nothing

    checkout = {"update_id": 20, "pre_checkout_query": {"id": "q", "from": user(), "currency": "XTR",
                                                         "total_amount": 25, "invoice_payload": "buy:pack"}}
    feed(dp, bot, checkout)
    assert isinstance(session.calls[-1], AnswerPreCheckoutQuery) and session.calls[-1].ok is True

    paid = message(21, successful_payment={"currency": "XTR", "total_amount": 25, "invoice_payload": "buy:pack",
                                           "telegram_payment_charge_id": "CH1", "provider_payment_charge_id": "p"})
    feed(dp, bot, paid)
    feed(dp, bot, paid)  # Telegram may deliver the same update again
    assert app.db.get_user(1)["bonus_credits"] == 10
    assert app.db.get_payment("CH1")["stars"] == 25


def test_group_chat_only_reacts_when_addressed(env):
    app, dp, bot, session = env
    feed(dp, bot, message(1, "https://a.com/v", chat_type="supergroup"))
    assert kinds(session) == ["GetMe"]
    feed(dp, bot, message(2, "/dl https://a.com/v", chat_type="supergroup"))
    assert "SendVideo" in kinds(session)


def test_full_path_with_a_real_download_and_cleanup(tmp_path, monkeypatch):
    """Update -> Dispatcher -> real yt-dlp download from a local server -> sendVideo with the real file -> cleanup.
    Only the SSRF check is bypassed, because the test server lives on 127.0.0.1."""
    import functools
    import http.server
    import shutil
    import subprocess
    import threading
    from pathlib import Path

    from savebox import media

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    site = tmp_path / "site"
    site.mkdir()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-f", "lavfi",
                    "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest", str(site / "clip.mp4")], check=True, timeout=120)
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site)))
    httpd.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    seen = {}

    def real_download(url, out, max_bytes, max_height, timeout, generic, audio, free_youtube="", on_progress=None):
        seen["dir"] = Path(out)
        return media._fetch(url, out, max_bytes, max_height, timeout, True, audio, free_youtube, on_progress)

    monkeypatch.setattr(botmod, "resolve_url", lambda u: u)
    monkeypatch.setattr(botmod, "download", real_download)
    s = Settings(bot_token="1:x", database_path=str(tmp_path / "f.db"))
    app = App(s, DB(s.database_path))
    session = FakeSession()
    try:
        feed(build_dispatcher(app), Bot("1:x", session=session),
             message(1, f"http://127.0.0.1:{httpd.server_address[1]}/clip.mp4"))
    finally:
        httpd.shutdown()
    video = next(c for c in session.calls if isinstance(c, SendVideo))
    assert Path(video.video.path).name == "clip.mp4"      # the real downloaded file was handed to Telegram
    assert not seen["dir"].exists()                        # and removed afterwards
    stats = app.db.stats(1)
    assert stats["events"]["download_ok"] == 1 and stats["activated"] == 1 and stats["median_s"] is not None
    assert app.db.get_user(1)["daily_count"] == 1


def test_admin_panel_ad_creation_and_unsubscribe_through_the_dispatcher(env):
    app, dp, bot, session = env
    for command in ("/admin", "/ad_new file", "/user 1"):
        feed(dp, bot, message(1, command, uid=1))
    assert not any(isinstance(c, SendMessage) for c in session.calls)  # closed to non-admins
    feed(dp, bot, message(2, "/admin", uid=9))
    assert "SaveBox admin" in session.calls[-1].text
    for data in ("adm:stats:7", "adm:ads", "adm:push", "adm:help", "adm:home"):
        feed(dp, bot, callback(10, data, uid=9))
        assert isinstance(session.calls[-1], EditMessageText), data
    ad_text = message(3, "Big <sale>", uid=9)["message"]
    ad_text["entities"] = [{"type": "bold", "offset": 0, "length": 3}]
    feed(dp, bot, message(4, '/ad_new file url=https://shop.example button="Go"', uid=9, reply_to_message=ad_text))
    preview = next(c for c in session.calls if isinstance(c, SendMessage) and c.parse_mode == "HTML")
    assert "<b>Big</b> &lt;sale&gt;" in preview.text  # formatting kept, user text escaped
    feed(dp, bot, callback(11, "adm:ad:1:on", uid=9))
    feed(dp, bot, message(5, "https://a.com/v", uid=2))
    assert "last free" in session.calls[-1].text  # one extra message at most: the quota message wins over the ad
    feed(dp, bot, callback(12, "unsub", uid=2))
    assert app.db.get_user(2)["ads_off"] == 1
