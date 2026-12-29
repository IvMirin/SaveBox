"""The page as a downloader: the file comes to the browser, and a copy goes to Telegram when it is connected.

Runs inside the bot process on aiohttp (already a dependency of aiogram), behind an HTTPS proxy (docker-compose
profile "web"). Off unless WEB_SERVER=1.

Who may download:
  - without Telegram: the free plan, WEB_GUEST_PER_DAY files per browser and WEB_GUEST_IP_PER_DAY per address;
  - connected: exactly the plan and the quota the person has in the bot. One link = one download, whatever the
    number of places the file goes to.
A file is reachable only by its random address, only from the browser that asked for it, and only for
WEB_FILE_MINUTES minutes."""
import asyncio
import hashlib
import html
import ipaddress
import logging
import re
import secrets
import shutil
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile
from aiohttp import web
from aiohttp.web_fileresponse import CONTENT_TYPES

from scripts.build_web import build

from . import media
from .db import OK_KINDS, hours_to_reset, now
from .i18n import SUPPORTED, t
from .media import (MediaError, NeedsProError, PrivateError, TooLargeError, UnsupportedError, domain_of, find_urls,
                    redact)

log = logging.getLogger("savebox")

BIG_FILE_TIME = 3  # PRO files on the page are up to ten times bigger
PRIO_VISITOR = 2  # after PRO (0) and free users of the bot (1)
COOKIE = "sb"
CONNECT_TTL = 600
JOB_LIMIT = 500
WAITING_MAX = 20  # longer queue = tell visitors to come back instead of making them wait
CALLS_PER_MINUTE = 40  # POST requests per address
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "font-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; "
                               "frame-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# The ad network's code runs in a box of its own: no access to the page, its cookies or its address bar.
AD_HEADERS = {
    "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; "
                               "default-src https: data: blob: 'unsafe-inline' 'unsafe-eval'; frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "origin",  # networks count views by site
}
CONTENT_TYPES.add_type("font/woff2", ".woff2")  # aiohttp does not know it
MIME = {".mp4": "video/mp4", ".mp3": "audio/mpeg", ".webm": "video/webm", ".m4a": "audio/mp4"}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def file_name(title: str, suffix: str) -> str:
    """A name every system accepts."""
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', " ", title)
    return (re.sub(r"\s+", " ", name).strip(" .")[:80] or "savebox") + suffix


def plain_text(telegram_html: str) -> str:
    return html.unescape(re.sub(r"<[^>]*>", "", telegram_html or "")).strip()


@dataclass
class Job:
    id: str
    owner: str  # hash of the browser's key
    uid: int  # 0 = without Telegram
    url: str
    audio: bool
    lang: str
    copy: bool
    state: str = "wait"  # wait | work | ready | error
    done: float = 0.0
    message: str = ""  # shown when state == error
    action: str = ""  # what may help: connect | pro
    href: str = ""  # the bot with this link, made once: asking for the state must not fill the bot's memory
    room: int = 0  # bytes kept free for the file until its real size is known
    folder: str = ""
    path: Path | None = None
    name: str = ""
    size: int = 0
    sent: str = ""  # '' | sending | yes | no: the copy in Telegram
    ad: dict | None = None
    expires: float = field(default_factory=lambda: time.monotonic() + 3600)


