import pytest
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import SentGuestMessage, InlineQueryResultArticle

from savebox.platform10.guest_mode import GuestModeHandler, extract_first_url


class UnsafeURL(ValueError):
    pass


def guest_msg(text="look https://example.com/v/1 cool", user_id=42):
    m = MagicMock()
    m.text = text
    m.caption = None
    m.guest_query_id = "gq-1"
    m.from_user = MagicMock(id=user_id, language_code="ru")
    return m


def make_handler(tmp_path, *, quota=True, download_exc=None, unsafe=False):
    bot = AsyncMock()
    bot.answer_guest_query.return_value = SentGuestMessage(inline_message_id="inl-1")
    sent = MagicMock()
    sent.video.file_id = "FILE123"
    sent.message_id = 77
    bot.send_video.return_value = sent

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")

    async def validate(url):
        if unsafe:
            raise UnsafeURL("no")
        return url

    async def reserve(user_id, url):
        return quota

    async def download(url, user_id):
        if download_exc:
            raise download_exc
        return video, "Title"

    h = GuestModeHandler(
        bot=bot, staging_chat_id=-100500,
        validate_url=validate, unsafe_exc=UnsafeURL,
        reserve_quota=reserve, download=download,
        t=lambda lang, key: f"{lang}:{key}",
    )
    return h, bot, video


def test_extract_first_url():
    assert extract_first_url("a https://x.com/1?a=b b http://y.com") == "https://x.com/1?a=b"
    assert extract_first_url("no links") is None
    assert extract_first_url("(https://x.com/p).") == "https://x.com/p"


@pytest.mark.asyncio
async def test_no_url_no_answer(tmp_path):
    h, bot, _ = make_handler(tmp_path)
    await h.handle(guest_msg("hello bot"))
    bot.answer_guest_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_quota_exhausted_answers_limit_without_download(tmp_path):
    h, bot, _ = make_handler(tmp_path, quota=False)
    await h.handle(guest_msg())
    bot.answer_guest_query.assert_awaited_once()
    result = bot.answer_guest_query.call_args.kwargs["result"]
    assert isinstance(result, InlineQueryResultArticle)
    assert "ru:limit" in result.input_message_content.message_text
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsafe_url_answers_unsupported(tmp_path):
    h, bot, _ = make_handler(tmp_path, unsafe=True)
    await h.handle(guest_msg())
    result = bot.answer_guest_query.call_args.kwargs["result"]
    assert "ru:unsupported" in result.input_message_content.message_text
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_flow_order_and_cleanup(tmp_path):
    h, bot, video = make_handler(tmp_path)
    await h.handle(guest_msg())
    order = [c[0] for c in bot.method_calls]
    assert order == ["answer_guest_query", "send_video", "edit_message_media", "delete_message"]
    assert bot.answer_guest_query.call_args.kwargs["guest_query_id"] == "gq-1"
    assert bot.send_video.call_args.kwargs["chat_id"] == -100500
    em = bot.edit_message_media.call_args.kwargs
    assert em["inline_message_id"] == "inl-1"
    assert em["media"].media == "FILE123"
    assert not video.exists()
    assert h.stats["guest_success"] == 1


@pytest.mark.asyncio
async def test_download_failure_edits_text_and_cleans(tmp_path):
    h, bot, video = make_handler(tmp_path, download_exc=RuntimeError("boom"))
    await h.handle(guest_msg())
    bot.edit_message_text.assert_awaited_once()
    kw = bot.edit_message_text.call_args.kwargs
    assert kw["inline_message_id"] == "inl-1"
    assert kw["text"] == "ru:error"
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_failure_still_deletes_file(tmp_path):
    h, bot, video = make_handler(tmp_path)
    bot.send_video.side_effect = RuntimeError("413")
    await h.handle(guest_msg())
    assert not video.exists()
    bot.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_caption_url_also_works(tmp_path):
    h, bot, _ = make_handler(tmp_path)
    m = guest_msg(text=None)
    m.caption = "https://example.com/x"
    await h.handle(m)
    bot.answer_guest_query.assert_awaited_once()


# --- regression tests from review (F1-F5) ---
import asyncio


def make_handler2(tmp_path, **kw):
    h, bot, video = make_handler(tmp_path, **{k: v for k, v in kw.items() if k in ("quota", "download_exc", "unsafe")})
    h.released = []

    async def release(uid):
        h.released.append(uid)
    h.release_quota = release
    return h, bot, video


