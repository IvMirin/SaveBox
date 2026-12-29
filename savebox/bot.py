import asyncio
import logging
import os
import re
import secrets
import shutil
import shlex
import tempfile
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    EphemeralMessageParameters,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputProfilePhotoStatic,
    InputSticker,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from .adsgram import NetAd, fetch_ad
from .config import SUBSCRIPTION_PERIOD, USD_PER_STAR, Settings, load_settings
from .db import AD_PLACEMENTS, DB, OK_KINDS, SUB_EARLY, hours_to_reset, now
from .i18n import SUPPORTED, detect_language, t
from .media import (MediaError, NeedsProError, PrivateError, TooLargeError, UnsupportedError, cache_key, domain_of,
                    download, link_from_start, message_urls, redact, resolve_url, youtube_kind)
from .platform10.guest_mode import GuestModeHandler
from .platform10.settings_sync import desired_settings, sync_bot_settings
from .priority import PrioritySlots
from .vision import MAX_IMAGE, NAMES, VisionError, find_by_title, read_screenshot

log = logging.getLogger("savebox")

PRIO_PRO, PRIO_FREE = 0, 1
LINK_TTL = 6 * 3600  # how long the "MP3" button under a file keeps working
LINK_MAX = 2000
LINKS_PER_MESSAGE = 20  # more links in one message are not even looked at
GUEST_POLL = 0.5
PENDING_TTL = 3600  # how long a link refused by the paywall waits for the payment
PROGRESS_EVERY = 3.0  # seconds between progress updates; private chats only
CONFETTI = "5046509860389126442"  # Telegram's built-in 🎉 message effect
AUDIO_LABEL = "🎵 MP3"
PICTURES = Path(__file__).parent / "pictures"  # Boxy, drawn from brand/
STICKERS = {"01-wait": "👀", "02-work": "⏳", "03-done": "👍", "04-fail": "😢", "05-love": "❤️", "06-wow": "😮",
            "07-sleep": "😴", "08-pro": "⭐"}
PUSH_TICK = 900  # seconds between push rounds
PUSH_BATCH = 3000  # users per ad per round
AD_TEXT_MAX, AD_CAPTION_MAX = 3500, 900  # HTML length; Telegram limits are 4096 and 1024 visible characters


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


