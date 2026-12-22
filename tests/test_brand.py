"""Boxy: the /start picture, the owner's /brand command, the page's own fonts and pictures."""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.methods import CreateNewStickerSet, GetStickerSet, SetMyProfilePhoto
from aiogram.types import FSInputFile

from savebox.bot import PICTURES, STICKERS, App
from savebox.config import Settings
from savebox.db import DB
from savebox.i18n import SUPPORTED, t
from savebox.web import HEADERS
from scripts.build_web import build

ADMIN = 99


def refusal(method=None):
    return TelegramBadRequest(method=method or GetStickerSet(name="x"), message="Bad Request: STICKERSET_INVALID")


def app_of(tmp_path, **kw):
    return App(Settings(bot_token="1:x", admin_id=ADMIN, **kw), DB(str(tmp_path / "t.db")))


def message(uid=5, chat="private"):
    m = AsyncMock()
    m.from_user = SimpleNamespace(id=uid, language_code="en", username="u", is_bot=False)
    m.chat = SimpleNamespace(id=uid, type=chat)
    m.answer_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="big")])
    return m


def start(app, m):
    asyncio.run(app.cmd_start(m, CommandObject(command="start", args=None), AsyncMock()))


def test_start_picture_is_uploaded_once_then_sent_by_id(tmp_path):
    app, first, second = app_of(tmp_path), message(), message(6)
    start(app, first)
    start(app, second)
    assert isinstance(first.answer_photo.await_args.args[0], FSInputFile)
    assert second.answer_photo.await_args.args[0] == "big"
    assert "link" in first.answer_photo.await_args.kwargs["caption"] and first.answer_photo.await_args.kwargs["reply_markup"]
    first.answer.assert_not_awaited()


@pytest.mark.parametrize("case", ["off", "group", "refused"])
def test_start_text_always_arrives(tmp_path, case):
    app = app_of(tmp_path, welcome_picture=case != "off")
    m = message(chat="group" if case == "group" else "private")
    if case == "refused":
        m.answer_photo.side_effect = refusal()
    start(app, m)
    assert "Boxy" in m.answer.await_args.args[0]


def test_welcome_fits_a_caption_in_every_language():
    for lang in SUPPORTED:
        text = t(lang, "welcome", free=10)
        assert len(text.encode("utf-16-le")) // 2 <= 1024 and len(text.split("\n")[0]) > 10, lang


def test_brand_command_builds_requests_telegram_accepts(tmp_path):
    """The real aiogram request form: every picture must be attached as a file."""
    app, sent, m = app_of(tmp_path), {}, message(ADMIN)

    class Session(AiohttpSession):
        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, GetStickerSet):
                raise refusal(method)
            files = {}
            for key, value in method.model_dump(warnings=False).items():
                self.prepare_value(value, bot=bot, files=files)
            sent[type(method)] = (method, files)
            return True

    async def run():
        bot = Bot("1:x", session=Session())
        bot._me = SimpleNamespace(username="SaveBoxBot")
        await app.cmd_brand(m, bot)
    asyncio.run(run())
    pack, files = sent[CreateNewStickerSet]
    assert pack.name == "boxy_by_SaveBoxBot" and pack.user_id == ADMIN and len(files) == len(STICKERS) == 8
    assert len(sent[SetMyProfilePhoto][1]) == 1
    assert "addstickers/boxy_by_SaveBoxBot" in m.answer.await_args.args[0] and "⚠" not in m.answer.await_args.args[0]


def test_brand_is_only_for_the_owner_and_keeps_an_existing_pack(tmp_path):
    app, bot = app_of(tmp_path), AsyncMock()
    bot.me.return_value = SimpleNamespace(username="SaveBoxBot")
    asyncio.run(app.cmd_brand(message(5), bot))
    bot.set_my_profile_photo.assert_not_awaited()
    asyncio.run(app.cmd_brand(message(ADMIN), bot))
    bot.create_new_sticker_set.assert_not_awaited()


def test_pictures_have_the_sizes_telegram_asks_for():
    size = lambda p: tuple(int.from_bytes(p.read_bytes()[a:a + 4], "big") for a in (16, 20))  # noqa: E731
    for name in STICKERS:
        file = PICTURES / "stickers" / f"{name}.png"
        w, h = size(file)
        assert max(w, h) == 512 and min(w, h) <= 512 and file.stat().st_size < 512 * 1024
    assert size(PICTURES / "description.png") == (640, 360)


@pytest.mark.parametrize("api", [True, False])
def test_page_asks_no_other_site_for_fonts_and_pictures(tmp_path, api):
    build("SaveBoxBot", "https://example.com/", tmp_path / "site", api=api)
    css = (tmp_path / "site/style.css").read_text()
    fonts = re.findall(r"url\(([^)]+)\)", css)
    assert fonts and all((tmp_path / "site" / f).is_file() for f in fonts)
    page = (tmp_path / "site/ru/index.html").read_text()
    for file in re.findall(r'(?:src|srcset|href)="(\.\./[^"]+\.\w+)"', page):
        assert (tmp_path / "site/ru" / file).is_file(), file
    assert (tmp_path / "site/og.png").is_file() and " style=" not in page
    assert "font-src 'self'" in HEADERS["Content-Security-Policy"]
