"""Defects found by the independent review of 2026-12-22 (docs/process/LEDGER.md). Each test failed before the fix."""
import asyncio
import base64
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import CommandObject

from savebox import bot as botmod
from savebox import media
from test_bot import fake_download, make_app, make_bot, make_msg, run

USES = (fake_download,)

FULL = "https://www.youtube.com/watch?v=aBcDeF12345"
FULL2 = "https://www.youtube.com/watch?v=ZZZZZZ12345"


def payment(uid, product, charge="c1"):
    m = make_msg(uid=uid)
    m.successful_payment = SimpleNamespace(
        invoice_payload=f"buy:{product.id}", currency="XTR", total_amount=product.stars,
        telegram_payment_charge_id=charge, subscription_expiration_date=None,
        is_recurring=False, is_first_recurring=True)
    return m


def user(app, uid=1):
    app.ensure(SimpleNamespace(id=uid, language_code="en"))


def spy(monkeypatch, on_url=None):
    """Records downloaded URLs; on_url(url) may block the worker thread."""
    urls, real = [], botmod.download

    def fake(url, *a, **kw):
        urls.append(url)
        if on_url:
            on_url(url)
        return real(url, *a, **kw)

    monkeypatch.setattr(botmod, "download", fake)
    return urls


# 1. payment while the queue is running
def test_payment_during_running_queue_leaves_nothing_pending(tmp_path, monkeypatch):
    import threading
    app = make_app(tmp_path, free_downloads_per_day=5, cache_days=0)
    gate, started = threading.Event(), threading.Event()

    def block(url):
        if url.endswith("/slow"):
            started.set()
            gate.wait(5)

    urls = spy(monkeypatch, block)

    async def scenario():
        b = make_bot()
        first = asyncio.create_task(app.handle_link(make_msg(f"{FULL} https://a.com/slow"), b))
        await asyncio.to_thread(started.wait, 5)  # FULL was refused, the next link is downloading
        await app.paid(payment(1, app.s.products["month"]), b)
        gate.set()
        await first

    asyncio.run(scenario())
    assert urls.count(FULL) == 1
    assert 1 not in app.pending  # else the next purchase sends FULL a second time


# 2. a later refused link replaces the earlier one
def test_two_refused_messages_are_both_delivered_after_payment(tmp_path, monkeypatch):
    app = make_app(tmp_path, cache_days=0)
    urls = spy(monkeypatch)
    run(app, make_msg(FULL))
    run(app, make_msg(FULL2))
    asyncio.run(app.paid(payment(1, app.s.products["month"]), make_bot()))
    assert urls == [FULL, FULL2]


# 3. guest download running: the whole batch is thrown away
def test_batch_survives_a_running_guest_download(tmp_path, monkeypatch):
    app = make_app(tmp_path, free_downloads_per_day=10)
    urls = spy(monkeypatch)
    user(app)
    m = make_msg("https://a.com/1 https://a.com/2 https://a.com/3")

    async def scenario():
        assert await app._g_reserve(1, "https://a.com/g") is True
        t = asyncio.create_task(app.handle_link(m, make_bot()))
        await asyncio.sleep(0.2)
        await app._g_done(1, True)
        await t

    asyncio.run(scenario())
    assert urls == ["https://a.com/1", "https://a.com/2", "https://a.com/3"]