@pytest.mark.asyncio
async def test_F1_answer_failure_does_not_escape_and_refunds(tmp_path):
    h, bot, _ = make_handler2(tmp_path)
    bot.answer_guest_query.side_effect = RuntimeError("QUERY_ID_INVALID")
    await h.handle(guest_msg())  # must not raise
    assert h.released == [42]
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_F1_validator_unexpected_error_answers_error(tmp_path):
    h, bot, _ = make_handler2(tmp_path)

    async def boom(url):
        raise OSError("dns")
    h.validate_url = boom
    await h.handle(guest_msg())
    result = bot.answer_guest_query.call_args.kwargs["result"]
    assert result.input_message_content.message_text == "ru:error"


@pytest.mark.asyncio
async def test_F2_download_failure_refunds_quota(tmp_path):
    h, bot, _ = make_handler2(tmp_path, download_exc=RuntimeError("x"))
    await h.handle(guest_msg())
    assert h.released == [42]


@pytest.mark.asyncio
async def test_F2_success_does_not_refund(tmp_path):
    h, bot, _ = make_handler2(tmp_path)
    await h.handle(guest_msg())
    assert h.released == []


@pytest.mark.asyncio
async def test_F3_duplicate_delivery_ignored(tmp_path):
    h, bot, _ = make_handler2(tmp_path)
    m = guest_msg()
    await h.handle(m)
    await h.handle(m)
    assert bot.answer_guest_query.await_count == 1
    assert h.stats["guest_duplicate"] == 1


@pytest.mark.asyncio
async def test_F3_same_user_parallel_second_rejected(tmp_path):
    h, bot, video = make_handler2(tmp_path)
    gate = asyncio.Event()

    async def slow(url, user_id):
        await gate.wait()
        return video, "T"
    h.download = slow
    m1, m2 = guest_msg(), guest_msg()
    m2.guest_query_id = "gq-2"
    t1 = asyncio.create_task(h.handle(m1))
    await asyncio.sleep(0)
    await h.handle(m2)
    gate.set()
    await t1
    texts = [c.kwargs["result"].input_message_content.message_text for c in bot.answer_guest_query.call_args_list]
    assert "ru:busy" in texts
    assert bot.send_video.await_count == 1


@pytest.mark.asyncio
async def test_F4_global_concurrency_cap(tmp_path):
    h, bot, video = make_handler2(tmp_path)
    h.semaphore = asyncio.Semaphore(2)
    running = 0
    peak = 0

    async def dl(url, user_id):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        p = tmp_path / f"{id(url)}_{peak}_{running}.mp4"
        p.write_bytes(b"x")
        return p, "T"
    h.download = dl
    msgs = []
    for i in range(6):
        m = guest_msg(user_id=100 + i)
        m.guest_query_id = f"q{i}"
        msgs.append(m)
    await asyncio.gather(*(h.handle(m) for m in msgs))
    assert peak <= 2
    assert bot.answer_guest_query.await_count == 6


@pytest.mark.asyncio
async def test_F5_edit_failure_still_deletes_staging(tmp_path):
    h, bot, _ = make_handler2(tmp_path)
    bot.edit_message_media.side_effect = RuntimeError("MESSAGE_NOT_MODIFIED")
    await h.handle(guest_msg())
    bot.delete_message.assert_awaited_once_with(chat_id=-100500, message_id=77)
    assert h.released == [42]


@pytest.mark.asyncio
async def test_F5_document_response_uses_document_media(tmp_path):
    from aiogram.types import InputMediaDocument
    h, bot, _ = make_handler2(tmp_path)
    sent = MagicMock()
    sent.video = None
    sent.document.file_id = "DOC1"
    sent.message_id = 78
    bot.send_video.return_value = sent
    await h.handle(guest_msg())
    media = bot.edit_message_media.call_args.kwargs["media"]
    assert isinstance(media, InputMediaDocument) and media.media == "DOC1"


# --- integration contract with the SaveBox core ---
@pytest.mark.asyncio
async def test_refusal_key_from_core_is_shown(tmp_path):
    h, bot, _ = make_handler(tmp_path, quota="yt_pro")
    await h.handle(guest_msg())
    assert bot.answer_guest_query.call_args.kwargs["result"].input_message_content.message_text == "ru:yt_pro"
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_job_directory_removed_with_leftovers_and_metrics_hook(tmp_path):
    h, bot, _ = make_handler(tmp_path)
    job = tmp_path / "job"
    job.mkdir()
    (job / "v.mp4").write_bytes(b"x")
    (job / "v.f137.mp4.part").write_bytes(b"x")
    done = []

    async def dl(url, user_id):
        return job / "v.mp4", "T"

    async def on_done(uid, ok):
        done.append((uid, ok))
    h.download, h.on_done, h.remove_parent = dl, on_done, True
    await h.handle(guest_msg())
    assert not job.exists() and done == [(42, True)]