class App:
    """All bot logic lives here so it can be tested without Telegram."""

    def __init__(self, settings: Settings, db: DB):
        self.s = settings
        self.db = db
        self.slots = PrioritySlots(settings.max_concurrent_downloads)
        self.active: set[int] = set()  # one running download per user: no quota races, no queue hogging
        self.links: OrderedDict = OrderedDict()  # token -> (url, expires); memory only, never written to disk
        self.queues: dict[int, deque] = {}  # user -> links waiting for their turn (memory only)
        self.current: dict[int, tuple] = {}  # user -> the (url, audio) being delivered now
        self.pending: OrderedDict = OrderedDict()  # user -> (jobs, expires): links to deliver right after payment
        self.sub_link: str | None = None  # reusable invoice link of the monthly subscription
        self.welcome_photo: str | None = None  # Telegram's id of the /start picture
        self.pushing = False  # one push round at a time
        self.web = None  # savebox/web.py, when WEB_SERVER=1
        self.page_on = settings.web_server  # turned off when the page could not start: never send people there
        self.guest: GuestModeHandler | None = None  # created on the first guest message
        self.guest_kinds: dict[int, str] = {}  # quota kind taken by a running guest request, for refunds

    # ---- helpers -----------------------------------------------------
    def lang(self, user_id: int) -> str:
        row = self.db.get_user(user_id)
        return row["language"] if row else "en"

    def ensure(self, user, chat_type: str = "private", source: str = ""):
        created = self.db.ensure_user(user.id, detect_language(user.language_code))
        if created:  # `source` is where the user came from: lets /stats show which channel brings money
            self.db.log_event(user.id, "new_user", source, chat_type)
        return self.db.get_user(user.id), created

    def remember(self, url) -> str:
        """`url`: a link, or (link, audio) for a start parameter made by our page."""
        token = secrets.token_urlsafe(8)
        self.links[token] = (url, time.monotonic() + LINK_TTL)
        while len(self.links) > LINK_MAX:
            self.links.popitem(last=False)
        return token

    def recall(self, token: str):
        item = self.links.get(token)
        return item[0] if item and item[1] > time.monotonic() else None

    def hold_for_payment(self, uid: int, jobs: list) -> None:
        """The paywall refused these links: deliver them by themselves as soon as the user pays.
        Links refused earlier are kept; the newest ones win when there are too many."""
        merged = list(dict.fromkeys(self.take_pending(uid) + list(jobs)))[-(self.s.queue_pro + 1):]
        self.pending[uid] = (merged, time.monotonic() + PENDING_TTL)
        while len(self.pending) > LINK_MAX:
            self.pending.popitem(last=False)

    def take_pending(self, uid: int) -> list:
        jobs, expires = self.pending.pop(uid, ([], 0))
        return jobs if expires > time.monotonic() else []

    def ref_link(self, username: str, user_id: int) -> str:
        return f"https://t.me/{username}?start=ref_{user_id}"

    def caption(self, title: str, pro: bool, username: str) -> str:
        tag = f"\n\n@{username}" if self.s.caption_promo and not pro and username else ""
        return title[:900] + tag

    @staticmethod
    def is_addressed(m: Message, me) -> bool:
        """In groups react only to /dl, an @mention, or a reply to the bot: no spam, no accidental downloads."""
        if m.chat.type == "private":
            return True
        text = (m.text or m.caption or "").lower()
        if text.startswith("/dl"):
            return True
        if me.username and f"@{me.username}".lower() in text:
            return True
        r = m.reply_to_message
        return bool(r and r.from_user and r.from_user.id == me.id)

    @staticmethod
    def pick_urls(m: Message, me) -> list:
        urls = message_urls(m)
        r = m.reply_to_message  # "@bot" as a reply to a message containing a link
        if not urls and r and not (r.from_user and r.from_user.id == me.id):
            urls = message_urls(r)
        return urls

    def paid_only(self, url: str) -> bool:
        """Free daily downloads take only what YT_FREE allows from YouTube (default: Shorts)."""
        kind = youtube_kind(url)
        if kind is None or self.s.youtube_free == "all":
            return False
        return kind == "full" or self.s.youtube_free == "none"

    def free_youtube(self, kind: str) -> str:
        """Second layer for the download itself: free daily downloads carry the YouTube rule into yt-dlp's
        metadata check; PRO and paid/bonus downloads carry none."""
        return self.s.youtube_free if kind == "daily" and self.s.youtube_free != "all" else ""

    async def notice(self, m: Message, uid: int, text: str, markup=None) -> None:
        """Limit and PRO notices. In groups they are shown only to the person who asked (Bot API 10.2+
        ephemeral messages), so the bot does not spam the group; if Telegram refuses, a normal reply.
        A notice that cannot be shown is only logged: it must never cost the user the links in the queue."""
        if m.chat.type != "private" and self.s.ephemeral_in_groups:
            try:
                await m.answer(text, reply_markup=markup,
                               ephemeral_message_parameters=EphemeralMessageParameters(receiver_user_id=uid))
                return
            except TelegramBadRequest as e:
                log.info("ephemeral notice refused, replying normally: %s", e)
            except TelegramAPIError as e:
                log.info("notice not shown: %s", e)
                return
        try:
            await m.reply(text, reply_markup=markup)
        except TelegramAPIError as e:
            log.info("notice not shown: %s", e)

    @staticmethod
    async def tell(status, m: Message, text: str, markup=None) -> None:
        """Show the outcome in the status message, or as a new reply when there is none."""
        try:
            if status is not None:
                await status.edit_text(text, reply_markup=markup)
            else:
                await m.reply(text, reply_markup=markup)
        except TelegramAPIError:
            pass

    async def show_progress(self, status, lang: str, state: dict) -> None:
        """Keeps the status message alive while a file downloads: a bar and a percentage, in steps of 5%."""
        shown = 0
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            pct = min(99, int(state["done"] * 100))
            if pct >= shown + 5:
                shown = pct
                bar = "▰" * (pct // 10) + "▱" * (10 - pct // 10)
                await self.tell(status, None, f"{t(lang, 'processing')}\n{bar} {pct}%")

    # ---- keyboards ---------------------------------------------------
    async def subscription_link(self, bot: Bot, product):
        if self.sub_link is None:
            try:
                self.sub_link = await bot.create_invoice_link(
                    title="SaveBox PRO",
                    description="SaveBox PRO — monthly",
                    payload=f"buy:{product.id}",
                    currency="XTR",
                    prices=[LabeledPrice(label="PRO", amount=product.stars)],
                    subscription_period=SUBSCRIPTION_PERIOD,
                )
            except TelegramAPIError as e:
                log.warning("subscription link failed, selling a one-time month instead: %s", e)
        return self.sub_link

    def product_label(self, lang: str, product, stars: int | None = None) -> str:
        stars = product.stars if stars is None else stars
        if product.credits:
            return t(lang, "btn_pack", n=product.credits, stars=stars)
        return t(lang, f"btn_{product.id}", stars=stars)

    async def pay_link(self, bot: Bot, product, uid: int) -> str:
        """An invoice link for the page, only for the account that is signed in there: PRO goes to whoever pays, so
        another Telegram account is stopped before the money moves. Raises TelegramAPIError when there is no link."""
        label = self.product_label(self.lang(uid), product)
        return await bot.create_invoice_link(
            title="SaveBox PRO" if product.days else f"SaveBox +{product.credits}", description=label,
            payload=f"buy:{product.id}:{uid}", currency="XTR",
            prices=[LabeledPrice(label=label[:32], amount=product.stars)],
            **({"subscription_period": SUBSCRIPTION_PERIOD} if product.recurring else {}))

    async def shop_kb(self, bot: Bot, lang: str, user_id: int, private: bool, packs: bool = True) -> InlineKeyboardMarkup:
        """packs=False: the pack would not help here (it does not raise the size limit)."""
        me = await bot.me()
        if not private:  # invoices can only be paid in the private chat
            return kb([InlineKeyboardButton(text=t(lang, "btn_shop"), url=f"https://t.me/{me.username}?start=pro")])
        products = self.s.products
        subscribed = self.db.usage(user_id, self.s.free_downloads_per_day)["auto_renew"]
        rows = []
        if "month" in products and not subscribed:
            p = products["month"]
            label = t(lang, "btn_month", stars=p.stars)
            link = await self.subscription_link(bot, p) if p.recurring else None
            rows.append([InlineKeyboardButton(text=label, url=link, style="success") if link
                         else InlineKeyboardButton(text=label, callback_data="buy:month", style="success")])
        if "year" in products:
            p = products["year"]
            off = f" (−{self.s.year_discount}%)" if self.s.year_discount > 0 else ""
            rows.append([InlineKeyboardButton(text=t(lang, "btn_year", stars=p.stars) + off, callback_data="buy:year")])
        if "pack" in products and packs:
            p = products["pack"]
            rows.append([InlineKeyboardButton(text=t(lang, "btn_pack", n=p.credits, stars=p.stars),
                                              callback_data="buy:pack")])
        return kb(*rows)

    def menu_kb(self, lang: str) -> InlineKeyboardMarkup:
        return kb(
            [InlineKeyboardButton(text=t(lang, "btn_shop"), callback_data="m:pro"),
             InlineKeyboardButton(text=t(lang, "btn_invite"), callback_data="m:ref")],
            [InlineKeyboardButton(text=t(lang, "btn_lang"), callback_data="m:lang")],
            [InlineKeyboardButton(text="📲 Android · iPhone · PC", url=self.s.web_url)]
            if self.s.web_url and (self.page_on or not self.s.web_server) else [],
        )

    def file_kb(self, lang: str, url: str, username: str, user_id: int, audio: bool) -> InlineKeyboardMarkup:
        share = "https://t.me/share/url?url={}&text={}".format(
            quote(self.ref_link(username, user_id), safe=""), quote(t(lang, "share_text"), safe=""))
        row = []
        if self.s.enable_audio and not audio:
            row.append(InlineKeyboardButton(text=AUDIO_LABEL, callback_data=f"a:{self.remember(url)}"))
        row.append(InlineKeyboardButton(text=t(lang, "btn_share"), url=share))
        return kb(row)

    # ---- sending -----------------------------------------------------
    @staticmethod
    async def send_file(m: Message, path: Path, meta: dict, caption: str, markup, audio: bool):
        """Returns (file_id, kind) so the next request for the same link is instant."""
        file = FSInputFile(path)
        if audio:
            sent = await m.reply_audio(file, caption=caption, title=meta["title"][:64], performer=meta.get("performer"),
                                       duration=meta.get("duration"), reply_markup=markup)
            return (sent.audio.file_id if sent.audio else None), "audio"
        if path.suffix.lower() == ".mp4":
            try:
                sent = await m.reply_video(file, caption=caption, width=meta.get("width"), height=meta.get("height"),
                                           duration=meta.get("duration"), supports_streaming=True, reply_markup=markup)
                if sent.video:
                    return sent.video.file_id, "video"
                if sent.animation:  # Telegram turns short silent clips into animations
                    return sent.animation.file_id, "animation"
                return None, "video"
            except TelegramBadRequest:
                log.info("sendVideo rejected, falling back to document")
        sent = await m.reply_document(file, caption=caption, reply_markup=markup)
        return (sent.document.file_id if sent.document else None), "document"

    @staticmethod
    async def send_cached(m: Message, hit, caption: str, markup) -> None:
        method = {"video": m.reply_video, "audio": m.reply_audio, "animation": m.reply_animation}.get(
            hit["kind"], m.reply_document)
        await method(hit["file_id"], caption=caption, reply_markup=markup)

    # ---- core loop: link -> file -------------------------------------
    async def submit(self, m: Message, bot: Bot, user, jobs: list, paid: bool = False) -> None:
        """Run links one after another per user. Links sent meanwhile wait in the queue instead of being refused.
        jobs: [(url, audio)]. Links refused by the paywall are kept and delivered right after the payment
        (paid=True: they always fit, whatever the plan)."""
        uid = user.id
        queue = self.queues.get(uid)
        if queue is not None:  # a double tap or the same link sent twice must not cost two downloads
            known = {self.current.get(uid)} | {(u, a) for _, u, a in queue}
            jobs = [job for job in jobs if job not in known]
            if not jobs:
                await self.notice(m, uid, t(self.lang(uid), "busy"))
                return
        limit = len(jobs) + len(queue or ()) if paid else self.s.queue_pro if self.db.is_pro(uid) else self.s.queue_free
        room = limit - len(queue) if queue is not None else limit + 1  # one runs at once, `limit` wait
        accepted, refused = jobs[:max(0, room)], jobs[max(0, room):]
        running = queue is not None
        if running:
            queue.extend((m, *job) for job in accepted)
        else:
            queue = self.queues[uid] = deque((m, *job) for job in accepted)
        try:
            lang = self.lang(uid)
            if refused:
                await self.notice(m, uid, t(lang, "queue_full", n=limit))
            elif running or len(accepted) > 1:
                await self.notice(m, uid, t(lang, "added", n=len(queue) - (0 if running else 1)))
            if running:
                return
            while queue:
                target, url, audio = queue.popleft()
                self.current[uid] = (url, audio)
                waited = 0.0
                while uid in self.active and waited < self.s.download_timeout_seconds * 3 + 120:  # guest mode or the page
                    await asyncio.sleep(GUEST_POLL)
                    waited += GUEST_POLL
                outcome = await self.deliver(target, bot, user, url, audio, last=not queue)
                if outcome == "paywall":  # only this link needs a payment, the next ones may be free
                    self.hold_for_payment(uid, [(url, audio)])
                elif outcome == "limit":  # nothing more today: keep the rest for after the payment too
                    self.hold_for_payment(uid, [(url, audio)] + [(u, a) for _, u, a in queue])
                    queue.clear()
        finally:
            if not running:
                self.queues.pop(uid, None)
                self.current.pop(uid, None)

    async def deliver(self, m: Message, bot: Bot, user, url: str, audio: bool = False, last: bool = True) -> str:
        """`m` is the message we reply to; `user` is whoever asked (differs for button presses).
        `last`: nothing else is waiting, so one extra message (offer or ad) may follow the file.
        Returns 'ok' | 'limit' (no downloads left today) | 'paywall' (this link needs PRO) | 'refused'."""
        uid, chat = user.id, m.chat.type
        private = chat == "private"
        lang = self.lang(uid)
        me = await bot.me()
        username = me.username or ""
        domain = domain_of(url)

        if uid in self.active:
            await self.notice(m, uid, t(lang, "busy"))
            return "refused"
        kind = self.db.reserve_download(uid, self.s.free_downloads_per_day, self.s.pro_daily_cap,
                                        paid_only=self.paid_only(url))
        if kind == "need_pro":  # full YouTube video on the free plan: offer PRO, spend nothing
            self.db.log_event(uid, "yt_pro_gate", domain, chat)
            await self.notice(m, uid, t(lang, "yt_pro"), await self.shop_kb(bot, lang, uid, private))
            return "paywall"
        if kind == "limit":
            self.db.log_event(uid, "limit_hit", domain, chat)
            await self.notice(m, uid, t(lang, "limit", free=self.s.free_downloads_per_day, hours=hours_to_reset()),
                              await self.shop_kb(bot, lang, uid, private))
            return "limit"
        if kind == "cap":
            await self.notice(m, uid, t(lang, "cap", cap=self.s.pro_daily_cap, hours=hours_to_reset()))
            return "refused"
        if kind not in OK_KINDS:
            return "refused"

        pro = kind == "pro"
        max_bytes = self.s.pro_max_bytes if pro else self.s.free_max_bytes
        max_mb = self.s.pro_max_mb if pro else self.s.free_max_mb
        height = self.s.pro_max_height if pro else self.s.free_max_height
        variant = "audio" if audio else f"video:{height}:{max_mb}"
        if youtube_kind(url) and kind != "daily":  # paid YouTube files are never served to free users from cache
            variant += ":paid"
        key = cache_key(url, variant)
        markup = self.file_kb(lang, url, username, uid, audio)

        self.active.add(uid)
        ok, cached, status, started = False, False, None, time.monotonic()
        outcome, state, ticker = "refused", {"done": 0.0}, None
        try:
            hit = self.db.cache_get(key, self.s.cache_days)
            if hit:
                try:
                    await self.send_cached(m, hit, self.caption(hit["title"], pro, username), markup)
                    ok = cached = True
                except TelegramBadRequest:
                    self.db.cache_drop(key)  # Telegram no longer accepts this file_id
            if not ok:
                queued = (not pro) and self.slots.is_busy
                if queued:
                    self.db.log_event(uid, "queued", domain, chat)
                    status = await m.reply(t(lang, "queued", pos=self.slots.waiting + 1))
                else:
                    status = await m.reply(t(lang, "processing"))
                async with self.slots.hold(PRIO_PRO if pro else PRIO_FREE):
                    if queued:
                        await self.tell(status, m, t(lang, "processing"))
                    if private:
                        ticker = asyncio.create_task(self.show_progress(status, lang, state))
                    with tempfile.TemporaryDirectory(prefix="savebox-", dir=self.s.tmp_dir or None) as tmp:
                        try:
                            path, meta = await asyncio.to_thread(
                                download, url, tmp, max_bytes, height,
                                self.s.download_timeout_seconds, self.s.allow_generic_extractor, audio,
                                self.free_youtube(kind),
                                lambda done: state.update(done=done),  # show_progress never moves the bar back
                            )
                        finally:
                            if ticker:
                                ticker.cancel()
                        await self.tell(status, m, t(lang, "sending"))
                        try:
                            await bot.send_chat_action(m.chat.id, "upload_document" if audio else "upload_video")
                        except TelegramAPIError:
                            pass
                        file_id, sent_kind = await self.send_file(
                            m, path, meta, self.caption(meta["title"], pro, username), markup, audio)
                if file_id and self.s.cache_days > 0:
                    self.db.cache_put(key, file_id, sent_kind, meta["title"])
                ok = True
        except NeedsProError:  # metadata showed a full YouTube video (mirror host, rewritten /shorts/ link...)
            outcome = "paywall"
            self.db.log_event(uid, "yt_pro_gate", domain, chat)
            if status is not None:
                try:
                    await status.delete()
                except TelegramAPIError:
                    pass
            await self.notice(m, uid, t(lang, "yt_pro"), await self.shop_kb(bot, lang, uid, private))
        except TooLargeError:
            self.db.log_event(uid, "download_too_large", domain, chat)
            text, rows = t(lang, "too_large", mb=max_mb), []
            if not pro and self.s.pro_max_mb > self.s.free_max_mb:
                self.db.log_event(uid, "too_large_upsell", domain, chat)
                text = t(lang, "too_large_pro", mb=max_mb, pro_mb=self.s.pro_max_mb)
                rows = (await self.shop_kb(bot, lang, uid, private, packs=False)).inline_keyboard
                outcome = "paywall"
            elif self.page_on and self.s.web_pro_max_mb > max_mb:  # the browser has no 50 MB limit
                if pro:
                    text = t(lang, "too_large_page", mb=max_mb, pro_mb=self.s.web_pro_max_mb)
                    rows = [[InlineKeyboardButton(text=t(lang, "btn_page"),
                                                  url=f"{self.s.web_url}?pro=1&url={quote(url, safe='')}")]]
                else:
                    text += "\n\n" + t(lang, "too_large_page_pro", pro_mb=self.s.web_pro_max_mb)
                    rows = (await self.shop_kb(bot, lang, uid, private, packs=False)).inline_keyboard
                    outcome = "paywall"
            if self.s.enable_audio and not audio:  # the sound alone usually fits
                text += "\n\n" + t(lang, "try_audio")
                rows = [*rows, [InlineKeyboardButton(text=AUDIO_LABEL, callback_data=f"a:{self.remember(url)}")]]
            await self.tell(status, m, text, kb(*rows) if rows else None)
        except (UnsupportedError, PrivateError) as e:  # a clear reason beats a generic "failed"
            reason = "unsupported" if isinstance(e, UnsupportedError) else "private"
            log.info("download refused domain=%s reason=%s", domain, reason)
            self.db.log_event(uid, f"download_{reason}", domain, chat)
            await self.tell(status, m, t(lang, reason))
        except (MediaError, TelegramAPIError, OSError) as e:
            log.warning("download failed domain=%s err=%s", domain, redact(str(e)))
            self.db.log_event(uid, "download_fail", domain, chat)
            await self.tell(status, m, t(lang, "failed"))
        except Exception:
            log.exception("unexpected download error domain=%s", domain)
            self.db.log_event(uid, "download_fail", domain, chat)
            await self.tell(status, m, t(lang, "failed"))
        finally:
            self.active.discard(uid)
            if not ok:
                self.db.refund_download(uid, kind)  # failed attempts are free

        if not ok:
            return outcome
        elapsed = 0 if cached else int((time.monotonic() - started) * 1000)
        self.db.log_event(uid, "audio_ok" if audio else "download_ok", domain, chat, elapsed)
        if cached:
            self.db.log_event(uid, "cache_hit", domain, chat)
        if status is not None:
            try:
                await status.delete()
            except TelegramAPIError:
                pass
        await self.reward(bot, uid)
        if private and last and kind != "pro":
            await self.after_file(m, bot, uid, lang, kind)
        return "ok"

    async def reward(self, bot: Bot, uid: int) -> None:
        """Count a delivered file; the first one of an invited user pays the referral bonus."""
        referrer = self.db.record_success(uid, self.s.referral_bonus_downloads, self.s.referral_reward_cap)
        if referrer:
            self.db.log_event(referrer, "referral_reward")
            try:
                await bot.send_message(
                    referrer, t(self.lang(referrer), "ref_reward", bonus=self.s.referral_bonus_downloads))
            except TelegramAPIError:
                pass

    async def after_file(self, m: Message, bot: Bot, uid: int, lang: str, kind: str) -> None:
        """At most ONE extra message after a free file, by priority:
        quota just ran out > frequent-user PRO offer > sponsor message."""
        try:
            usage = self.db.usage(uid, self.s.free_downloads_per_day)
            if kind == "daily" and usage["left"] == 0 and usage["bonus"] == 0:
                self.db.log_event(uid, "last_free_shown")
                await m.answer(t(lang, "last_free", hours=hours_to_reset()),
                               reply_markup=await self.shop_kb(bot, lang, uid, True))
                return
            total = self.db.get_user(uid)["total_downloads"]
            if self.upsell_due(total):
                self.db.log_event(uid, "upsell_shown")
                await m.answer(t(lang, "upsell", n=total, height=self.s.pro_max_height),
                               reply_markup=await self.shop_kb(bot, lang, uid, True))
                return
            # ads only after free daily downloads: never after PRO, purchased or bonus downloads
            if kind == "daily" and self.s.ad_due(self.s.free_downloads_per_day - usage["left"]):
                ad = self.db.ad_pick("file", lang)
                if ad:
                    await self.send_ad(bot, m.chat.id, ad, lang, push=False)
                    self.db.ad_viewed(ad["id"], uid)
                elif self.s.adsgram_block:  # no direct sponsor: they pay more, so the network comes second
                    net = await fetch_ad(self.s.adsgram_block, self.s.adsgram_token, uid, lang)
                    if net:
                        await self.send_net_ad(bot, m.chat.id, net, lang)
                        self.db.log_event(uid, "net_ad_view")
        except TelegramAPIError as e:
            log.info("after-file message not sent: %s", e)

    def upsell_due(self, total: int) -> bool:
        start, every = self.s.upsell_from, self.s.upsell_every
        return start > 0 and total >= start and (total - start) % every == 0

    # ---- ads -----------------------------------------------------------
    def ad_kb(self, ad, lang: str, push: bool) -> InlineKeyboardMarkup:
        rows = []
        if ad["url"]:
            rows.append([InlineKeyboardButton(text=ad["button"] or t(lang, "btn_ad_open"), url=ad["url"])])
        rows.append([InlineKeyboardButton(text=t(lang, "btn_no_ads"), callback_data="m:pro")])
        if push:
            rows.append([InlineKeyboardButton(text=t(lang, "btn_unsub"), callback_data="unsub")])
        return kb(*rows)

    async def send_ad(self, bot: Bot, chat_id: int, ad, lang: str, push: bool) -> None:
        """Every ad is labelled as an ad and offers a way out: PRO, and for pushes an opt-out."""
        text = f"{t(lang, 'ad_label')}\n\n{ad['text']}".strip()
        markup = self.ad_kb(ad, lang, push)
        if ad["photo"]:
            await bot.send_photo(chat_id, ad["photo"], caption=text, parse_mode="HTML", reply_markup=markup)
        else:
            await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)

    async def send_net_ad(self, bot: Bot, chat_id: int, ad: NetAd, lang: str) -> None:
        """AdsGram's rules: HTML text, its picture and buttons, and the message must not be forwardable."""
        text = f"{t(lang, 'ad_label')}\n\n{ad.text}"
        markup = kb(*([InlineKeyboardButton(text=label, url=link)] for label, link in ad.buttons),
                    [InlineKeyboardButton(text=t(lang, "btn_no_ads"), callback_data="m:pro")])
        if ad.image and len(text) <= 1024:
            try:
                await bot.send_photo(chat_id, ad.image, caption=text, parse_mode="HTML", reply_markup=markup,
                                     protect_content=True)
                return
            except TelegramBadRequest as e:  # Telegram could not load the picture: the text is still an ad
                log.info("ad picture refused: %s", e)
        await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup, protect_content=True)

    async def cb_unsub(self, c: CallbackQuery) -> None:
        self.ensure(c.from_user)
        self.db.set_ads_off(c.from_user.id)
        self.db.log_event(c.from_user.id, "push_off")
        await c.answer(t(self.lang(c.from_user.id), "unsubscribed"), show_alert=True)

    def push_window_open(self, hour: int | None = None) -> bool:
        start, end = self.s.push_hours
        hour = now().hour if hour is None else hour
        return start <= hour < end

    async def push_once(self, bot: Bot, force: bool = False) -> int:
        """One round of promo messages. Caps: one push per user per PUSH_EVERY_DAYS, each ad once per user,
        only free users active in the last PUSH_ACTIVE_DAYS who did not opt out. Returns messages sent."""
        if self.pushing or not self.s.push_enabled or not (force or self.push_window_open()):
            return 0
        self.pushing = True
        sent = 0
        try:
            for ad in self.db.ads_running("push"):
                left = ad["max_views"] - ad["views"] if ad["max_views"] else PUSH_BATCH
                targets = self.db.push_targets(ad["id"], ad["lang"], self.s.push_every_days,
                                               self.s.push_active_days, min(PUSH_BATCH, left))
                for row in targets:
                    result = await self.push_one(bot, ad, row["user_id"], row["language"])
                    if result == "stop":
                        break
                    sent += result == "sent"
                    await asyncio.sleep(1 / self.s.push_rate)
        finally:
            self.pushing = False
        if sent:
            log.info("push round: %s messages", sent)
        return sent

    async def push_one(self, bot: Bot, ad, uid: int, lang: str) -> str:
        for attempt in range(2):
            try:
                await self.send_ad(bot, uid, ad, lang, push=True)
                self.db.push_sent(ad["id"], uid)
                return "sent"
            except TelegramRetryAfter as e:  # flood control: wait as told, retry once
                if attempt:
                    return "stop"
                await asyncio.sleep(e.retry_after)
            except TelegramForbiddenError:  # blocked the bot or deactivated
                self.db.set_blocked(uid)
                self.db.log_event(uid, "push_blocked")
                return "skip"
            except TelegramBadRequest as e:
                if "chat not found" in str(e).lower():
                    self.db.set_blocked(uid)
                    return "skip"
                log.warning("push ad %s rejected by Telegram, pausing it: %s", ad["id"], e)
                self.db.ad_set_active(ad["id"], 0)
                return "stop"
            except TelegramAPIError as e:
                log.warning("push failed: %s", e)
                return "skip"
        return "stop"

    async def push_loop(self, bot: Bot) -> None:
        while True:
            try:
                await self.push_once(bot)
            except Exception:
                log.exception("push round failed")
            await asyncio.sleep(PUSH_TICK)

    # ---- guest mode: "@bot <link>" in any chat (Bot API 10.0+) ----------
    def guest_handler(self, bot: Bot) -> GuestModeHandler:
        if self.guest is None:
            self.guest = GuestModeHandler(
                bot=bot, staging_chat_id=self.s.guest_staging_chat_id,
                validate_url=self._g_validate, unsafe_exc=ValueError,
                reserve_quota=self._g_reserve, release_quota=self._g_release,
                download=self._g_download, on_done=self._g_done, remove_parent=True,
                t=lambda lang, key: t(lang, "failed" if key == "error" else key, free=self.s.free_downloads_per_day,
                                      hours=hours_to_reset(), cap=self.s.pro_daily_cap),
                max_concurrent=self.s.max_concurrent_downloads,
                lang_of=lambda m: self.lang(m.from_user.id) if self.db.get_user(m.from_user.id)
                else detect_language(m.from_user.language_code),
            )
        return self.guest

    async def on_guest(self, m: Message, bot: Bot) -> None:
        if m.from_user:  # create the user with the right language before the handler needs it
            self.ensure(m.from_user, "guest")
        await self.guest_handler(bot).handle(m)

    async def _g_validate(self, url: str) -> str:
        return await asyncio.to_thread(resolve_url, url)  # ValueError = unsafe or bad link

    async def _g_reserve(self, uid: int, url: str):
        if uid in self.active:  # one download per user across private chat, groups and guest mode
            return "busy"
        kind = self.db.reserve_download(uid, self.s.free_downloads_per_day, self.s.pro_daily_cap,
                                        paid_only=self.paid_only(url))
        if kind in OK_KINDS:
            self.guest_kinds[uid] = kind
            self.active.add(uid)
            return True
        if kind in ("limit", "need_pro"):
            self.hold_for_payment(uid, [(url, False)])
        if kind == "limit":
            self.db.log_event(uid, "limit_hit", domain_of(url), "guest")
        return {"need_pro": "yt_pro", "cap": "cap"}.get(kind, False)

    async def _g_release(self, uid: int) -> None:
        kind = self.guest_kinds.pop(uid, None)
        if kind:
            self.db.refund_download(uid, kind)

    async def _g_download(self, url: str, uid: int):
        kind = self.guest_kinds.get(uid, "daily")
        pro = kind == "pro"
        job = tempfile.mkdtemp(prefix="savebox-guest-", dir=self.s.tmp_dir or None)
        try:
            async with self.slots.hold(PRIO_PRO if pro else PRIO_FREE):  # shares the global download slots
                path, meta = await asyncio.to_thread(
                    download, url, job, self.s.pro_max_bytes if pro else self.s.free_max_bytes,
                    self.s.pro_max_height if pro else self.s.free_max_height,
                    self.s.download_timeout_seconds, self.s.allow_generic_extractor, False,
                    self.free_youtube(kind))
        except BaseException:
            shutil.rmtree(job, ignore_errors=True)
            raise
        return Path(path), meta["title"]

    async def _g_done(self, uid: int, ok: bool) -> None:
        self.guest_kinds.pop(uid, None)
        self.active.discard(uid)
        self.db.log_event(uid, "guest_ok" if ok else "guest_fail", chat="guest")
        if ok:
            self.db.record_success(uid, self.s.referral_bonus_downloads, self.s.referral_reward_cap)

    async def handle_link(self, m: Message, bot: Bot) -> None:
        me = await bot.me()
        if not self.is_addressed(m, me):
            return
        urls = self.pick_urls(m, me)
        if not urls and m.media_group_id:  # an album is many messages and only one has the caption
            return
        user, _ = self.ensure(m.from_user, m.chat.type)
        if not urls and self.s.anthropic_api_key and self.picture_of(m):
            await self.from_screenshot(m, bot, user["language"])
            return
        await self.route(m, bot, user["language"], urls, audio=False)

    # ---- screenshot -> link -------------------------------------------
    @staticmethod
    def picture_of(m: Message):
        """The picture to read: a photo, or an image sent as a file (sharper, so better for small text)."""
        if m.photo:
            return m.photo[-1]
        d = m.document
        return d if d and d.mime_type in ("image/jpeg", "image/png", "image/webp") else None

    async def from_screenshot(self, m: Message, bot: Bot, lang: str) -> None:
        uid, picture = m.from_user.id, self.picture_of(m)
        hint = t(lang, "no_link")
        if (picture.file_size or 0) > MAX_IMAGE:
            await m.reply(hint)
            return
        if not self.db.take_shot(uid, self.s.shots_pro if self.db.is_pro(uid) else self.s.shots_free,
                                 self.s.shots_total):
            await m.reply(t(lang, "shot_limit"))
            return
        status = await m.reply(t(lang, "shot_wait"))
        try:
            data = await bot.download(picture)
            shot = await read_screenshot(data.getvalue(), self.s.anthropic_api_key, self.s.vision_model)
        except (VisionError, TelegramAPIError, OSError, asyncio.TimeoutError) as e:
            log.warning("screenshot not read: %s", redact(str(e)))
            self.db.log_event(uid, "shot_fail", chat=m.chat.type)
            await self.tell(status, m, hint)
            return
        if shot.links:
            self.db.log_event(uid, "shot_link", domain_of(shot.links[0]), m.chat.type)
            try:
                await status.delete()
            except TelegramAPIError:
                pass
            await self.route(m, bot, lang, shot.links, audio=False)
            return
        found = await asyncio.to_thread(find_by_title, shot)
        if found:  # a match by title can be wrong: one tap to confirm, nothing is spent before it
            self.db.log_event(uid, "shot_title", shot.platform, m.chat.type)
            yes = InlineKeyboardButton(text=t(lang, "btn_shot_yes"), callback_data=f"s:{self.remember(found[0])}")
            await self.tell(status, m, t(lang, "shot_found", title=found[1]), kb([yes]))
            return
        self.db.log_event(uid, "shot_none", shot.platform, m.chat.type)
        await self.tell(status, m, t(lang, "shot_none", app=NAMES.get(shot.platform, "…")))

    async def cb_shot(self, c: CallbackQuery, bot: Bot) -> None:
        url = self.recall(c.data.split(":", 1)[1])
        self.ensure(c.from_user)
        if not url or not isinstance(c.message, Message):
            await c.answer(t(self.lang(c.from_user.id), "no_link"), show_alert=True)
            return
        await c.answer()
        await self.submit(c.message, bot, c.from_user, [(url, False)])

    # ---- the page asks to connect this Telegram account ---------------
    async def ask_connect(self, m: Message, lang: str, token: str) -> None:
        code = self.web.connect_code(token) if self.web and m.chat.type == "private" else None
        if not code:
            await m.answer(t(lang, "web_expired"))
            return
        await m.answer(t(lang, "web_connect", code=code), reply_markup=kb(
            [InlineKeyboardButton(text=t(lang, "btn_connect_yes"), callback_data=f"wc:{token}", style="success")],
            [InlineKeyboardButton(text=t(lang, "btn_connect_no"), callback_data=f"wn:{token}")]))

    async def cb_connect(self, c: CallbackQuery, bot: Bot) -> None:
        self.ensure(c.from_user)
        lang = self.lang(c.from_user.id)
        action, token = c.data.split(":", 1)
        buying = bool(self.web) and self.web.wants_to_buy(token)
        done = bool(self.web) and self.web.finish_connect(token, c.from_user.id if action == "wc" else None)
        if not done:  # too late or a second tap: do not write over "Connected"
            await c.answer(t(lang, "web_expired"), show_alert=True)
            return
        key = "web_connected" if action == "wc" else "web_refused"
        await c.answer()
        if isinstance(c.message, Message):
            await self.tell(c.message, c.message, t(lang, key), self.disconnect_kb(lang) if action == "wc" else None)
            if buying and action == "wc":  # came from "Buy" on the page: the plans are the next step
                await self.show_shop(c.message, bot, c.from_user)

    @staticmethod
    def disconnect_kb(lang: str) -> InlineKeyboardMarkup:
        return kb([InlineKeyboardButton(text=t(lang, "btn_disconnect"), callback_data="wx")])

    async def cb_disconnect(self, c: CallbackQuery) -> None:
        """Works without the browser itself: a lost phone, somebody else's computer."""
        self.ensure(c.from_user)
        self.db.web_logout_all(c.from_user.id)
        await c.answer("✅ " + t(self.lang(c.from_user.id), "btn_disconnect"), show_alert=True)
        if isinstance(c.message, Message):
            try:
                await c.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass

    async def cmd_mp3(self, m: Message, bot: Bot) -> None:
        if not self.s.enable_audio:
            return
        user, _ = self.ensure(m.from_user, m.chat.type)
        await self.route(m, bot, user["language"], self.pick_urls(m, await bot.me()), audio=True)

    async def route(self, m: Message, bot: Bot, lang: str, urls: list, audio: bool) -> None:
        if not urls:
            await m.reply(t(lang, "no_link"))
            return
        # DNS and redirect checks run in threads: they must not block the event loop
        checked = await asyncio.gather(*(asyncio.to_thread(resolve_url, url) for url in urls[:LINKS_PER_MESSAGE]),
                                       return_exceptions=True)
        for result in checked:
            if isinstance(result, BaseException) and not isinstance(result, ValueError):
                raise result
        jobs = [(url, audio) for url in dict.fromkeys(r for r in checked if isinstance(r, str))]
        if not jobs:
            await m.reply(t(lang, "bad_url"))
            return
        await self.submit(m, bot, m.from_user, jobs)

    async def cb_audio(self, c: CallbackQuery, bot: Bot) -> None:
        url = self.recall(c.data.split(":", 1)[1]) if self.s.enable_audio else None
        self.ensure(c.from_user)
        if not url or not isinstance(c.message, Message):
            await c.answer(t(self.lang(c.from_user.id), "link_expired"), show_alert=True)
            return
        await c.answer()
        await self.submit(c.message, bot, c.from_user, [(url, True)])

    # ---- menu --------------------------------------------------------
    async def cmd_start(self, m: Message, command: CommandObject, bot: Bot) -> None:
        arg = (command.args or "").strip()
        user, created = self.ensure(m.from_user, m.chat.type, start_source(arg))
        if arg.startswith("ref_") and created:
            try:
                referrer = int(arg[4:])
            except ValueError:
                referrer = 0
            if referrer and self.db.add_referral(m.from_user.id, referrer):
                self.db.log_event(m.from_user.id, "referral_join")
        if arg.startswith("c_"):
            await self.ask_connect(m, user["language"], arg[2:])
            return
        if arg in ("terms", "privacy", "support"):  # links at the bottom of the page
            await {"terms": self.cmd_terms, "privacy": self.cmd_privacy, "support": self.cmd_paysupport}[arg](m)
            return
        if arg in ("pro", "pro_web"):
            await self.show_shop(m, bot, m.from_user)
            return
        # l_: a link of any length kept by our own page; u_: a short link packed into the parameter itself
        link, audio = link_from_start(arg), False
        if arg.startswith("l_"):
            kept = self.recall(arg[2:])
            if not isinstance(kept, tuple):  # 6 hours passed or the bot was restarted
                await m.answer(t(user["language"], "no_link"))
                return
            link, audio = kept
        if link:  # opened from the SaveBox page or a "Share to SaveBox" button: the link is already here
            self.db.log_event(m.from_user.id, "web_open", domain_of(link), m.chat.type)
            await self.route(m, bot, user["language"], [link], audio=audio)
            return
        markup = self.menu_kb(user["language"]) if m.chat.type == "private" else None
        await self.greet(m, t(user["language"], "welcome", free=self.s.free_downloads_per_day), markup)

    async def greet(self, m: Message, text: str, markup) -> None:
        """/start in a private chat has Boxy's picture. No picture (switch, Telegram error) = the same text without it."""
        if self.s.welcome_picture and m.chat.type == "private":
            try:
                sent = await m.answer_photo(self.welcome_photo or FSInputFile(PICTURES / "welcome.jpg"), caption=text,
                                            reply_markup=markup)
                if sent.photo:
                    self.welcome_photo = sent.photo[-1].file_id  # uploaded once, then sent by its id
                return
            except (TelegramAPIError, OSError) as e:
                self.welcome_photo = None
                log.warning("welcome picture not sent: %s", e)
        await m.answer(text, reply_markup=markup)

    def status_text(self, lang: str, user_id: int) -> str:
        u = self.db.usage(user_id, self.s.free_downloads_per_day)
        if u["pro"]:
            return t(lang, "status_pro", date=u["pro_until"].date().isoformat(), bonus=u["bonus"])
        return t(lang, "status_free", left=u["left"], free=self.s.free_downloads_per_day, bonus=u["bonus"])

    def shop_text(self, lang: str) -> str:
        """Only benefits PRO really has with the current settings: no "bigger files" line when the limit is equal."""
        lines = []
        for line in t(lang, "shop").split("\n"):
            if "{mb}" in line and self.s.pro_max_mb <= self.s.free_max_mb:
                continue
            lines.append(line)
            if "{height}" in line and self.s.queue_pro > self.s.queue_free:
                lines.append(t(lang, "shop_batch"))
        if self.page_on and self.s.web_pro_max_mb > self.s.pro_max_mb:
            at = next((i for i, line in enumerate(lines) if "{height}" in line), 0) + 1
            lines.insert(at, t(lang, "shop_web", pro_mb=self.s.web_pro_max_mb))
        return "\n".join(lines).format(height=self.s.pro_max_height, mb=self.s.pro_max_mb,
                                       pack=self.s.pack_downloads, batch=self.s.queue_pro)

    async def show_shop(self, m: Message, bot: Bot, user) -> None:
        self.ensure(user, m.chat.type)
        lang, private = self.lang(user.id), m.chat.type == "private"
        self.db.log_event(user.id, "pro_view", chat=m.chat.type)
        text = self.shop_text(lang)
        month = self.s.products.get("month")
        if month and month.recurring:
            text += "\n\n" + t(lang, "sub_note")
        if private:
            text += "\n\n" + self.status_text(lang, user.id)
        await m.answer(text, reply_markup=await self.shop_kb(bot, lang, user.id, private))

    async def cmd_pro(self, m: Message, bot: Bot) -> None:
        await self.show_shop(m, bot, m.from_user)

    async def show_referral(self, m: Message, bot: Bot, user) -> None:
        self.ensure(user, m.chat.type)
        me = await bot.me()
        await m.answer(t(self.lang(user.id), "referral", link=self.ref_link(me.username or "", user.id),
                         bonus=self.s.referral_bonus_downloads, cap=self.s.referral_reward_cap))

    async def cmd_referral(self, m: Message, bot: Bot) -> None:
        await self.show_referral(m, bot, m.from_user)

    async def show_languages(self, m: Message, user) -> None:
        self.ensure(user, m.chat.type)
        items = list(SUPPORTED.items())
        rows = [[InlineKeyboardButton(text=n, callback_data=f"lang:{c}") for c, n in items[i:i + 2]]
                for i in range(0, len(items), 2)]
        await m.answer(t(self.lang(user.id), "language"), reply_markup=kb(*rows))

    async def cmd_language(self, m: Message) -> None:
        await self.show_languages(m, m.from_user)

    async def cb_menu(self, c: CallbackQuery, bot: Bot) -> None:
        await c.answer()
        if not isinstance(c.message, Message):
            return
        action = c.data.split(":", 1)[1]
        if action == "pro":
            await self.show_shop(c.message, bot, c.from_user)
        elif action == "ref":
            await self.show_referral(c.message, bot, c.from_user)
        elif action == "lang":
            await self.show_languages(c.message, c.from_user)

    async def cb_language(self, c: CallbackQuery) -> None:
        code = c.data.split(":", 1)[1]
        if code in SUPPORTED and isinstance(c.message, Message):
            self.db.ensure_user(c.from_user.id, code)
            self.db.set_language(c.from_user.id, code)
            await self.tell(c.message, c.message, t(code, "settings", name=SUPPORTED[code]))
        await c.answer()

    async def cmd_me(self, m: Message, bot: Bot) -> None:
        user, _ = self.ensure(m.from_user, m.chat.type)
        lang = user["language"]
        markup = self.menu_kb(lang) if m.chat.type == "private" else None
        if markup and self.db.web_browsers(m.from_user.id):
            markup.inline_keyboard.extend(self.disconnect_kb(lang).inline_keyboard)
        await m.answer(self.status_text(lang, m.from_user.id), reply_markup=markup)

    async def cmd_help(self, m: Message) -> None:
        user, _ = self.ensure(m.from_user, m.chat.type)
        await m.answer(t(user["language"], "help"))

    async def cmd_paysupport(self, m: Message) -> None:  # required by Telegram for bots that take payments
        user, _ = self.ensure(m.from_user, m.chat.type)
        contact = self.s.support_contact or "the bot owner"
        await m.answer(t(user["language"], "paysupport", contact=contact, uid=m.from_user.id))

    async def cmd_privacy(self, m: Message) -> None:
        user, _ = self.ensure(m.from_user, m.chat.type)
        lang, parts = user["language"], ["privacy"]
        # only what is really switched on: each of these sends or keeps something more
        parts += ["privacy_ai"] * bool(self.s.anthropic_api_key) + ["privacy_ads"] * bool(self.s.adsgram_block)
        parts += ["privacy_web"] * self.page_on
        parts += ["privacy_banner"] * bool(self.web and self.web.banner)
        await m.answer("\n\n".join(t(lang, p, days=self.s.cache_days, minutes=self.s.web_file_minutes) for p in parts))

    async def cmd_terms(self, m: Message) -> None:  # required by Telegram's payments checklist
        user, _ = self.ensure(m.from_user, m.chat.type)
        await m.answer(t(user["language"], "terms"))

    # ---- payments ----------------------------------------------------
    async def cb_buy(self, c: CallbackQuery, bot: Bot) -> None:
        uid = c.from_user.id
        self.ensure(c.from_user)
        product = self.s.products.get(c.data.split(":", 1)[1])
        if product is None:
            await c.answer()
            return
        lang = self.lang(uid)
        label = self.product_label(lang, product)
        try:
            await bot.send_invoice(
                chat_id=uid,
                title="SaveBox PRO" if product.days else f"SaveBox +{product.credits}",
                description=label,
                payload=f"buy:{product.id}",
                currency="XTR",
                prices=[LabeledPrice(label=label[:32], amount=product.stars)],
            )
        except TelegramForbiddenError:
            await c.answer()
            return
        self.db.log_event(uid, "invoice", product.id)
        await c.answer()

    def product_of(self, payload: str):
        """payload: buy:<product> or buy:<product>:<the only account that may pay>"""
        parts = (payload or "").split(":")
        return self.s.products.get(parts[1]) if parts[0] == "buy" and len(parts) in (2, 3) else None

    def second_subscription(self, uid: int, product) -> bool:
        """Telegram would charge twice a month. Near the end of the paid month it may be the renewal itself: let it pass."""
        usage = self.db.usage(uid, 0)
        end = usage["sub_until"] or usage["pro_until"]
        return product.recurring and usage["auto_renew"] and end > now() + SUB_EARLY

    async def pre_checkout(self, q: PreCheckoutQuery) -> None:
        product = self.product_of(q.invoice_payload)
        ok = bool(product) and q.currency == "XTR" and q.total_amount == product.stars
        lang = self.lang(q.from_user.id)
        if ok and q.invoice_payload.count(":") == 2 and q.invoice_payload.split(":")[2] != str(q.from_user.id):
            await q.answer(ok=False, error_message=t(lang, "pay_other"))
            return
        if ok and self.second_subscription(q.from_user.id, product):
            await q.answer(ok=False, error_message=t(lang, "pay_active"))
            return
        await q.answer(ok=ok, error_message=None if ok else "This offer has changed. Open /pro again.")

    @staticmethod
    async def celebrate(m: Message, text: str) -> None:
        try:
            await m.answer(text, message_effect_id=CONFETTI)
        except TelegramBadRequest:  # the effect is decoration: never lose the confirmation because of it
            await m.answer(text)

    async def paid(self, m: Message, bot: Bot) -> None:
        p = m.successful_payment
        uid = m.from_user.id
        product = self.product_of(p.invoice_payload) if p else None
        if not p or p.currency != "XTR" or product is None:
            log.error("unexpected payment charge=%s user=%s", getattr(p, "telegram_payment_charge_id", "?"), uid)
            return
        self.ensure(m.from_user)
        expires = (datetime.fromtimestamp(p.subscription_expiration_date, timezone.utc)
                   if p.subscription_expiration_date else None)
        result = self.db.apply_payment(uid, p.telegram_payment_charge_id, p.total_amount, product, expires)
        if result is None:  # duplicate delivery of the same charge
            return
        renewal = bool(p.is_recurring) and not p.is_first_recurring
        self.db.log_event(uid, "renewal" if renewal else "payment", product.id)
        lang = self.lang(uid)
        if result["kind"] == "pro":
            await self.celebrate(m, t(lang, "paid_pro", date=result["until"].date().isoformat()))
        else:
            await self.celebrate(m, t(lang, "paid_pack", n=product.credits, bonus=result["bonus"]))
        jobs = [] if renewal else self.take_pending(uid)
        if jobs:  # the user paid because of these links: do not make them send the links again
            self.db.log_event(uid, "resumed")
            await self.submit(m, bot, m.from_user, jobs, paid=True)

    # ---- admin -------------------------------------------------------
    def is_admin(self, m) -> bool:
        return bool(self.s.admin_id) and m.from_user.id == self.s.admin_id

    def admin_kb(self) -> InlineKeyboardMarkup:
        b = InlineKeyboardButton
        return kb(
            [b(text="📊 Today", callback_data="adm:stats:1"), b(text="📊 7 days", callback_data="adm:stats:7"),
             b(text="📊 30 days", callback_data="adm:stats:30")],
            [b(text="📢 Ads", callback_data="adm:ads"), b(text="📨 Push", callback_data="adm:push")],
            [b(text="❓ Commands", callback_data="adm:help")],
        )

    def admin_home(self) -> str:
        s = self.db.stats(1)
        week = self.db.stats(7)
        ev = s["events"]
        aud = self.db.push_audience(self.s.push_every_days, self.s.push_active_days)
        running = [a for a in self.db.ad_list() if a["active"] == 1]
        ads_usd = sum(n / 1000 * cpm for _, _, _, cpm, n in week["ads"])
        return (
            "SaveBox admin\n\n"
            f"Last 24 h: new users {s['users_new']}, files {ev.get('download_ok', 0) + ev.get('audio_ok', 0)}, "
            f"payments {ev.get('payment', 0)}, ad views {ev.get('ad_view', 0) + ev.get('push_sent', 0)}\n"
            f"7 days: {week['stars']}⭐ ≈ ${week['stars'] * USD_PER_STAR:.2f} + ads ≈ ${ads_usd:.2f}\n"
            f"PRO now: {week['pro_active']} (subscriptions {week['subs_active']})\n"
            f"Running ads: {len(running)} (file {sum(a['placement'] == 'file' for a in running)}, "
            f"push {sum(a['placement'] == 'push' for a in running)})\n"
            f"Push audience: {aud['reachable']} reachable, {aud['due_now']} due now"
        )

    def admin_ads_text(self) -> tuple:
        state = {1: "▶ running", 0: "⏸ paused"}
        lines, rows = ["Ads (file = after a free file, push = weekly message)"], []
        for a in self.db.ad_list():
            limit = f"/{a['max_views']}" if a["max_views"] else ""
            lines.append(f"#{a['id']} {state.get(a['active'], '?')} · {a['placement']} · {a['lang'] or 'all'} · "
                         f"{a['sponsor'] or '-'} · views {a['views']}{limit} · CPM ${a['cpm_usd']:g} "
                         f"≈ ${a['views'] / 1000 * a['cpm_usd']:.2f}")
            toggle = ("⏸", "off") if a["active"] == 1 else ("▶", "on")
            rows.append([
                InlineKeyboardButton(text=f"#{a['id']} {toggle[0]}", callback_data=f"adm:ad:{a['id']}:{toggle[1]}"),
                InlineKeyboardButton(text=f"#{a['id']} 👁", callback_data=f"adm:ad:{a['id']}:view"),
                InlineKeyboardButton(text=f"#{a['id']} 🗄", callback_data=f"adm:ad:{a['id']}:del"),
            ])
        if len(lines) == 1:
            lines.append("No ads yet.")
        lines.append("\nNew ad: write the ad text (or a photo with a caption), then reply to it with\n"
                     '/ad_new file lang=ru max=10000 cpm=2 url=https://example.com button="Open" sponsor="Acme"\n'
                     "placement: file | push; lang: all or " + ", ".join(SUPPORTED) + "; max 0 = no limit.\n"
                     "🗄 archives the ad (its revenue stays in /stats).")
        rows.append([InlineKeyboardButton(text="⬅ Back", callback_data="adm:home")])
        return "\n".join(lines), kb(*rows)

    def admin_push_text(self) -> str:
        a = self.db.push_audience(self.s.push_every_days, self.s.push_active_days)
        week = self.db.stats(7)["events"]
        start, end = self.s.push_hours
        return (
            f"Push: {'on' if self.s.push_enabled else 'OFF (PUSH_ENABLED=0)'}; window {start}:00–{end}:00 UTC "
            f"({'open' if self.push_window_open() else 'closed'}); every {self.s.push_every_days} days per user; "
            f"{self.s.push_rate} msg/s\n"
            f"Free users active in {self.s.push_active_days} days: {a['free_active']}\n"
            f"Reachable: {a['reachable']}; due now: {a['due_now']}\n"
            f"Opted out: {a['ads_off']}; blocked the bot: {a['blocked']}\n"
            f"7 days: sent {week.get('push_sent', 0)}, opt-outs {week.get('push_off', 0)}, "
            f"blocks {week.get('push_blocked', 0)}\n"
            f"Running push ads: {len(self.db.ads_running('push'))}. Sending is automatic every "
            f"{PUSH_TICK // 60} min inside the window. 'Run now' ignores the window, not the caps."
        )

    async def cmd_admin(self, m: Message) -> None:
        if not self.is_admin(m):
            return
        await m.answer(self.admin_home(), reply_markup=self.admin_kb())

    async def cb_admin(self, c: CallbackQuery, bot: Bot) -> None:
        if not self.is_admin(c) or not isinstance(c.message, Message):
            await c.answer()
            return
        parts = c.data.split(":")
        back = kb([InlineKeyboardButton(text="⬅ Back", callback_data="adm:home")])
        text, markup, note = None, back, None
        if parts[1] == "home":
            text, markup = self.admin_home(), self.admin_kb()
        elif parts[1] == "stats":
            days = int(parts[2]) if parts[2].isdigit() else 7
            text = format_stats(self.db.stats(days), self.s.server_cost_usd_month)
        elif parts[1] == "ads":
            text, markup = self.admin_ads_text()
        elif parts[1] == "push" and len(parts) == 2:
            text = self.admin_push_text()
            markup = kb([InlineKeyboardButton(text="▶ Run now", callback_data="adm:push:run")],
                        [InlineKeyboardButton(text="⬅ Back", callback_data="adm:home")])
        elif parts[1] == "push":
            await c.answer("Sending… you'll get a report.")
            sent = await self.push_once(bot, force=True)
            await c.message.answer(f"Push round done: {sent} sent.")
            return
        elif parts[1] == "help":
            text = ("Admin commands\n/admin — this panel\n/stats [days] — full report\n"
                    "/ad_new … — new ad (reply to the ad text; see 📢 Ads)\n/user <id> — user card\n"
                    "/brand — set the bot picture and publish the stickers\n/grant <id> <days> — gift PRO\n/refund <charge_id> — refund Stars")
        elif parts[1] == "ad" and len(parts) == 4 and parts[2].isdigit():
            ad_id, action = int(parts[2]), parts[3]
            ad = self.db.ad_get(ad_id)
            if ad is None:
                note = "Not found"
            elif action == "view":
                await self.send_ad(bot, c.from_user.id, ad, ad["lang"] or "en", push=ad["placement"] == "push")
                note = "Preview sent"
            else:
                self.db.ad_set_active(ad_id, {"on": 1, "off": 0, "del": -1}.get(action, ad["active"]))
                text, markup = self.admin_ads_text()
        await c.answer(note)
        if text:
            try:
                await c.message.edit_text(text, reply_markup=markup)
            except TelegramBadRequest:  # "message is not modified"
                pass

    @staticmethod
    def parse_ad_args(args: str) -> dict:
        """'file lang=ru max=100 cpm=2 url=https://x button="Open" sponsor="Acme"' -> fields. Raises ValueError."""
        words = shlex.split(args or "")
        if not words or words[0] not in AD_PLACEMENTS:
            raise ValueError("placement must be file or push")
        out = {"placement": words[0]}
        for word in words[1:]:
            key, sep, value = word.partition("=")
            if not sep:
                raise ValueError(f"expected key=value, got {word!r}")
            if key == "lang":
                value = "" if value in ("", "all") else value
                if value and value not in SUPPORTED:
                    raise ValueError(f"unknown language {value!r}")
                out["lang"] = value
            elif key == "max":
                out["max_views"] = max(0, int(value))
            elif key == "cpm":
                out["cpm_usd"] = max(0.0, float(value))
            elif key == "url":
                if not value.startswith(("https://", "http://", "tg://")):
                    raise ValueError("url must start with https://, http:// or tg://")
                out["url"] = value
            elif key == "button":
                out["button"] = value[:40]
            elif key == "sponsor":
                out["sponsor"] = value[:64]
            else:
                raise ValueError(f"unknown option {key!r}")
        return out

    async def cmd_brand(self, m: Message, bot: Bot) -> None:
        """Sets Boxy as the bot's picture and publishes the sticker pack. Only by the owner's command: a picture
        chosen in BotFather is never replaced silently."""
        if not self.is_admin(m):
            return
        lines = []
        try:
            await bot.set_my_profile_photo(InputProfilePhotoStatic(photo=FSInputFile(PICTURES / "avatar.jpg")))
            lines.append("✅ Bot picture is set")
        except TelegramAPIError as e:
            lines.append(f"⚠ Bot picture: {e.message}")
        name = f"boxy_by_{(await bot.me()).username}"  # Telegram requires the "_by_<bot>" ending
        try:
            try:
                await bot.get_sticker_set(name)
            except TelegramBadRequest:  # no such pack yet
                await bot.create_new_sticker_set(m.from_user.id, name, "Boxy · SaveBox", [
                    InputSticker(sticker=FSInputFile(PICTURES / "stickers" / f"{file}.png"), format="static", emoji_list=[emoji])
                    for file, emoji in STICKERS.items()])
            lines.append(f"✅ Stickers: https://t.me/addstickers/{name}")
        except TelegramAPIError as e:
            lines.append(f"⚠ Stickers: {e.message}")
        await m.answer("\n".join(lines))

    async def cmd_ad_new(self, m: Message, command: CommandObject, bot: Bot) -> None:
        if not self.is_admin(m):
            return
        src = m.reply_to_message
        usage = ('Reply to the ad text (or a photo with a caption) with:\n'
                 '/ad_new file lang=ru max=10000 cpm=2 url=https://example.com button="Open" sponsor="Acme"')
        if src is None:
            await m.answer(usage)
            return
        try:
            fields = self.parse_ad_args(command.args)
        except ValueError as e:
            await m.answer(f"{e}\n\n{usage}")
            return
        fields["text"] = (src.html_text or "").strip()
        fields["photo"] = src.photo[-1].file_id if src.photo else ""
        limit = AD_CAPTION_MAX if fields["photo"] else AD_TEXT_MAX
        if not fields["text"] and not fields["photo"]:
            await m.answer("The replied message has no text or photo.")
            return
        if len(fields["text"]) > limit:
            await m.answer(f"Ad text is too long: {len(fields['text'])} > {limit} characters.")
            return
        ad_id = self.db.ad_create(**fields)
        ad = self.db.ad_get(ad_id)
        try:  # Telegram validates the HTML and the button here, before any user sees it
            await self.send_ad(bot, m.chat.id, ad, ad["lang"] or "en", push=ad["placement"] == "push")
        except TelegramBadRequest as e:
            self.db.ad_set_active(ad_id, -1)
            await m.answer(f"Telegram rejected the ad, nothing was saved: {e}")
            return
        await m.answer(
            f"Ad #{ad_id} saved and PAUSED. Above is exactly what users will see. Activate it:",
            reply_markup=kb([InlineKeyboardButton(text="▶ Activate", callback_data=f"adm:ad:{ad_id}:on"),
                             InlineKeyboardButton(text="🗄 Archive", callback_data=f"adm:ad:{ad_id}:del")]))

    async def cmd_user(self, m: Message, command: CommandObject) -> None:
        if not self.is_admin(m):
            return
        try:
            card = self.db.user_card(int((command.args or "").strip()))
        except ValueError:
            card = None
        if card is None:
            await m.answer("Usage: /user <telegram_id>. The user must have started the bot.")
            return
        u = card["user"]
        u_pro = self.db.usage(u["user_id"], self.s.free_downloads_per_day)
        pays = "\n".join(
            f"  {p['paid_at'][:10]} {p['product'] or '?'} {p['stars']}⭐ {p['charge_id']}"
            + (" (refunded)" if p["refunded_at"] else "") for p in card["payments"]) or "  -"
        await m.answer(
            f"User {u['user_id']} · {u['language']} · since {u['created_at'][:10]} · "
            f"last seen {(card['last_seen'] or '-')[:16]}\n"
            f"Plan: {'PRO until ' + u_pro['pro_until'].date().isoformat() if u_pro['pro_until'] else 'Free'}"
            f"{' (subscription)' if u_pro['auto_renew'] else ''}\n"
            f"Files: {u['total_downloads']} total, left today {u_pro['left']}, extra {u['bonus_credits']}\n"
            f"Referred by: {u['referred_by'] or '-'}; promo pushes: {'off' if u['ads_off'] else 'on'}; "
            f"blocked bot: {'yes' if u['blocked'] else 'no'}\n"
            f"Payments (refund: /refund <charge_id>):\n{pays}"
        )

    async def cmd_stats(self, m: Message, command: CommandObject) -> None:
        if not self.is_admin(m):
            return
        try:
            days = min(365, max(1, int(command.args or 7)))
        except ValueError:
            days = 7
        await m.answer(format_stats(self.db.stats(days), self.s.server_cost_usd_month))

    async def cmd_refund(self, m: Message, command: CommandObject, bot: Bot) -> None:
        if not self.is_admin(m):
            return
        charge = (command.args or "").strip()
        pay = self.db.get_payment(charge) if charge else None
        if pay is None:
            await m.answer("Usage: /refund <telegram_payment_charge_id>. Payment not found.")
            return
        if pay["refunded_at"]:
            await m.answer("Already refunded.")
            return
        try:
            await bot.refund_star_payment(user_id=pay["user_id"], telegram_payment_charge_id=charge)
            if pay["recurring"]:
                try:
                    await bot.edit_user_star_subscription(
                        user_id=pay["user_id"], telegram_payment_charge_id=charge, is_canceled=True)
                except TelegramAPIError as e:
                    log.warning("could not cancel subscription: %s", e)
        except TelegramAPIError as e:
            await m.answer(f"Telegram refused the refund: {e}")
            return
        self.db.mark_refunded(charge)
        self.db.log_event(pay["user_id"], "refund", pay["product"])
        try:
            await bot.send_message(pay["user_id"], t(self.lang(pay["user_id"]), "refunded"))
        except TelegramAPIError:
            pass
        await m.answer(f"Refunded {pay['stars']} Stars to {pay['user_id']} ({pay['product']}).")

    async def cmd_grant(self, m: Message, command: CommandObject, bot: Bot) -> None:
        if not self.is_admin(m):
            return
        try:
            user_id, days = (int(x) for x in (command.args or "").split())
            until = self.db.grant_pro(user_id, days) if 0 < days <= 3660 else None
        except ValueError:
            until = None
        if until is None:
            await m.answer("Usage: /grant <user_id> <days>. The user must have started the bot.")
            return
        self.db.log_event(user_id, "grant")
        try:
            await bot.send_message(user_id, t(self.lang(user_id), "paid_pro", date=until.date().isoformat()))
        except TelegramAPIError:
            pass
        await m.answer(f"PRO for {user_id} until {until.date().isoformat()}.")

    # ---- background --------------------------------------------------
    async def remind_expiring(self, bot: Bot) -> int:
        """Renewal reminder for one-time passes, once per expiry date."""
        sent = 0
        for row in self.db.expiring(self.s.remind_days_before):
            uid, lang = row["user_id"], row["language"]
            self.db.mark_reminded(uid, row["pro_until"])
            try:
                await bot.send_message(uid, t(lang, "expiring", date=row["pro_until"][:10]),
                                       reply_markup=await self.shop_kb(bot, lang, uid, True))
                self.db.log_event(uid, "renew_reminder")
                sent += 1
            except TelegramAPIError:
                pass
        return sent

    async def maintenance(self, bot: Bot) -> None:
        while True:
            try:
                if self.s.remind_days_before > 0:
                    await self.remind_expiring(bot)
                self.db.prune(self.s.cache_days, self.s.events_days)
            except Exception:
                log.exception("maintenance failed")
            await asyncio.sleep(3600)