def test_paid_links_survive_a_running_guest_download(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    urls = spy(monkeypatch)
    run(app, make_msg(FULL))

    async def scenario():
        assert await app._g_reserve(1, "https://a.com/g") is True
        paying = asyncio.create_task(app.paid(payment(1, app.s.products["month"]), make_bot()))
        await asyncio.sleep(0.2)
        assert urls == []  # one download per user: waits for the guest one
        await app._g_done(1, True)
        await paying

    asyncio.run(scenario())
    assert urls == [FULL]


# 4. a failing notice drops the queue
def test_failed_queue_notice_does_not_drop_the_links(tmp_path, monkeypatch):
    app = make_app(tmp_path, free_downloads_per_day=10)
    urls = spy(monkeypatch)
    m = make_msg("https://a.com/1 https://a.com/2")
    status = m.reply.return_value
    m.reply = AsyncMock(side_effect=[TelegramNetworkError(method=None, message="timeout"), status, status, status])
    try:
        run(app, m)
    except TelegramNetworkError:
        pass
    assert urls == ["https://a.com/1", "https://a.com/2"]


def test_failed_paywall_notice_does_not_drop_other_links(tmp_path, monkeypatch):
    app = make_app(tmp_path, free_downloads_per_day=10)
    urls = spy(monkeypatch)
    m = make_msg(f"{FULL} https://a.com/2")
    status = m.reply.return_value
    gone = TelegramBadRequest(method=None, message="message to be replied not found")
    m.reply = AsyncMock(side_effect=[status, gone, status, status])  # 'added' ok, PRO offer fails
    try:
        run(app, m)
    except TelegramBadRequest:
        pass
    assert urls == ["https://a.com/2"]


# 5. PRO: links above queue_pro+1 vanish without a word
def test_links_over_the_pro_limit_are_reported(tmp_path, monkeypatch):
    app = make_app(tmp_path, queue_pro=10)
    urls = spy(monkeypatch)
    user(app)
    app.db.grant_pro(1, 30)
    m = make_msg(" ".join(f"https://a.com/{i}" for i in range(15)))
    run(app, m)
    said = [c.args[0] for c in m.reply.await_args_list if "full" in c.args[0]]
    assert len(urls) == 15 or said


# 6. more held links than the free queue: a pack buyer loses some (default limits)
def test_pack_purchase_delivers_every_held_link(tmp_path, monkeypatch):
    import threading
    app = make_app(tmp_path, cache_days=0)
    gate, started = threading.Event(), threading.Event()

    def block(url):
        if url.endswith("/slow"):
            started.set()
            gate.wait(5)

    urls = spy(monkeypatch, block)
    full = [f"https://www.youtube.com/watch?v=vid{i}aaaaaaa" for i in range(6)]
    pay = payment(1, app.s.products["pack"])

    async def scenario():
        b = make_bot()
        t = asyncio.create_task(app.handle_link(make_msg(" ".join(full[:3]) + " https://a.com/slow"), b))
        await asyncio.to_thread(started.wait, 5)
        await app.handle_link(make_msg(" ".join(full[3:])), b)  # fits: 3 waiting
        gate.set()
        await t
        await app.paid(pay, b)

    asyncio.run(scenario())
    assert all(u in urls for u in full)


# 1b. consequence of 1: the next purchase sends the file again and charges a download for it
def test_next_purchase_does_not_redeliver(tmp_path, monkeypatch):
    import threading
    app = make_app(tmp_path, free_downloads_per_day=5, cache_days=0)
    gate, started = threading.Event(), threading.Event()

    def block(url):
        if url.endswith("/slow"):
            started.set()
            gate.wait(5)

    urls = spy(monkeypatch, block)

    async def scenario():
        b = make_bot()
        t = asyncio.create_task(app.handle_link(make_msg(f"{FULL} https://a.com/slow"), b))
        await asyncio.to_thread(started.wait, 5)
        await app.paid(payment(1, app.s.products["month"], "c1"), b)
        gate.set()
        await t
        await app.paid(payment(1, app.s.products["pack"], "c2"), b)

    asyncio.run(scenario())
    assert urls.count(FULL) == 1


# 7. double tap on MP3 while it is being made
def test_double_tap_on_mp3_costs_one_download(tmp_path, monkeypatch):
    import threading
    app = make_app(tmp_path, free_downloads_per_day=5)
    gate = threading.Event()
    spy(monkeypatch, lambda u: gate.wait(5))
    user(app)
    msg = make_msg()
    token = app.remember("https://a.com/v")
    cb = SimpleNamespace(data=f"a:{token}", from_user=msg.from_user, message=msg, answer=AsyncMock())

    async def scenario():
        b = make_bot()
        t = asyncio.create_task(app.cb_audio(cb, b))
        await asyncio.sleep(0.1)
        await app.cb_audio(cb, b)
        gate.set()
        await t

    asyncio.run(scenario())
    assert app.db.get_user(1)["daily_count"] == 1


# 8. hostile start parameter
def test_hostile_start_parameter_is_answered(tmp_path):
    app = make_app(tmp_path)
    arg = "u_" + base64.urlsafe_b64encode(b"[").decode().rstrip("=")
    m = make_msg()
    asyncio.run(app.cmd_start(m, CommandObject(command="start", args=arg), make_bot()))
    assert m.reply.await_count + m.answer.await_count + m.answer_photo.await_count >= 1


# 9. a source that already is MP3 was never made smaller
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_long_mp3_source_is_reencoded_to_fit(tmp_path):
    src = tmp_path / "talk.mp3"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=60", "-b:a", "192k", str(src)], check=True)
    assert src.stat().st_size > 1_000_000
    media.shrink_mp3(src, media.mp3_bitrate(60, 500_000), 60)
    assert 300_000 < src.stat().st_size <= 500_000 and not (tmp_path / "small.mp3").exists()


def test_broken_mp3_is_left_for_the_size_check(tmp_path):
    src = tmp_path / "talk.mp3"
    src.write_bytes(b"not audio")
    media.shrink_mp3(src, 64, 10)
    assert src.read_bytes() == b"not audio" and not (tmp_path / "small.mp3").exists()


# 10. albums: one hint at most, not one per photo
def test_album_without_links_is_not_answered_ten_times(tmp_path):
    m = make_msg("")
    m.media_group_id = "g1"
    run(make_app(tmp_path), m)
    m.reply.assert_not_awaited()


def test_same_link_twice_in_one_message_is_one_download(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    monkeypatch.setattr(botmod, "resolve_url", lambda u: "https://a.com/same")  # two short links, one video
    urls = spy(monkeypatch)
    run(app, make_msg("https://s.com/1 https://s.com/2"))
    assert urls == ["https://a.com/same"]
