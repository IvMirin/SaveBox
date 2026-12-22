"""Guest mode: a user types "@savebox <link>" in ANY chat and gets the file there.

Bot API 10.0+: the bot receives `guest_message` without being a chat member and
can answer exactly once with answerGuestQuery (one InlineQueryResult). After that
it can only edit that inline message. Inline messages cannot receive a new upload,
so the file is first uploaded to a staging chat to obtain a file_id.

Flow: guest_message -> dedupe -> URL -> quota -> placeholder -> [semaphore]
-> download -> upload to staging -> editMessageMedia(file_id) -> cleanup.
Guarantees: handle() never raises (except cancellation); quota is released on
every failure after it was reserved; temp file and staging copy are always removed.

Contract of the injected callables:
  reserve_quota(user_id, url) -> True (taken) | False (daily limit) | str (i18n key of the refusal, e.g. "yt_pro")
  download(url, user_id) -> (path, title); with remove_parent=True the file's directory is removed afterwards
  on_done(user_id, ok) -> metrics hook, called once per handled request after a quota was taken
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Awaitable, Callable

from aiogram.types import (
    FSInputFile,
    InlineQueryResultArticle,
    InputMediaDocument,
    InputMediaVideo,
    InputTextMessageContent,
    Message,
)

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}»"
_SEEN_TTL_SEC = 600


def extract_first_url(text: str | None) -> str | None:
    if not text:
        return None
    m = _URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(_TRAILING)


def _url_tag(url: str) -> str:
    """Log-safe reference to a URL (user content may carry private tokens)."""
    return hashlib.sha256(url.encode()).hexdigest()[:10]


async def _noop_release(user_id: int) -> None:
    return None


async def _noop_done(user_id: int, ok: bool) -> None:
    return None


class GuestModeHandler:
    def __init__(
        self,
        *,
        bot,
        staging_chat_id: int,
        validate_url: Callable[[str], Awaitable[str]],
        unsafe_exc: type[Exception],
        reserve_quota: Callable[[int, str], Awaitable[bool | str]],
        download: Callable[[str, int], Awaitable[tuple[Path, str]]],
        t: Callable[[str, str], str],
        release_quota: Callable[[int], Awaitable[None]] = _noop_release,
        on_done: Callable[[int, bool], Awaitable[None]] = _noop_done,
        remove_parent: bool = False,
        max_concurrent: int = 2,
        lang_of: Callable[[Message], str] = lambda m: (m.from_user.language_code or "en") if m.from_user else "en",
    ):
        self.bot = bot
        self.staging_chat_id = staging_chat_id
        self.validate_url = validate_url
        self.unsafe_exc = unsafe_exc
        self.reserve_quota = reserve_quota
        self.release_quota = release_quota
        self.on_done = on_done
        self.remove_parent = remove_parent
        self.download = download
        self.t = t
        self.lang_of = lang_of
        self.semaphore = asyncio.Semaphore(max(1, max_concurrent))
        self.stats: Counter[str] = Counter()
        self._seen: dict[str, float] = {}
        self._in_flight: set[int] = set()

    # --- helpers -----------------------------------------------------------
    def _is_duplicate(self, query_id: str) -> bool:
        now = time.monotonic()
        if len(self._seen) > 1000:
            self._seen = {k: v for k, v in self._seen.items() if now - v < _SEEN_TTL_SEC}
        if query_id in self._seen and now - self._seen[query_id] < _SEEN_TTL_SEC:
            return True
        self._seen[query_id] = now
        return False

    async def _answer_text(self, query_id: str, text: str) -> str | None:
        """The single allowed answer. Returns inline_message_id or None on failure."""
        try:
            sent = await self.bot.answer_guest_query(
                guest_query_id=query_id,
                result=InlineQueryResultArticle(
                    id=uuid.uuid4().hex,
                    title="SaveBox",
                    input_message_content=InputTextMessageContent(message_text=text),
                ),
            )
            return sent.inline_message_id
        except Exception as exc:
            log.warning("guest answer failed: %s", type(exc).__name__)
            self.stats["guest_answer_failed"] += 1
            return None

    async def _edit_text(self, inline_id: str, text: str) -> None:
        try:
            await self.bot.edit_message_text(inline_message_id=inline_id, text=text)
        except Exception as exc:
            log.debug("guest edit_text skipped: %s", type(exc).__name__)

    # --- entry point -------------------------------------------------------
    async def handle(self, message: Message) -> None:
        url = extract_first_url(message.text or message.caption)
        if not url or not message.guest_query_id or not message.from_user:
            return
        qid = message.guest_query_id
        if self._is_duplicate(qid):
            self.stats["guest_duplicate"] += 1
            return
        self.stats["guest_requests"] += 1
        user_id = message.from_user.id
        lang = self.lang_of(message)

        try:
            url = await self.validate_url(url)
        except self.unsafe_exc:
            self.stats["guest_unsupported"] += 1
            await self._answer_text(qid, self.t(lang, "unsupported"))
            return
        except Exception as exc:
            log.warning("guest validate error: %s", type(exc).__name__)
            await self._answer_text(qid, self.t(lang, "error"))
            return

        if user_id in self._in_flight:
            self.stats["guest_busy"] += 1
            await self._answer_text(qid, self.t(lang, "busy"))
            return

        self._in_flight.add(user_id)
        reserved = False
        succeeded = False
        try:
            try:
                answer = await self.reserve_quota(user_id, url)
            except Exception as exc:
                log.warning("guest quota error: %s", type(exc).__name__)
                await self._answer_text(qid, self.t(lang, "error"))
                return
            reserved = answer is True
            if not reserved:
                self.stats["guest_limit"] += 1
                await self._answer_text(qid, self.t(lang, answer if isinstance(answer, str) else "limit"))
                return

            inline_id = await self._answer_text(qid, self.t(lang, "processing"))
            if inline_id is None:
                return
            async with self.semaphore:
                succeeded = await self._deliver(url, user_id, inline_id, lang)
        finally:
            self._in_flight.discard(user_id)
            if reserved and not succeeded:
                try:
                    await self.release_quota(user_id)
                except Exception as exc:
                    log.warning("guest quota release failed: %s", type(exc).__name__)
            if reserved:
                try:
                    await self.on_done(user_id, succeeded)
                except Exception as exc:
                    log.warning("guest metrics hook failed: %s", type(exc).__name__)

    async def _deliver(self, url: str, user_id: int, inline_id: str, lang: str) -> bool:
        video: Path | None = None
        staged_id: int | None = None
        try:
            video, title = await self.download(url, user_id)
            staged = await self.bot.send_video(
                chat_id=self.staging_chat_id,
                video=FSInputFile(video),
                caption=title[:900],
                disable_notification=True,
            )
            staged_id = staged.message_id
            if staged.video is not None:
                media = InputMediaVideo(media=staged.video.file_id, caption=title[:900])
            elif getattr(staged, "document", None) is not None:
                media = InputMediaDocument(media=staged.document.file_id, caption=title[:900])
            else:
                raise RuntimeError("staging upload returned no usable media")
            await self.bot.edit_message_media(inline_message_id=inline_id, media=media)
            self.stats["guest_success"] += 1
            return True
        except Exception as exc:
            log.warning("guest job failed url=%s err=%s", _url_tag(url), type(exc).__name__)
            self.stats["guest_failed"] += 1
            # the core may name the answer itself (e.g. "yt_pro"); otherwise a generic error
            await self._edit_text(inline_id, self.t(lang, getattr(exc, "user_key", None) or "error"))
            return False
        finally:
            if staged_id is not None:
                try:
                    await self.bot.delete_message(chat_id=self.staging_chat_id, message_id=staged_id)
                except Exception as exc:
                    log.debug("staging cleanup skipped: %s", type(exc).__name__)
            if video is not None:
                try:
                    if self.remove_parent:  # the core gave this job its own directory: remove .part leftovers too
                        shutil.rmtree(video.parent, ignore_errors=True)
                    else:
                        video.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("guest temp cleanup failed: %s", exc)