def format_stats(s: dict, server_cost_usd_month: float = 0.0) -> str:
    ev = s["events"]
    ok = ev.get("download_ok", 0) + ev.get("audio_ok", 0)
    big = ev.get("download_too_large", 0)
    unsupported, private = ev.get("download_unsupported", 0), ev.get("download_private", 0)
    fail = ev.get("download_fail", 0) + unsupported + private
    ads = s.get("ads", [])
    ads_usd = sum(n / 1000 * cpm for _, _, _, cpm, n in ads)
    revenue = s["stars"] * USD_PER_STAR + ads_usd
    cost = server_cost_usd_month * s["days"] / 30
    if cost > 0:
        fresh = max(1, ok - ev.get("cache_hit", 0))
        margin = f"{100 * (revenue - cost) / revenue:.0f}%" if revenue > 0 else "n/a (no revenue)"
        money = f"Cost: ${cost:.2f} server = ${cost / fresh:.4f} per downloaded file; gross margin {margin}\n"
    else:
        money = "Cost: set SERVER_COST_USD_MONTH to see cost per file and margin\n"
    speed = f"{s['median_s']} s median, {s['p90_s']} s p90" if s["median_s"] is not None else "n/a"
    pct = lambda a, b: f"{100 * a / b:.0f}%" if b else "n/a"  # noqa: E731
    names = lambda items: ", ".join(f"{d} ({n})" for d, n in items) or "-"  # noqa: E731
    sales = ", ".join(f"{p or '?'} ×{n} = {stars}⭐" for p, n, stars in s["sales"]) or "-"
    ad_line = (", ".join(f"#{i} {sp or '-'} {pl} {n} views ≈ ${n / 1000 * cpm:.2f}" for i, sp, pl, cpm, n in ads)
               + f"; total ≈ ${ads_usd:.2f}") if ads else "no views"
    return (
        f"SaveBox, last {s['days']} days\n"
        f"Users: total {s['users_total']}, new {s['users_new']} "
        f"(got a file: {s['activated']} = {pct(s['activated'], s['users_new'])}), active {s['active']}, DAU {s['dau']}\n"
        f"Files: {ok} (audio {ev.get('audio_ok', 0)}), failed {fail} "
        f"(unsupported {unsupported}, private {private}), too large {big}; "
        f"success {pct(ok, ok + fail + big)}; from cache {pct(ev.get('cache_hit', 0), ok)}\n"
        f"Time to file: {speed}\n"
        f"Repeat users (2+ days): {s['repeat_users']} = {pct(s['repeat_users'], s['active'])} of active\n"
        f"Group files: {s['group_downloads']} = {pct(s['group_downloads'], ok)}\n"
        f"Limit: {ev.get('limit_hit', 0)} hits, {s['limit_users']} users = {pct(s['limit_users'], s['active'])} of active; "
        f"queued {ev.get('queued', 0)}\n"
        f"Funnel: shop views {ev.get('pro_view', 0)} → invoices {ev.get('invoice', 0)} → "
        f"payments {ev.get('payment', 0)} (+{ev.get('renewal', 0)} renewals)\n"
        f"Revenue: {s['stars']}⭐ ≈ ${s['stars'] * USD_PER_STAR:.2f}, payers {s['payers']} "
        f"({pct(s['payers'], s['active'])} of active), after limit/queue {s['payers_after_friction']}, "
        f"refunds {s['refunds']}\n"
        f"Sales: {sales}\n"
        f"Ads: {ad_line}\n"
        f"Ad network: {ev.get('net_ad_view', 0)} views (revenue: see the AdsGram cabinet)\n"
        f"Page: files {s['web_files']} (without Telegram {s['web_guest_files']}), browsers connected "
        f"{ev.get('web_connect', 0)}, invoices {ev.get('web_invoice', 0)}, network ads {ev.get('web_net_ad', 0)}\n"
        f"Screenshots: {ev.get('shot', 0)} read, link {ev.get('shot_link', 0)}, by title {ev.get('shot_title', 0)}, "
        f"nothing {ev.get('shot_none', 0)}, errors {ev.get('shot_fail', 0)}\n"
        f"Upsell offers to frequent users: {ev.get('upsell_shown', 0)}; promo opt-outs {ev.get('push_off', 0)}, "
        f"blocks after push {ev.get('push_blocked', 0)}\n"
        f"{money}"
        f"PRO now: {s['pro_active']} (subscriptions {s['subs_active']}); "
        f"reminders sent {ev.get('renew_reminder', 0)}\n"
        f"New users from: {', '.join(f'{d} {n} ({stars}⭐)' for d, n, stars in s.get('sources', [])) or '-'}\n"
        f"Links resumed after payment: {ev.get('resumed', 0)}; opened from the web page: {ev.get('web_open', 0)}\n"
        f"Referrals: joined {s['ref_joined']}, rewarded {s['ref_rewarded']}\n"
        f"Top sites: {names(s['top_ok'])}\n"
        f"Top failing: {names(s['top_fail'])}\n"
        f"Languages: {', '.join(f'{c} {n}' for c, n in s['languages']) or '-'}"
    )