class WebServer:
    def __init__(self, app, bot, username: str):
        if not app.s.web_url:
            raise RuntimeError("WEB_SERVER=1 needs WEB_URL=https://your-domain/")
        self.app, self.bot, self.username = app, bot, username
        self.s, self.db = app.s, app.db
        self.jobs: dict[str, Job] = {}
        self.pending: dict[str, tuple] = {}  # connect token -> (browser hash, code, expires, came to buy)
        self.day = ""
        self.used: Counter = Counter()  # today's downloads without Telegram, by browser and by address (memory only)
        self.minute = 0
        self.calls: Counter = Counter()
        self.busy: set = set()  # browsers with a running download
        self.tasks: set = set()
        self.runner = None
        self.root = tempfile.mkdtemp(prefix="savebox-web-", dir=self.s.tmp_dir or None)
        self.pages = Path(self.root) / "site"
        build(username, self.s.web_url, self.pages, api=True, shop=self.shop)
        self.banner = self.read_banner()
        self.static = {"/" + p.relative_to(self.pages).as_posix(): p for p in self.pages.rglob("*") if p.is_file()}

    def read_banner(self) -> str:
        path = Path(self.s.web_ad_file) if self.s.web_ad_file and self.s.ads_enabled else None
        code = path.read_text(encoding="utf-8").strip() if path and path.is_file() else ""
        return f'<!doctype html><meta charset="utf-8"><style>body{{margin:0;text-align:center}}</style>{code}' if code else ""

    def shop(self, lang: str) -> dict:
        """What the page says about the plans: always the real numbers and only real benefits."""
        s = self.s
        return {
            "numbers": {"free": s.free_downloads_per_day, "guest": s.web_guest_per_day, "height": s.free_max_height,
                        "from": s.ad_from},
            "ads": s.ads_enabled and s.ad_from <= s.free_downloads_per_day,
            "pro": [line[1:].strip() for line in self.app.shop_text(lang).split("\n") if line.startswith("•")],
            "youtube": {"shorts": "YouTube Shorts", "all": "YouTube"}.get(s.youtube_free, ""),
            # subscription first; it must say that it renews by itself
            "products": [(p.id, self.app.product_label(lang, p)) for p in sorted(s.products.values(), key=lambda p: bool(p.credits))],
            "note": t(lang, "sub_note") if any(p.recurring for p in s.products.values()) else "",
        }

    # ---- life --------------------------------------------------------
    def application(self) -> web.Application:
        a = web.Application(client_max_size=16 * 1024, middlewares=[self.guard])
        a.router.add_get("/api/me", self.me)
        a.router.add_post("/api/get", self.get)
        a.router.add_get("/api/job/{id}", self.job)
        a.router.add_get("/api/account", self.account)
        a.router.add_post("/api/buy", self.buy)
        a.router.add_post("/api/connect", self.connect)
        a.router.add_post("/api/logout", self.logout)
        a.router.add_post("/api/handoff", self.handoff)
        a.router.add_get("/file/{id}", self.file)
        a.router.add_get("/ad", self.ad)
        a.router.add_get("/{path:.*}", self.page)
        return a

    async def start(self) -> None:
        self.runner = web.AppRunner(self.application(), access_log=None)  # access logs would hold people's addresses
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", self.s.web_port).start()
        self.spawn(self.sweeper())
        log.info("page is on port %s for %s", self.s.web_port, self.s.web_url)

    async def stop(self) -> None:
        if self.runner:  # first no new requests, then the running downloads give their quota back
            await self.runner.cleanup()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        shutil.rmtree(self.root, ignore_errors=True)

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def sweeper(self) -> None:
        while True:
            await asyncio.sleep(20)
            self.sweep()

    def sweep(self) -> None:
        clock = time.monotonic()
        for job in [j for j in self.jobs.values() if j.expires < clock and j.state in ("ready", "error")]:
            self.jobs.pop(job.id, None)
            if job.folder:
                shutil.rmtree(job.folder, ignore_errors=True)
        for token in [k for k, v in self.pending.items() if v[2] < clock]:
            self.pending.pop(token, None)

    # ---- who is asking -----------------------------------------------
    @web.middleware
    async def guard(self, request, handler):
        try:
            if request.method == "POST":
                # a browser cannot add this header from another site, so other sites cannot act for the visitor
                if request.headers.get("X-SaveBox") != "1":
                    raise web.HTTPForbidden()
                minute = int(time.monotonic() // 60)
                if minute != self.minute:
                    self.minute, self.calls = minute, Counter()
                self.calls[self.address(request)] += 1
                if self.calls[self.address(request)] > CALLS_PER_MINUTE:
                    raise web.HTTPTooManyRequests()
            response = await handler(request)
        except web.HTTPException as e:
            response = web.Response(status=e.status, text=e.reason)
        if not response.prepared:
            response.headers.update(AD_HEADERS if request.path == "/ad" and response.status == 200 else HEADERS)
            if request.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def address(request) -> str:
        """The visitor's address as seen by our proxy (it writes the last entry itself), as a hash.
        IPv6: the whole /64, because one home has all of it."""
        raw = (request.headers.get("X-Forwarded-For") or request.remote or "").split(",")[-1].strip()
        try:
            ip = ipaddress.ip_address(raw.split("%")[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            raw = str(ipaddress.ip_network(f"{ip}/64", strict=False) if ip.version == 6 else ip)
        except ValueError:
            pass
        return digest("ip:" + raw)

    @staticmethod
    def browser(request) -> str:
        """Hash of the browser's key, '' when it has none."""
        key = request.cookies.get(COOKIE, "")
        return digest(key) if re.fullmatch(r"[\w-]{43}", key) else ""

    def user_of(self, request) -> int:
        who = self.browser(request)
        return (self.db.web_user(who) or 0) if who else 0

    def visitor_used(self, *keys) -> list:
        today = now().date().isoformat()
        if today != self.day:
            self.day, self.used = today, Counter()
        return [self.used[k] for k in keys]

    # ---- pages -------------------------------------------------------
    async def page(self, request):
        path = request.path + ("index.html" if request.path.endswith("/") else "")
        found = self.static.get(path)
        if found is None:
            raise web.HTTPNotFound()
        return web.FileResponse(found, headers={"Cache-Control": "public, max-age=300"})

    def state_of(self, uid: int, who: str, address: str) -> dict:
        if uid:
            u = self.db.usage(uid, self.s.free_downloads_per_day)
            return {"user": True, "pro": u["pro"], "left": None if u["pro"] else u["left"] + u["bonus"],
                    "until": u["pro_until"].isoformat() if u["pro_until"] else None, "renew": u["auto_renew"],
                    "paid": self.db.last_payment(uid)}
        mine, near = self.visitor_used(who, address)
        return {"user": False, "pro": False,
                "left": max(0, min(self.s.web_guest_per_day - mine, self.s.web_guest_ip_per_day - near))}

    async def me(self, request):
        who = self.browser(request)
        response = web.json_response(self.state_of(self.user_of(request), who, self.address(request)))
        if not who:
            response.set_cookie(COOKIE, secrets.token_urlsafe(32), max_age=180 * 86400, httponly=True, samesite="Lax",
                                secure=self.s.web_url.startswith("https://"))
        return response

    # ---- connecting Telegram -----------------------------------------
    async def connect(self, request):
        """The page shows a code, the bot shows the same code and asks "yes?". Works across devices: the page may be
        open on a computer and Telegram on the phone."""
        who = self.browser(request)
        if not who:
            raise web.HTTPBadRequest()
        return web.json_response(self.new_connect(who))

    def new_connect(self, who: str, buying: bool = False) -> dict:
        if len(self.pending) >= JOB_LIMIT * 4:
            self.sweep()
            if len(self.pending) >= JOB_LIMIT * 4:
                raise web.HTTPServiceUnavailable()
        for old in [k for k, v in self.pending.items() if v[0] == who]:
            self.pending.pop(old)
        token, code = secrets.token_urlsafe(16), f"{secrets.randbelow(9000) + 1000}"
        self.pending[token] = (who, code, time.monotonic() + CONNECT_TTL, buying)
        return {"code": code, "href": f"https://t.me/{self.username}?start=c_{token}"}

    def wants_to_buy(self, token: str) -> bool:
        item = self.pending.get(token)
        return bool(item and item[3])

    def connect_code(self, token: str):
        item = self.pending.get(token)
        return item[1] if item and item[2] > time.monotonic() else None

    def finish_connect(self, token: str, uid) -> bool:
        """uid None = the person said no."""
        item = self.pending.pop(token, None)
        if not item or item[2] <= time.monotonic():
            return False
        if uid:
            self.db.web_login(item[0], uid)
            self.db.log_event(uid, "web_connect", chat="web")
        return True

    async def logout(self, request):
        self.db.web_logout(self.browser(request))
        return web.json_response({"ok": True})

    # ---- plans and payments ------------------------------------------
    async def buy(self, request):
        """Telegram Stars only: Telegram takes the money, the bot gets `successful_payment` and turns PRO on.
        The page itself never decides that something is paid. Not signed in = first sign in, then the bot shows the plans."""
        data, who, uid = await self.body(request), self.browser(request), self.user_of(request)
        product = self.s.products.get(str(data.get("product")))
        if not who or product is None:
            raise web.HTTPBadRequest()
        if not uid:
            return web.json_response({**self.new_connect(who, buying=True), "since": now().isoformat()})
        if self.app.second_subscription(uid, product):
            return web.json_response({"active": True})
        try:
            link = await self.app.pay_link(self.bot, product, uid)
        except TelegramAPIError as e:
            log.warning("no invoice link: %s", redact(str(e)))
            raise web.HTTPServiceUnavailable()
        self.db.log_event(uid, "invoice", product.id, "web")
        self.db.log_event(uid, "web_invoice", product.id, "web")
        return web.json_response({"href": link, "since": now().isoformat()})  # a payment after this moment is the answer

    async def account(self, request):
        uid = self.user_of(request)
        if not uid:
            raise web.HTTPForbidden()
        lang = request.query.get("lang") if request.query.get("lang") in SUPPORTED else "en"
        products, out = self.s.products, []
        for p in self.db.payments_of(uid):
            product = products.get(p["product"])
            name = (t(lang, "btn_pack", n=p["credits"], stars=p["stars"]) if p["credits"]
                    else self.app.product_label(lang, product, p["stars"]) if product else f"PRO · {p['stars']} ⭐")
            out.append({"date": p["paid_at"], "name": name, "refunded": bool(p["refunded_at"])})
        return web.json_response({"payments": out})

    async def ad(self, request):
        if not self.banner:
            raise web.HTTPNotFound()
        return web.Response(text=self.banner, content_type="text/html")

    # ---- link -> file ------------------------------------------------
    @staticmethod
    async def body(request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    @staticmethod
    def link_of(data: dict):
        urls = find_urls(str(data.get("url") or "")[:4000])
        return urls[0] if urls else None

    async def handoff(self, request):
        """A link of any length for the bot: it is kept in memory, the start parameter carries only its key."""
        data = await self.body(request)
        url = self.link_of(data)
        if not url:
            raise web.HTTPBadRequest()
        return web.json_response({"href": self.bot_link(url, bool(data.get("audio")))})

    def bot_link(self, url: str, audio: bool) -> str:
        return f"https://t.me/{self.username}?start=l_{self.app.remember((url, audio))}"

    async def get(self, request):
        data = await self.body(request)
        lang = data.get("lang") if data.get("lang") in SUPPORTED else "en"
        who, address, uid = self.browser(request), self.address(request), self.user_of(request)
        url, audio = self.link_of(data), bool(data.get("audio")) and self.s.enable_audio
        if not who:
            raise web.HTTPBadRequest()

        def refuse(key: str, action: str = "", **kw):
            return web.json_response({"state": "error", "message": t(lang, key, **kw), "action": action,
                                      "href": self.bot_link(url, audio) if action == "pro" and url else ""})
        if not url:
            return refuse("bad_url")
        if who in self.busy or uid in self.app.active:
            return refuse("busy")
        room = self.max_mb("pro" if uid and self.db.is_pro(uid) else "daily")
        if (len(self.jobs) >= JOB_LIMIT or self.app.slots.waiting >= WAITING_MAX
                or self.stored_mb() + room > self.s.web_store_mb):
            return refuse("web_full")
        self.busy.add(who)  # before the first await: two quick clicks are one download
        started = False
        try:
            try:
                url = await asyncio.to_thread(media.resolve_url, url)
            except ValueError:
                return refuse("bad_url")
            if uid:
                if uid in self.app.active:
                    return refuse("busy")
                kind = self.db.reserve_download(uid, self.s.free_downloads_per_day, self.s.pro_daily_cap,
                                                paid_only=self.app.paid_only(url))
                if kind == "need_pro":
                    return self.paywall(refuse, uid, url, audio)
                if kind == "limit":
                    self.db.log_event(uid, "limit_hit", domain_of(url), "web")
                    self.app.hold_for_payment(uid, [(url, audio)])
                    return refuse("limit", "pro", free=self.s.free_downloads_per_day, hours=hours_to_reset())
                if kind == "cap":
                    return refuse("cap", cap=self.s.pro_daily_cap, hours=hours_to_reset())
                if kind not in OK_KINDS:
                    return refuse("failed")
                self.app.active.add(uid)
            else:
                if self.app.paid_only(url):
                    return self.paywall(refuse, 0, url, audio)
                if self.state_of(0, who, address)["left"] <= 0:
                    self.db.log_event(0, "web_limit", domain_of(url), "web")
                    return refuse("web_limit", "connect", free=self.s.free_downloads_per_day)
                self.used.update((who, address))
                kind = "visitor"
            job = Job(secrets.token_urlsafe(24), who, uid, url, audio, lang, bool(data.get("copy", True)) and bool(uid))
            job.room = room * 1048576
            self.jobs[job.id] = job
            self.spawn(self.run(job, kind, address, self.day))
            started = True
            return web.json_response({"id": job.id, "state": job.state})
        finally:
            if not started:
                self.busy.discard(who)

    def paywall(self, refuse, uid: int, url: str, audio: bool):
        self.db.log_event(uid, "yt_pro_gate", domain_of(url), "web")
        if uid:  # paid in the bot -> the bot delivers this link by itself
            self.app.hold_for_payment(uid, [(url, audio)])
        return refuse("yt_pro", "pro")

    def stored_mb(self) -> float:
        """Finished files and the room promised to those still on the way."""
        return sum(j.size if j.state == "ready" else j.room if j.state != "error" else 0
                   for j in self.jobs.values()) / 1048576

    def max_mb(self, kind: str) -> int:
        return max(self.s.web_pro_max_mb, self.s.pro_max_mb) if kind == "pro" else self.s.free_max_mb

    async def run(self, job: Job, kind: str, address: str, day: str) -> None:
        s, pro, clock = self.s, kind == "pro", time.monotonic()
        max_mb = self.max_mb(kind)
        rule = s.youtube_free if kind in ("daily", "visitor") and s.youtube_free != "all" else ""
        domain, ok = domain_of(job.url), False
        try:
            async with self.app.slots.hold(0 if pro else 1 if job.uid else PRIO_VISITOR):
                job.state = "work"
                job.folder = tempfile.mkdtemp(prefix="job-", dir=self.root)
                path, meta = await asyncio.to_thread(
                    media.download, job.url, job.folder, max_mb * 1048576, s.pro_max_height if pro else s.free_max_height,
                    s.download_timeout_seconds * (BIG_FILE_TIME if pro else 1), s.allow_generic_extractor, job.audio, rule,
                    lambda done: setattr(job, "done", max(job.done, done)))
            job.path, job.size, job.name = path, path.stat().st_size, file_name(meta["title"], path.suffix.lower())
            if kind in ("daily", "visitor") and s.ad_due(self.used_today(job)):
                job.ad = self.pick_ad(job.lang, job.uid)
            fits = job.size <= (s.pro_max_bytes if pro else s.free_max_bytes)
            job.sent = "sending" if job.copy and fits else "no" if job.copy else ""
            job.expires = time.monotonic() + s.web_file_minutes * 60
            job.state, ok = "ready", True
            self.db.log_event(job.uid, "audio_ok" if job.audio else "download_ok", domain, "web",
                              int((time.monotonic() - clock) * 1000))
        except NeedsProError:
            self.db.log_event(job.uid, "yt_pro_gate", domain, "web")
            if job.uid:
                self.app.hold_for_payment(job.uid, [(job.url, job.audio)])
            self.fail(job, "yt_pro", "pro")
        except TooLargeError:
            self.db.log_event(job.uid, "download_too_large", domain, "web")
            offer = not pro and s.web_pro_max_mb > max_mb
            self.fail(job, "too_large", "pro" if offer else "", mb=max_mb)
            if offer:
                job.message += "\n" + t(job.lang, "too_large_page_pro", pro_mb=s.web_pro_max_mb)
        except (UnsupportedError, PrivateError) as e:
            reason = "unsupported" if isinstance(e, UnsupportedError) else "private"
            self.db.log_event(job.uid, f"download_{reason}", domain, "web")
            self.fail(job, reason)
        except (MediaError, OSError) as e:
            log.warning("page download failed domain=%s err=%s", domain, redact(str(e)))
            self.db.log_event(job.uid, "download_fail", domain, "web")
            self.fail(job, "failed")
        except Exception:
            log.exception("unexpected page download error domain=%s", domain)
            self.db.log_event(job.uid, "download_fail", domain, "web")
            self.fail(job, "failed")
        finally:
            self.busy.discard(job.owner)
            if job.uid:
                self.app.active.discard(job.uid)
            if not ok:  # failed attempts are free
                if job.uid:
                    self.db.refund_download(job.uid, kind)
                elif day == self.day:
                    self.used.subtract((job.owner, address))
        if ok and job.uid:
            await self.app.reward(self.bot, job.uid)
            if job.sent == "sending":
                await self.send_copy(job, meta, pro)

    def fail(self, job: Job, key: str, action: str = "", **kw) -> None:
        job.message, job.action, job.state = t(job.lang, key, **kw), action, "error"
        job.href = self.bot_link(job.url, job.audio) if action == "pro" else ""
        job.expires = time.monotonic() + 120
        if job.folder:
            shutil.rmtree(job.folder, ignore_errors=True)

    def used_today(self, job: Job) -> int:
        """Free files of this person today, this one included."""
        if job.uid:
            free = self.s.free_downloads_per_day
            return free - self.db.usage(job.uid, free)["left"]
        return self.visitor_used(job.owner)[0]

    def pick_ad(self, lang: str, uid: int):
        """The same direct sponsors as in the bot (placement "file"), text only. None running = the network's banner."""
        ad = self.db.ad_pick("file", lang)
        text = plain_text(ad["text"]) if ad else ""
        if not text or not (ad["url"] or "").startswith("https://"):
            if not self.banner:
                return None
            self.db.log_event(uid, "web_net_ad", chat="web")
            return {"label": t(lang, "ad_label"), "frame": "ad"}
        self.db.ad_viewed(ad["id"], uid)
        return {"label": t(lang, "ad_label"), "text": text[:300], "url": ad["url"],
                "button": ad["button"] or t(lang, "btn_ad_open")}

    async def send_copy(self, job: Job, meta: dict, pro: bool) -> None:
        caption = self.app.caption(meta["title"], pro, self.username)
        markup = self.app.file_kb(self.app.lang(job.uid), job.url, self.username, job.uid, job.audio)
        file = FSInputFile(job.path, filename=job.name)
        job.expires += 300  # the upload needs the file too
        try:
            if job.audio:
                await self.bot.send_audio(job.uid, file, caption=caption, title=meta["title"][:64],
                                          performer=meta.get("performer"), duration=meta.get("duration"),
                                          reply_markup=markup)
            elif not (job.path.suffix.lower() == ".mp4" and await self.send_video(job, file, meta, caption, markup)):
                await self.bot.send_document(job.uid, file, caption=caption, reply_markup=markup)
            job.sent = "yes"
        except TelegramForbiddenError:  # the person blocked the bot: the browser has the file anyway
            self.db.set_blocked(job.uid)
            job.sent = "no"
        except (TelegramAPIError, OSError) as e:
            log.warning("copy to Telegram failed: %s", redact(str(e)))
            job.sent = "no"

    async def send_video(self, job: Job, file, meta: dict, caption: str, markup) -> bool:
        try:
            await self.bot.send_video(job.uid, file, caption=caption, width=meta.get("width"),
                                      height=meta.get("height"), duration=meta.get("duration"),
                                      supports_streaming=True, reply_markup=markup)
            return True
        except TelegramBadRequest:
            return False

    # ---- result ------------------------------------------------------
    def own_job(self, request) -> Job:
        job = self.jobs.get(request.match_info["id"])
        if job is None or not secrets.compare_digest(job.owner, self.browser(request)):
            raise web.HTTPNotFound()
        return job

    async def job(self, request):
        j = self.own_job(request)
        out = {"state": j.state, "done": round(j.done, 2)}
        if j.state == "error":
            out.update(message=j.message, action=j.action, href=j.href)
        elif j.state == "ready":
            out.update(file=f"/file/{j.id}", name=j.name, size=j.size, sent=j.sent, ad=j.ad,
                       wait=self.s.web_ad_seconds if j.ad else 0)
        return web.json_response(out)

    async def file(self, request):
        j = self.own_job(request)
        if j.state != "ready" or not j.path or not j.path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(j.path, headers={
            "Content-Type": MIME.get(j.path.suffix.lower(), "application/octet-stream"),
            "Content-Disposition": f"attachment; filename=\"savebox{j.path.suffix.lower()}\"; "
                                   f"filename*=UTF-8''{quote(j.name, safe='')}",
            "Cache-Control": "no-store",
        })
