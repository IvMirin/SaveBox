import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

CLOUD_UPLOAD_MB = 50  # Bot API: "files of any type of up to 50 MB"
LOCAL_UPLOAD_MB = 2000  # self-hosted Bot API server
SUBSCRIPTION_PERIOD = 2592000  # the only value Telegram allows (30 days)
USD_PER_STAR = 0.013  # Bot Developer ToS 6.2: developer reward per Star


def _int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(key) or default))
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Product:
    id: str
    stars: int
    days: int = 0  # PRO days
    credits: int = 0  # downloads that never expire
    recurring: bool = False  # Telegram Stars subscription (auto-renews every 30 days)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    database_path: str = "data/savebox.db"
    bot_api_url: str = ""  # self-hosted Bot API server; empty = Telegram cloud
    tmp_dir: str = ""

    # free tier
    free_downloads_per_day: int = 10
    free_max_mb: int = 49
    free_max_height: int = 720

    # PRO
    pro_max_mb: int = 49
    pro_max_height: int = 1080
    pro_daily_cap: int = 100  # fair use
    pro_month_stars: int = 100
    pro_year_stars: int = 800
    pro_autorenew: bool = True
    pack_downloads: int = 10
    pack_stars: int = 25
    remind_days_before: int = 3

    # growth
    referral_bonus_downloads: int = 1
    referral_reward_cap: int = 10
    caption_promo: bool = True
    enable_audio: bool = True
    welcome_picture: bool = True  # Boxy above the /start text
    queue_free: int = 3  # links one user may have waiting; more than one link per message is fine
    queue_pro: int = 10
    web_url: str = ""  # address of the page from web/; adds a button to the menu
    # the page as a downloader (savebox/web.py); off = the page only hands links to the bot
    web_server: bool = False
    web_port: int = 8080
    web_guest_per_day: int = 3  # downloads without Telegram, per browser
    web_guest_ip_per_day: int = 10  # ... and per address, because a cookie is easy to delete
    web_pro_max_mb: int = 500  # the browser has no 50 MB limit
    web_store_mb: int = 3000  # finished files waiting to be saved; more = "busy"
    web_file_minutes: int = 10
    web_ad_seconds: int = 5  # the ad on the page is seen this long before the free file is saved; 0 = no waiting
    web_ad_file: str = "ads/banner.html"  # an ad network's banner code; no such file = direct sponsors only

    # links from screenshots; off without a key
    anthropic_api_key: str = ""
    vision_model: str = "claude-haiku-5-5"
    shots_free: int = 5  # screenshots a day per user
    shots_pro: int = 30
    shots_total: int = 500  # a day for everybody: the ceiling of the bill
    youtube_free: str = "shorts"  # what free daily downloads may take from YouTube: shorts | all | none

    # ads and upsell (free users only; PRO never sees ads)
    ads_enabled: bool = True  # sponsor message after a free file
    ad_from: int = 3  # ads start with this free file of the day: the first ones are clean
    ad_every: int = 1  # ... and then after every Nth file
    adsgram_block: int = 0  # AdsGram block id: the network fills the slot when no direct sponsor is running
    adsgram_token: str = ""
    upsell_from: int = 10  # PRO offer to frequent users after this many files (0 = off) ...
    upsell_every: int = 5  # ... and then every N files
    push_enabled: bool = False  # weekly sponsor message to free users; off until the legal check (TZ FR-8.3)
    push_every_days: int = 7  # at most one push per user per this many days
    push_active_days: int = 30  # only users who used the bot recently
    push_rate: int = 20  # messages per second; Telegram allows about 30
    push_hours: tuple = (9, 19)  # UTC window [start, end) for pushes

    # engine
    max_concurrent_downloads: int = 2
    download_timeout_seconds: int = 180
    cache_days: int = 30
    events_days: int = 180
    allow_generic_extractor: bool = False

    # Telegram Bot API 10.x features (package savebox/platform10)
    ephemeral_in_groups: bool = True  # limit / PRO notices in groups are visible only to the asker
    guest_mode: bool = False  # "@bot <link>" in any chat; switch on only after the live check in docs
    guest_staging_chat_id: int = 0  # private channel where the bot uploads files to get a file_id

    admin_id: int = 0
    support_contact: str = ""
    server_cost_usd_month: float = 0.0  # lets /stats show cost per file and margin

    @property
    def free_max_bytes(self) -> int:
        return self.free_max_mb * 1024 * 1024

    @property
    def pro_max_bytes(self) -> int:
        return self.pro_max_mb * 1024 * 1024

    def ad_due(self, used_today: int) -> bool:
        """used_today counts the file just delivered."""
        extra = used_today - self.ad_from
        return self.ads_enabled and extra >= 0 and extra % self.ad_every == 0

    @property
    def products(self) -> dict:
        items = [
            Product("pack", self.pack_stars, credits=self.pack_downloads),
            Product("month", self.pro_month_stars, days=30, recurring=self.pro_autorenew),
            Product("year", self.pro_year_stars, days=365),
        ]
        return {p.id: p for p in items if p.stars > 0}

    @property
    def year_discount(self) -> int:
        full = self.pro_month_stars * 12
        return max(0, round(100 * (1 - self.pro_year_stars / full))) if full else 0


def _https(key: str) -> str:
    raw = (os.getenv(key) or "").strip()
    return raw if raw.startswith("https://") else ""


def _choice(key: str, allowed: tuple, default: str) -> str:
    raw = (os.getenv(key) or "").strip().lower()
    return raw if raw in allowed else default


def _hours(key: str, default: tuple) -> tuple:
    try:
        start, end = (int(x) for x in os.getenv(key, "").split("-"))
    except ValueError:
        return default
    return (start, end) if 0 <= start < end <= 24 else default