def build_dispatcher(app: App) -> Dispatcher:
    dp = Dispatcher()
    dp.message.filter(F.from_user)
    dp.message.register(app.cmd_start, CommandStart())
    dp.message.register(app.cmd_help, Command("help"))
    dp.message.register(app.cmd_pro, Command("pro", "buy"))
    dp.message.register(app.cmd_me, Command("me"))
    dp.message.register(app.cmd_mp3, Command("mp3"))
    dp.message.register(app.cmd_referral, Command("referral"))
    dp.message.register(app.cmd_language, Command("language"))
    dp.message.register(app.cmd_paysupport, Command("paysupport", "support"))
    dp.message.register(app.cmd_privacy, Command("privacy"))
    dp.message.register(app.cmd_terms, Command("terms"))
    dp.message.register(app.cmd_stats, Command("stats"))
    dp.message.register(app.cmd_refund, Command("refund"))
    dp.message.register(app.cmd_grant, Command("grant"))
    dp.message.register(app.cmd_admin, Command("admin"))
    dp.message.register(app.cmd_brand, Command("brand"))
    dp.message.register(app.cmd_ad_new, Command("ad_new"))
    dp.message.register(app.cmd_user, Command("user"))
    dp.message.register(app.paid, F.successful_payment)
    dp.callback_query.register(app.cb_language, F.data.startswith("lang:"))
    dp.callback_query.register(app.cb_buy, F.data.startswith("buy:"))
    dp.callback_query.register(app.cb_menu, F.data.startswith("m:"))
    dp.callback_query.register(app.cb_audio, F.data.startswith("a:"))
    dp.callback_query.register(app.cb_shot, F.data.startswith("s:"))
    dp.callback_query.register(app.cb_disconnect, F.data == "wx")
    dp.callback_query.register(app.cb_connect, F.data.startswith("wc:") | F.data.startswith("wn:"))
    dp.callback_query.register(app.cb_admin, F.data.startswith("adm:"))
    dp.callback_query.register(app.cb_unsub, F.data == "unsub")
    dp.pre_checkout_query.register(app.pre_checkout)
    dp.message.register(app.handle_link, F.text | F.caption)
    dp.message.register(app.handle_link, F.photo | F.video | F.document | F.audio | F.voice | F.sticker)  # a hint
    if app.s.guest_mode:
        if app.s.guest_staging_chat_id:
            dp.guest_message.register(app.on_guest)
        else:
            log.error("GUEST_MODE_ENABLED=1 needs GUEST_STAGING_CHAT_ID; guest mode stays off")
    return dp


