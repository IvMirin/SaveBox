import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY,
  language TEXT NOT NULL DEFAULT 'en',
  pro_until TEXT,
  auto_renew INTEGER NOT NULL DEFAULT 0,
  reminded_for TEXT,
  daily_count INTEGER NOT NULL DEFAULT 0,
  daily_date TEXT NOT NULL DEFAULT '',
  bonus_credits INTEGER NOT NULL DEFAULT 0,
  total_downloads INTEGER NOT NULL DEFAULT 0,
  referred_by INTEGER,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payments(
  charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, stars INTEGER NOT NULL, paid_at TEXT NOT NULL,
  product TEXT NOT NULL DEFAULT '', days INTEGER NOT NULL DEFAULT 0, credits INTEGER NOT NULL DEFAULT 0,
  recurring INTEGER NOT NULL DEFAULT 0, refunded_at TEXT);
CREATE TABLE IF NOT EXISTS referrals(
  invited_user_id INTEGER PRIMARY KEY, referrer_user_id INTEGER NOT NULL,
  created_at TEXT NOT NULL, rewarded_at TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, user_id INTEGER NOT NULL,
  event TEXT NOT NULL, domain TEXT NOT NULL DEFAULT '', chat TEXT NOT NULL DEFAULT '',
  ms INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cache(
  key TEXT PRIMARY KEY, file_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, placement TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
  photo TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', button TEXT NOT NULL DEFAULT '',
  sponsor TEXT NOT NULL DEFAULT '', lang TEXT NOT NULL DEFAULT '', cpm_usd REAL NOT NULL DEFAULT 0,
  max_views INTEGER NOT NULL DEFAULT 0, views INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ad_sends(
  ad_id INTEGER NOT NULL, user_id INTEGER NOT NULL, sent_at TEXT NOT NULL, PRIMARY KEY(ad_id, user_id));
CREATE TABLE IF NOT EXISTS web_sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_event ON events(event, ts);
CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id, ts);
"""

# ads.active: 1 running, 0 paused, -1 archived (kept so /stats still counts its revenue)
AD_PLACEMENTS = ("file", "push")
AD_FIELDS = ("placement", "text", "photo", "url", "button", "sponsor", "lang", "cpm_usd", "max_views")
AD_EVENTS = "('ad_view','push_sent')"

# Columns added after the first release: (table, column, DDL). Old databases are upgraded in place.
ADDED_COLUMNS = [
    ("users", "auto_renew", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "reminded_for", "TEXT"),
    ("users", "bonus_credits", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "total_downloads", "INTEGER NOT NULL DEFAULT 0"),
    ("payments", "product", "TEXT NOT NULL DEFAULT ''"),
    ("payments", "days", "INTEGER NOT NULL DEFAULT 0"),
    ("payments", "credits", "INTEGER NOT NULL DEFAULT 0"),
    ("payments", "recurring", "INTEGER NOT NULL DEFAULT 0"),
    ("payments", "refunded_at", "TEXT"),
    ("referrals", "rewarded_at", "TEXT"),
    ("events", "ms", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "ads_off", "INTEGER NOT NULL DEFAULT 0"),  # opted out of promo pushes
    ("users", "blocked", "INTEGER NOT NULL DEFAULT 0"),  # blocked the bot; reset when they write again
    ("users", "last_push_at", "TEXT"),
    ("users", "sub_until", "TEXT"),  # paid end of the Telegram subscription; pro_until may be later
]

FAIL_EVENTS = "('download_fail','download_too_large','download_unsupported','download_private')"

OK_KINDS = ("pro", "daily", "bonus")
WEB_SESSION_DAYS = 180
SUB_EARLY = timedelta(days=2)  # a payment this close to the end of the paid month may be its renewal


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(value) if value else None


def hours_to_reset() -> int:
    """Whole hours (at least 1) until the daily counters reset at 00:00 UTC."""
    current = now()
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, round((midnight - current).total_seconds() / 3600))


def _is_pro(row) -> bool:
    until = parse_dt(row["pro_until"])
    return bool(until and until > now())


def _renews(row) -> bool:
    """A Telegram subscription is running. It may run next to a one-time year, whose end is later."""
    end = parse_dt(row["sub_until"] or row["pro_until"])  # sub_until is empty in rows from before schema 7
    return bool(row["auto_renew"] and end and end > now())


class DB:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            self._migrate(c)

    @staticmethod
    def _migrate(c) -> None:
        version = c.execute("PRAGMA user_version").fetchone()[0]
        c.executescript(SCHEMA)
        if version >= SCHEMA_VERSION:
            return
        for table, column, ddl in ADDED_COLUMNS:
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        if "referral_bonus" in {r["name"] for r in c.execute("PRAGMA table_info(users)")}:
            # 2026-09 schema: the bonus was a permanent daily extra and was paid at /start.
            c.execute("UPDATE users SET bonus_credits=bonus_credits+referral_bonus, referral_bonus=0")
            c.execute("UPDATE referrals SET rewarded_at=created_at WHERE rewarded_at IS NULL")
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=10000")
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def _tx(self):
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")

    # ---- users -------------------------------------------------------
    def ensure_user(self, user_id: int, language: str) -> bool:
        """Returns True if the user was created by this call."""
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO users(user_id,language,created_at) VALUES(?,?,?) ON CONFLICT(user_id) DO NOTHING",
                (user_id, language, now().isoformat()),
            )
            created = cur.rowcount == 1
            if not created:  # whoever writes to the bot has not blocked it
                c.execute("UPDATE users SET blocked=0 WHERE user_id=? AND blocked=1", (user_id,))
            return created

    def get_user(self, user_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()

    def set_language(self, user_id: int, language: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET language=? WHERE user_id=?", (language, user_id))

    def is_pro(self, user_id: int) -> bool:
        row = self.get_user(user_id)
        return bool(row and _is_pro(row))

    def usage(self, user_id: int, daily_limit: int) -> dict:
        row = self.get_user(user_id)
        if row is None:
            return {"pro": False, "pro_until": None, "auto_renew": False, "sub_until": None, "left": 0, "bonus": 0}
        used = row["daily_count"] if row["daily_date"] == now().date().isoformat() else 0
        pro = _is_pro(row)
        return {
            "pro": pro,
            "pro_until": parse_dt(row["pro_until"]) if pro else None,
            "auto_renew": pro and _renews(row),
            "sub_until": parse_dt(row["sub_until"]),
            "left": max(0, daily_limit - used),
            "bonus": row["bonus_credits"],
        }

    # ---- quota -------------------------------------------------------
    def reserve_download(self, user_id: int, daily_limit: int, pro_cap: int = 10**9, paid_only: bool = False) -> str:
        """Atomically take one download.
        Returns 'pro' | 'daily' | 'bonus' on success, 'limit' | 'cap' | 'nouser' | 'need_pro' on refusal.
        paid_only: content outside the free plan (full YouTube videos) - PRO or extra downloads only,
        never the free daily quota."""
        today = now().date().isoformat()
        with self._tx() as c:
            row = c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                return "nouser"
            used = row["daily_count"] if row["daily_date"] == today else 0
            bump = "UPDATE users SET daily_count=?, daily_date=? WHERE user_id=?"
            if _is_pro(row):
                if used >= pro_cap:
                    return "cap"
                c.execute(bump, (used + 1, today, user_id))
                return "pro"
            if paid_only:
                if row["bonus_credits"] > 0:
                    c.execute("UPDATE users SET bonus_credits=bonus_credits-1 WHERE user_id=?", (user_id,))
                    return "bonus"
                return "need_pro"
            if used < daily_limit:
                c.execute(bump, (used + 1, today, user_id))
                return "daily"
            if row["bonus_credits"] > 0:
                c.execute("UPDATE users SET bonus_credits=bonus_credits-1 WHERE user_id=?", (user_id,))
                return "bonus"
            return "limit"

    def refund_download(self, user_id: int, kind: str) -> None:
        """Give back a reservation when nothing was delivered (failed attempts are free)."""
        with self._tx() as c:
            if kind in ("daily", "pro"):
                c.execute(
                    "UPDATE users SET daily_count=MAX(daily_count-1,0) WHERE user_id=? AND daily_date=?",
                    (user_id, now().date().isoformat()),
                )
            elif kind == "bonus":
                c.execute("UPDATE users SET bonus_credits=bonus_credits+1 WHERE user_id=?", (user_id,))

    # ---- referrals ---------------------------------------------------
    def add_referral(self, invited: int, referrer: int) -> bool:
        """Register a pending referral. Only for brand-new users who never downloaded anything."""
        if invited == referrer:
            return False
        with self._tx() as c:
            me = c.execute("SELECT referred_by,total_downloads FROM users WHERE user_id=?", (invited,)).fetchone()
            ref = c.execute("SELECT referred_by FROM users WHERE user_id=?", (referrer,)).fetchone()
            if me is None or ref is None or me["referred_by"] is not None or me["total_downloads"] > 0:
                return False
            if ref["referred_by"] == invited:  # A<->B loop = self-farming with two accounts
                return False
            c.execute("UPDATE users SET referred_by=? WHERE user_id=?", (referrer, invited))
            c.execute(
                "INSERT OR IGNORE INTO referrals(invited_user_id,referrer_user_id,created_at) VALUES(?,?,?)",
                (invited, referrer, now().isoformat()),
            )
            return True

    def record_success(self, user_id: int, bonus: int, cap: int):
        """Count a delivered file. On the invited user's FIRST success, pay the referral bonus.
        Returns referrer_id if the referrer was rewarded, else None."""
        with self._tx() as c:
            c.execute("UPDATE users SET total_downloads=total_downloads+1 WHERE user_id=?", (user_id,))
            ref = c.execute(
                "SELECT referrer_user_id FROM referrals WHERE invited_user_id=? AND rewarded_at IS NULL", (user_id,)
            ).fetchone()
            if ref is None:
                return None
            referrer = ref["referrer_user_id"]
            rewarded = c.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND rewarded_at IS NOT NULL", (referrer,)
            ).fetchone()[0]
            c.execute("UPDATE referrals SET rewarded_at=? WHERE invited_user_id=?", (now().isoformat(), user_id))
            if rewarded >= cap or bonus <= 0:
                return None
            c.execute("UPDATE users SET bonus_credits=bonus_credits+? WHERE user_id IN (?,?)", (bonus, user_id, referrer))
            return referrer

    # ---- payments ----------------------------------------------------
    def apply_payment(self, user_id: int, charge_id: str, stars: int, product, expires_at=None):
        """Grant what was bought. Idempotent per charge_id (returns None for a duplicate).
        `expires_at` is Telegram's subscription expiry for recurring payments."""
        with self._tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO payments(charge_id,user_id,stars,paid_at,product,days,credits,recurring) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (charge_id, user_id, stars, now().isoformat(), product.id, product.days, product.credits,
                 int(bool(expires_at))),
            )
            if cur.rowcount == 0:
                return None
            row = c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                return None
            if product.credits:
                c.execute("UPDATE users SET bonus_credits=bonus_credits+? WHERE user_id=?", (product.credits, user_id))
                return {"kind": "credits", "bonus": row["bonus_credits"] + product.credits}
            current = parse_dt(row["pro_until"])
            moment = now()
            base = max(moment, current) if current else moment
            until = base + timedelta(days=product.days)
            renews = int(_renews(row))
            sub_until = row["sub_until"] or (row["pro_until"] if renews else None)
            if expires_at:
                # Add only the time this charge pays for: from the end of the month paid before to the new end. So a
                # renewal does not stack twice, and a one-time year bought earlier does not swallow the paid month.
                paid_end = parse_dt(row["sub_until"] or (row["pro_until"] if row["auto_renew"] else None))
                until = base + (expires_at - max(moment, paid_end or moment))
                until, renews, sub_until = max(until, expires_at), 1, expires_at.isoformat()
            c.execute(
                "UPDATE users SET pro_until=?, auto_renew=?, sub_until=?, reminded_for=NULL WHERE user_id=?",
                (until.isoformat(), renews, sub_until, user_id),
            )
            return {"kind": "pro", "until": until}

    def grant_pro(self, user_id: int, days: int):
        """Admin gift / compensation. Returns the new expiry or None if the user is unknown."""
        with self._tx() as c:
            row = c.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                return None
            current = parse_dt(row["pro_until"])
            until = (max(now(), current) if current else now()) + timedelta(days=days)
            c.execute("UPDATE users SET pro_until=?, reminded_for=NULL WHERE user_id=?", (until.isoformat(), user_id))
            return until

    def payments_of(self, user_id: int, limit: int = 10) -> list:
        with self._conn() as c:
            return c.execute("SELECT * FROM payments WHERE user_id=? ORDER BY paid_at DESC LIMIT ?",
                             (user_id, limit)).fetchall()

    def last_payment(self, user_id: int) -> str:
        with self._conn() as c:
            return c.execute("SELECT COALESCE(MAX(paid_at),'') FROM payments WHERE user_id=?", (user_id,)).fetchone()[0]

    def get_payment(self, charge_id: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM payments WHERE charge_id=?", (charge_id,)).fetchone()

    def mark_refunded(self, charge_id: str) -> bool:
        """Take back what the payment granted. Returns False if unknown or already refunded."""
        with self._tx() as c:
            pay = c.execute("SELECT * FROM payments WHERE charge_id=? AND refunded_at IS NULL", (charge_id,)).fetchone()
            if pay is None:
                return False
            c.execute("UPDATE payments SET refunded_at=? WHERE charge_id=?", (now().isoformat(), charge_id))
            uid = pay["user_id"]
            if pay["credits"]:
                c.execute("UPDATE users SET bonus_credits=MAX(bonus_credits-?,0) WHERE user_id=?", (pay["credits"], uid))
            if pay["days"]:
                row = c.execute("SELECT pro_until FROM users WHERE user_id=?", (uid,)).fetchone()
                current = parse_dt(row["pro_until"]) if row else None
                if current:
                    until = current - timedelta(days=pay["days"])
                    value = until.isoformat() if until > now() else None
                    c.execute("UPDATE users SET pro_until=?, auto_renew=CASE WHEN ? THEN 0 ELSE auto_renew END, "
                              "sub_until=CASE WHEN ? THEN NULL ELSE sub_until END WHERE user_id=?",
                              (value, pay["recurring"], pay["recurring"], uid))
            return True

    # ---- renewal reminders -------------------------------------------
    def expiring(self, days_before: int) -> list:
        """One-time PRO passes that end soon and were not reminded yet (subscriptions renew by themselves)."""
        current = now()
        with self._conn() as c:
            rows = c.execute(
                "SELECT user_id,language,pro_until,reminded_for FROM users WHERE pro_until IS NOT NULL "
                "AND (auto_renew=0 OR (sub_until IS NOT NULL AND sub_until<=?))", (current.isoformat(),)
            ).fetchall()
        out = []
        for r in rows:
            until = parse_dt(r["pro_until"])
            if current < until <= current + timedelta(days=days_before) and r["reminded_for"] != r["pro_until"]:
                out.append(r)
        return out

    def mark_reminded(self, user_id: int, pro_until: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET reminded_for=? WHERE user_id=?", (pro_until, user_id))

    # ---- file_id cache (no media and no links are stored) ------------
    def cache_get(self, key: str, max_age_days: int):
        if max_age_days <= 0:
            return None
        since = (now() - timedelta(days=max_age_days)).isoformat()
        with self._conn() as c:
            return c.execute("SELECT * FROM cache WHERE key=? AND created_at>=?", (key, since)).fetchone()

    def cache_put(self, key: str, file_id: str, kind: str, title: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO cache(key,file_id,kind,title,created_at) VALUES(?,?,?,?,?)",
                (key, file_id, kind, title, now().isoformat()),
            )

    def cache_drop(self, key: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM cache WHERE key=?", (key,))

    def prune(self, cache_days: int, events_days: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM cache WHERE created_at<?", ((now() - timedelta(days=cache_days)).isoformat(),))
            c.execute("DELETE FROM events WHERE ts<?", ((now() - timedelta(days=events_days)).isoformat(),))
            c.execute("DELETE FROM web_sessions WHERE created_at<?",
                      ((now() - timedelta(days=WEB_SESSION_DAYS)).isoformat(),))

    # ---- browsers connected to a Telegram account (only a hash of the browser's key is stored) --
    def web_login(self, token_hash: str, user_id: int) -> None:
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO web_sessions(token_hash,user_id,created_at) VALUES(?,?,?)",
                      (token_hash, user_id, now().isoformat()))

    def web_user(self, token_hash: str):
        since = (now() - timedelta(days=WEB_SESSION_DAYS)).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT user_id FROM web_sessions WHERE token_hash=? AND created_at>=?",
                            (token_hash, since)).fetchone()
            return row["user_id"] if row else None

    def web_logout_all(self, user_id: int) -> int:
        with self._tx() as c:
            return c.execute("DELETE FROM web_sessions WHERE user_id=?", (user_id,)).rowcount

    def web_browsers(self, user_id: int) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM web_sessions WHERE user_id=?", (user_id,)).fetchone()[0]

    def web_logout(self, token_hash: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM web_sessions WHERE token_hash=?", (token_hash,))

    # ---- screenshots -------------------------------------------------
    def take_shot(self, user_id: int, per_user: int, total: int) -> bool:
        """Count one paid picture reading if today's limits (UTC day) allow it: per user and for everybody."""
        today = now().date().isoformat()
        with self._tx() as c:
            mine, everybody = c.execute(
                "SELECT COALESCE(SUM(user_id=?),0),COUNT(*) FROM events WHERE event='shot' AND ts>=?",
                (user_id, today)).fetchone()
            if mine >= per_user or everybody >= total:
                return False
            c.execute("INSERT INTO events(ts,user_id,event) VALUES(?,?,'shot')", (now().isoformat(), user_id))
            return True

    # ---- ads ---------------------------------------------------------
    def ad_create(self, **fields) -> int:
        """Created paused: the admin sees a preview first and then activates it."""
        cols = [k for k in AD_FIELDS if k in fields]
        with self._tx() as c:
            cur = c.execute(
                f"INSERT INTO ads({','.join(cols)},created_at) VALUES({','.join('?' * len(cols))},?)",
                [fields[k] for k in cols] + [now().isoformat()],
            )
            return cur.lastrowid

    def ad_get(self, ad_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()

    def ad_list(self) -> list:
        with self._conn() as c:
            return c.execute("SELECT * FROM ads WHERE active>=0 ORDER BY active DESC, id DESC").fetchall()

    def ad_set_active(self, ad_id: int, state: int) -> bool:
        """state: 1 run, 0 pause, -1 archive."""
        with self._tx() as c:
            return c.execute("UPDATE ads SET active=? WHERE id=? AND active>=0", (state, ad_id)).rowcount == 1

    def ads_running(self, placement: str) -> list:
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM ads WHERE active=1 AND placement=? AND (max_views=0 OR views<max_views) ORDER BY id",
                (placement,),
            ).fetchall()

    def ad_pick(self, placement: str, lang: str):
        """The running ad for this language with the fewest views: sponsors get even delivery."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM ads WHERE active=1 AND placement=? AND lang IN ('',?) "
                "AND (max_views=0 OR views<max_views) ORDER BY views, id LIMIT 1",
                (placement, lang),
            ).fetchone()

    @staticmethod
    def _count_view(c, ad_id: int) -> None:
        # a paid view limit pauses the ad by itself
        c.execute(
            "UPDATE ads SET views=views+1, active=CASE WHEN max_views>0 AND views+1>=max_views AND active=1 "
            "THEN 0 ELSE active END WHERE id=?",
            (ad_id,),
        )

    def ad_viewed(self, ad_id: int, user_id: int) -> None:
        with self._tx() as c:
            self._count_view(c, ad_id)
            c.execute("INSERT INTO events(ts,user_id,event,domain) VALUES(?,?,?,?)",
                      (now().isoformat(), user_id, "ad_view", f"ad:{ad_id}"))

    def push_targets(self, ad_id: int, lang: str, every_days: int, active_days: int, limit: int = 3000) -> list:
        """Free users who used the bot recently, did not opt out or block it, got no push for `every_days`
        and never got this ad. New users get a day of peace."""
        t = now()
        with self._conn() as c:
            return c.execute(
                "SELECT u.user_id,u.language FROM users u WHERE u.blocked=0 AND u.ads_off=0 "
                "AND (u.pro_until IS NULL OR u.pro_until<=?) AND (?='' OR u.language=?) "
                "AND (u.last_push_at IS NULL OR u.last_push_at<?) AND u.created_at<? "
                "AND NOT EXISTS(SELECT 1 FROM ad_sends s WHERE s.ad_id=? AND s.user_id=u.user_id) "
                "AND EXISTS(SELECT 1 FROM events e WHERE e.user_id=u.user_id AND e.ts>=?) "
                "ORDER BY u.user_id LIMIT ?",
                (t.isoformat(), lang, lang, (t - timedelta(days=every_days)).isoformat(),
                 (t - timedelta(days=1)).isoformat(), ad_id, (t - timedelta(days=active_days)).isoformat(), limit),
            ).fetchall()

    def push_sent(self, ad_id: int, user_id: int) -> None:
        ts = now().isoformat()
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO ad_sends(ad_id,user_id,sent_at) VALUES(?,?,?)", (ad_id, user_id, ts))
            c.execute("UPDATE users SET last_push_at=? WHERE user_id=?", (ts, user_id))
            self._count_view(c, ad_id)
            c.execute("INSERT INTO events(ts,user_id,event,domain) VALUES(?,?,?,?)",
                      (ts, user_id, "push_sent", f"ad:{ad_id}"))

    def set_blocked(self, user_id: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET blocked=1 WHERE user_id=?", (user_id,))

    def set_ads_off(self, user_id: int, off: bool = True) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET ads_off=? WHERE user_id=?", (int(off), user_id))

    def push_audience(self, every_days: int, active_days: int) -> dict:
        t = now()
        active = (t - timedelta(days=active_days)).isoformat()
        with self._conn() as c:
            one = lambda sql, *a: c.execute(sql, a).fetchone()[0]  # noqa: E731
            return {
                "free_active": one(
                    "SELECT COUNT(*) FROM users u WHERE (u.pro_until IS NULL OR u.pro_until<=?) "
                    "AND EXISTS(SELECT 1 FROM events e WHERE e.user_id=u.user_id AND e.ts>=?)", t.isoformat(), active),
                "reachable": one(
                    "SELECT COUNT(*) FROM users u WHERE u.blocked=0 AND u.ads_off=0 "
                    "AND (u.pro_until IS NULL OR u.pro_until<=?) "
                    "AND EXISTS(SELECT 1 FROM events e WHERE e.user_id=u.user_id AND e.ts>=?)", t.isoformat(), active),
                "due_now": one(
                    "SELECT COUNT(*) FROM users u WHERE u.blocked=0 AND u.ads_off=0 "
                    "AND (u.pro_until IS NULL OR u.pro_until<=?) AND (u.last_push_at IS NULL OR u.last_push_at<?) "
                    "AND u.created_at<? AND EXISTS(SELECT 1 FROM events e WHERE e.user_id=u.user_id AND e.ts>=?)",
                    t.isoformat(), (t - timedelta(days=every_days)).isoformat(),
                    (t - timedelta(days=1)).isoformat(), active),
                "ads_off": one("SELECT COUNT(*) FROM users WHERE ads_off=1"),
                "blocked": one("SELECT COUNT(*) FROM users WHERE blocked=1"),
            }

    def user_card(self, user_id: int):
        """Everything support needs about one user."""
        with self._conn() as c:
            user = c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            if user is None:
                return None
            pays = c.execute("SELECT * FROM payments WHERE user_id=? ORDER BY paid_at DESC LIMIT 10",
                             (user_id,)).fetchall()
            last = c.execute("SELECT MAX(ts) FROM events WHERE user_id=?", (user_id,)).fetchone()[0]
            return {"user": user, "payments": pays, "last_seen": last}

    # ---- analytics (maps to the hypotheses in Project_Master.md §31) --
    def log_event(self, user_id: int, event: str, domain: str = "", chat: str = "", ms: int = 0) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO events(ts,user_id,event,domain,chat,ms) VALUES(?,?,?,?,?,?)",
                (now().isoformat(), user_id, event, domain, chat, ms),
            )

    def stats(self, days: int = 7) -> dict:
        since = (now() - timedelta(days=days)).isoformat()
        day = (now() - timedelta(days=1)).isoformat()
        ok = "event IN('download_ok','audio_ok')"
        with self._conn() as c:
            one = lambda sql, *a: c.execute(sql, a).fetchone()[0]  # noqa: E731
            pairs = lambda sql, *a: [(r[0], r[1]) for r in c.execute(sql, a)]  # noqa: E731
            times = sorted(r[0] for r in c.execute(
                f"SELECT ms FROM events WHERE {ok} AND ms>0 AND ts>=?", (since,)))
            return {
                "days": days,
                "users_total": one("SELECT COUNT(*) FROM users"),
                "users_new": one("SELECT COUNT(*) FROM users WHERE created_at>=?", since),
                # activation: new users who got at least one file
                "activated": one("SELECT COUNT(*) FROM users WHERE created_at>=? AND total_downloads>0", since),
                # time from request to file, fresh downloads only (cache hits are instant)
                "median_s": round(times[len(times) // 2] / 1000, 1) if times else None,
                "p90_s": round(times[min(len(times) - 1, int(len(times) * 0.9))] / 1000, 1) if times else None,
                "dau": one("SELECT COUNT(DISTINCT user_id) FROM events WHERE user_id>0 AND ts>=?", day),
                "active": one(f"SELECT COUNT(DISTINCT user_id) FROM events WHERE {ok} AND user_id>0 AND ts>=?", since),
                "events": dict(pairs("SELECT event,COUNT(*) FROM events WHERE ts>=? GROUP BY event", since)),
                "repeat_users": one(
                    f"SELECT COUNT(*) FROM (SELECT user_id FROM events WHERE {ok} AND user_id>0 AND ts>=? "
                    "GROUP BY user_id HAVING COUNT(DISTINCT substr(ts,1,10))>=2)",
                    since,
                ),
                "limit_users": one(
                    "SELECT COUNT(DISTINCT user_id) FROM events WHERE event='limit_hit' AND ts>=?", since
                ),
                "group_downloads": one(f"SELECT COUNT(*) FROM events WHERE {ok} AND chat NOT IN('private','web') AND ts>=?", since),
                "web_files": one(f"SELECT COUNT(*) FROM events WHERE {ok} AND chat='web' AND ts>=?", since),
                "web_guest_files": one(
                    f"SELECT COUNT(*) FROM events WHERE {ok} AND chat='web' AND user_id=0 AND ts>=?", since),
                "payers": one(
                    "SELECT COUNT(DISTINCT user_id) FROM payments WHERE paid_at>=? AND refunded_at IS NULL", since
                ),
                "stars": one(
                    "SELECT COALESCE(SUM(stars),0) FROM payments WHERE paid_at>=? AND refunded_at IS NULL", since
                ),
                "refunds": one("SELECT COUNT(*) FROM payments WHERE refunded_at>=?", since),
                "sales": [
                    (r[0], r[1], r[2])
                    for r in c.execute(
                        "SELECT product,COUNT(*),SUM(stars) FROM payments WHERE paid_at>=? AND refunded_at IS NULL "
                        "GROUP BY product ORDER BY 3 DESC",
                        (since,),
                    )
                ],
                # hypothesis 3: did payers feel the limit or the queue before paying?
                "payers_after_friction": one(
                    "SELECT COUNT(DISTINCT p.user_id) FROM payments p WHERE p.paid_at>=? AND p.refunded_at IS NULL "
                    "AND EXISTS(SELECT 1 FROM events e WHERE e.user_id=p.user_id AND e.ts<p.paid_at "
                    "AND e.event IN('limit_hit','queued','too_large_upsell'))",
                    since,
                ),
                "pro_active": one("SELECT COUNT(*) FROM users WHERE pro_until>?", now().isoformat()),
                "subs_active": one(
                    "SELECT COUNT(*) FROM users WHERE COALESCE(sub_until,pro_until)>? AND auto_renew=1", now().isoformat()),
                "ref_joined": one("SELECT COUNT(*) FROM referrals WHERE created_at>=?", since),
                "ref_rewarded": one("SELECT COUNT(*) FROM referrals WHERE rewarded_at>=?", since),
                "top_fail": pairs(
                    f"SELECT domain,COUNT(*) n FROM events WHERE event IN{FAIL_EVENTS} "
                    "AND ts>=? AND domain!='' GROUP BY domain ORDER BY n DESC LIMIT 5",
                    since,
                ),
                "top_ok": pairs(
                    f"SELECT domain,COUNT(*) n FROM events WHERE {ok} AND ts>=? AND domain!='' "
                    "GROUP BY domain ORDER BY n DESC LIMIT 5",
                    since,
                ),
                # where new users came from and the Stars they have paid since: (source, users, stars)
                "sources": [
                    (r[0], r[1], r[2])
                    for r in c.execute(
                        "SELECT e.domain,COUNT(*),COALESCE(SUM((SELECT SUM(p.stars) FROM payments p "
                        "WHERE p.user_id=e.user_id AND p.refunded_at IS NULL)),0) FROM events e "
                        "WHERE e.event='new_user' AND e.domain!='' AND e.ts>=? GROUP BY e.domain "
                        "ORDER BY 3 DESC,2 DESC LIMIT 10",
                        (since,),
                    )
                ],
                "languages": pairs("SELECT language,COUNT(*) n FROM users GROUP BY language ORDER BY n DESC LIMIT 8"),
                # (id, sponsor, placement, cpm, views in the period); revenue = views / 1000 * cpm
                "ads": [
                    (r[0], r[1], r[2], r[3], r[4])
                    for r in c.execute(
                        f"SELECT a.id,a.sponsor,a.placement,a.cpm_usd,COUNT(*) FROM events e JOIN ads a "
                        f"ON e.domain='ad:'||a.id WHERE e.event IN{AD_EVENTS} AND e.ts>=? GROUP BY a.id ORDER BY 5 DESC",
                        (since,),
                    )
                ],
            }