def load_settings() -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is required")
    api_url = os.getenv("BOT_API_URL", "").strip().rstrip("/")
    cap = LOCAL_UPLOAD_MB if api_url else CLOUD_UPLOAD_MB
    free_mb = min(cap, max(1, _int("FREE_MAX_MB", 49)))
    pro_mb = min(cap, max(free_mb, _int("PRO_MAX_MB", 500 if api_url else 49)))  # 2 GB files cost ~4 GB of traffic each
    free_h = max(144, _int("FREE_MAX_HEIGHT", 720))
    return Settings(
        bot_token=token,
        database_path=os.getenv("DATABASE_PATH", "data/savebox.db"),
        bot_api_url=api_url,
        tmp_dir=os.getenv("TMP_DIR", "").strip(),
        free_downloads_per_day=max(0, _int("FREE_DOWNLOADS_PER_DAY", 10)),
        free_max_mb=free_mb,
        free_max_height=free_h,
        pro_max_mb=pro_mb,
        pro_max_height=max(free_h, _int("PRO_MAX_HEIGHT", 1080)),
        pro_daily_cap=max(1, _int("PRO_DAILY_CAP", 100)),
        # PRO_PRICE_STARS is the old name of PRO_MONTH_STARS
        pro_month_stars=min(10000, max(0, _int("PRO_MONTH_STARS", _int("PRO_PRICE_STARS", 100)))),
        pro_year_stars=max(0, _int("PRO_YEAR_STARS", 800)),
        pro_autorenew=_bool("PRO_AUTORENEW", True),
        pack_downloads=max(1, _int("PACK_DOWNLOADS", 10)),
        pack_stars=max(0, _int("PACK_STARS", 25)),
        remind_days_before=max(0, _int("REMIND_DAYS_BEFORE", 3)),
        referral_bonus_downloads=max(0, _int("REFERRAL_BONUS_DOWNLOADS", 1)),
        referral_reward_cap=max(0, _int("REFERRAL_REWARD_CAP", 10)),
        caption_promo=_bool("CAPTION_PROMO", True),
        enable_audio=_bool("ENABLE_AUDIO", True),
        welcome_picture=_bool("WELCOME_PICTURE", True),
        queue_free=max(1, _int("QUEUE_FREE", 3)),
        queue_pro=max(1, _int("QUEUE_PRO", 10)),
        web_url=_https("WEB_URL"),
        web_server=_bool("WEB_SERVER", False),
        web_port=_int("WEB_PORT", 8080),
        web_guest_per_day=max(0, _int("WEB_GUEST_PER_DAY", 3)),
        web_guest_ip_per_day=max(0, _int("WEB_GUEST_IP_PER_DAY", 10)),
        web_pro_max_mb=max(1, _int("WEB_PRO_MAX_MB", 500)),
        web_store_mb=max(2 * _int("WEB_PRO_MAX_MB", 500), 100, _int("WEB_STORE_MB", 3000)),
        web_file_minutes=max(2, _int("WEB_FILE_MINUTES", 10)),
        web_ad_seconds=min(30, max(0, _int("WEB_AD_SECONDS", 5))),
        web_ad_file=os.getenv("WEB_AD_FILE", "ads/banner.html").strip(),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        vision_model=os.getenv("VISION_MODEL", "").strip() or "claude-haiku-5-5",
        shots_free=max(0, _int("SHOTS_FREE_PER_DAY", 5)),
        shots_pro=max(0, _int("SHOTS_PRO_PER_DAY", 30)),
        shots_total=max(0, _int("SHOTS_TOTAL_PER_DAY", 500)),
        youtube_free=_choice("YT_FREE", ("shorts", "all", "none"), "shorts"),
        ads_enabled=_bool("ADS_ENABLED", True),
        ad_from=max(1, _int("AD_FROM", 3)),
        ad_every=max(1, _int("AD_EVERY", 1)),
        adsgram_block=max(0, _int("ADSGRAM_BLOCK_ID", 0)),
        adsgram_token=os.getenv("ADSGRAM_TOKEN", "").strip(),
        upsell_from=max(0, _int("UPSELL_FROM", 10)),
        upsell_every=max(1, _int("UPSELL_EVERY", 5)),
        push_enabled=_bool("PUSH_ENABLED", False),
        push_every_days=max(1, _int("PUSH_EVERY_DAYS", 7)),
        push_active_days=max(1, _int("PUSH_ACTIVE_DAYS", 30)),
        push_rate=min(25, max(1, _int("PUSH_RATE", 20))),
        push_hours=_hours("PUSH_HOURS_UTC", (9, 19)),
        max_concurrent_downloads=max(1, _int("MAX_CONCURRENT_DOWNLOADS", 2)),
        download_timeout_seconds=max(30, _int("DOWNLOAD_TIMEOUT_SECONDS", 180)),
        cache_days=max(0, _int("CACHE_DAYS", 30)),
        events_days=max(7, _int("EVENTS_DAYS", 180)),
        allow_generic_extractor=_bool("ALLOW_GENERIC_EXTRACTOR", False),
        ephemeral_in_groups=_bool("EPHEMERAL_IN_GROUPS", True),
        guest_mode=_bool("GUEST_MODE_ENABLED", False),
        guest_staging_chat_id=_int("GUEST_STAGING_CHAT_ID", 0),
        admin_id=_int("ADMIN_ID", 0),
        support_contact=os.getenv("SUPPORT_CONTACT", "").strip(),
        server_cost_usd_month=_float("SERVER_COST_USD_MONTH", 0.0),
    )