def start_source(arg: str) -> str:
    """Where a new user came from, by the start parameter. Use t.me/<bot>?start=src_<name> in ads and posts."""
    if arg.startswith("src_"):
        return re.sub(r"[^a-z0-9_-]", "", arg[4:].lower())[:20] or "other"
    for prefix, name in (("u_", "web"), ("l_", "web"), ("c_", "web"), ("pro_web", "web"), ("ref_", "referral"), ("_tgr_", "affiliate"), ("pro", "group")):
        if arg.startswith(prefix):
            return name
    return "direct" if not arg else "other"


def commands(lang: str) -> list:
    return [
        BotCommand(command="pro", description=t(lang, "c_pro")),
        BotCommand(command="me", description=t(lang, "c_me")),
        BotCommand(command="referral", description=t(lang, "c_referral")),
        BotCommand(command="language", description=t(lang, "c_language")),
        BotCommand(command="help", description=t(lang, "c_help")),
    ]


async def publish_profile(bot: Bot) -> None:
    """Command menu and the texts people see BEFORE pressing Start, in every language. Runs in the background:
    a Telegram limit here must never stop or delay the bot."""
    for code in SUPPORTED:
        lang = {} if code == "en" else {"language_code": code}  # no code = default for all other languages
        try:
            await bot.set_my_commands(commands(code), **lang)
            await bot.set_my_description(t(code, "about"), **lang)
            await bot.set_my_short_description(t(code, "short_about"), **lang)
        except TelegramRetryAfter as e:
            log.warning("profile texts: Telegram asks to wait %s s, the rest is sent at the next start", e.retry_after)
            return
        except TelegramAPIError as e:
            log.warning("profile texts for %s not set: %s", code, e)


async def apply_bot_settings(bot: Bot) -> bool:
    """BotFather switches kept in .env and applied at start (setMySettings, Bot API 10.5). Never stops the start."""
    if os.getenv("TG_SYNC_SETTINGS", "").strip() != "1":
        return True
    try:
        return await sync_bot_settings(bot, desired_settings(os.environ))
    except ValueError as e:  # a typo in .env
        log.error("bot settings not synced: %s", e)
        return False


def make_bot(settings: Settings) -> Bot:
    if settings.bot_api_url:  # self-hosted Bot API server: uploads up to 2000 MB
        api = TelegramAPIServer.from_base(settings.bot_api_url)
        return Bot(settings.bot_token, session=AiohttpSession(api=api, timeout=1800))
    return Bot(settings.bot_token, session=AiohttpSession(timeout=300))  # ~49 MB uploads need > 60 s


def clean_leftovers(folder: str) -> None:
    """Files of a run that was killed. The system temp folder is emptied by the container itself."""
    for path in Path(folder).glob("savebox-*") if folder else ():
        shutil.rmtree(path, ignore_errors=True)


async def start_page(app: App, bot: Bot) -> None:
    """The page is an extra: a mistake in its settings must not stop the bot."""
    page = None
    try:
        from .web import WebServer  # imported here: the bot alone does not need it
        page = WebServer(app, bot, (await bot.me()).username)
        await page.start()
        app.web = page
    except Exception:
        log.exception("the page did not start, the bot works without it; check WEB_URL, WEB_PORT and docs/ops/WEB.md")
        app.page_on = False
        if page:
            await page.stop()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    clean_leftovers(settings.tmp_dir)
    app = App(settings, DB(settings.database_path))
    bot = make_bot(settings)
    tasks = []
    try:
        await bot.delete_webhook()
        await apply_bot_settings(bot)
        tasks = [asyncio.create_task(publish_profile(bot)), asyncio.create_task(app.maintenance(bot)), asyncio.create_task(app.push_loop(bot))]
        if settings.web_server:
            await start_page(app, bot)
        await build_dispatcher(app).start_polling(bot)
    finally:
        if app.web:
            await app.web.stop()
        for task in tasks:
            task.cancel()
        await bot.session.close()
