import sqlite3
from datetime import timedelta

from savebox.config import Product
from savebox.db import DB, now, parse_dt

MONTH = Product("month", 100, days=30)
YEAR = Product("year", 800, days=365)
PACK = Product("pack", 25, credits=10)

SEPT_SCHEMA = """CREATE TABLE users(user_id INTEGER PRIMARY KEY,language TEXT NOT NULL DEFAULT "en",pro_until TEXT,
daily_count INTEGER NOT NULL DEFAULT 0,daily_date TEXT NOT NULL DEFAULT "",referral_bonus INTEGER NOT NULL DEFAULT 0,
referred_by INTEGER,created_at TEXT NOT NULL);
CREATE TABLE payments(charge_id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,stars INTEGER NOT NULL,paid_at TEXT NOT NULL);
CREATE TABLE referrals(invited_user_id INTEGER PRIMARY KEY,referrer_user_id INTEGER NOT NULL,created_at TEXT NOT NULL);"""


def mk(tmp_path):
    return DB(str(tmp_path / "x.db"))


def test_daily_limit_and_refund(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    assert [d.reserve_download(1, 2) for _ in range(3)] == ["daily", "daily", "limit"]
    d.refund_download(1, "daily")
    assert d.reserve_download(1, 2) == "daily"
    assert d.usage(1, 2)["left"] == 0


def test_unknown_user_cannot_download(tmp_path):
    assert mk(tmp_path).reserve_download(99, 3) == "nouser"


def test_ensure_user_reports_creation(tmp_path):
    d = mk(tmp_path)
    assert d.ensure_user(1, "en") is True
    assert d.ensure_user(1, "ru") is False
    assert d.get_user(1)["language"] == "en"


def test_pro_has_no_daily_limit_but_a_fair_use_cap(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    d.apply_payment(1, "c1", 100, MONTH)
    assert [d.reserve_download(1, 0, 3) for _ in range(4)] == ["pro", "pro", "pro", "cap"]
    d.refund_download(1, "pro")
    assert d.reserve_download(1, 0, 3) == "pro"


def test_payment_is_idempotent_and_extends(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    first = d.apply_payment(1, "c1", 100, MONTH)["until"]
    assert d.apply_payment(1, "c1", 100, MONTH) is None  # same charge delivered twice
    second = d.apply_payment(1, "c2", 800, YEAR)["until"]
    assert second - first == timedelta(days=365)
    assert abs((first - now()) - timedelta(days=30)) < timedelta(minutes=1)


def test_pack_adds_credits_that_are_spent_after_the_daily_quota(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    assert d.apply_payment(1, "p1", 25, PACK) == {"kind": "credits", "bonus": 10}
    assert d.reserve_download(1, 1) == "daily"
    assert d.reserve_download(1, 1) == "bonus"
    assert d.usage(1, 1) == {"pro": False, "pro_until": None, "auto_renew": False, "sub_until": None, "left": 0, "bonus": 9}
    d.refund_download(1, "bonus")
    assert d.usage(1, 1)["bonus"] == 10


def test_subscription_uses_telegram_expiry_and_sets_auto_renew(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    expires = now() + timedelta(days=30)
    sub = Product("month", 100, days=30, recurring=True)
    assert d.apply_payment(1, "s1", 100, sub, expires)["until"] == expires
    assert d.usage(1, 3)["auto_renew"] is True
    renewed = expires + timedelta(days=30)
    assert d.apply_payment(1, "s2", 100, sub, renewed)["until"] == renewed  # renewal does not stack twice
    assert d.expiring(40) == []  # subscriptions are never reminded


def test_refund_takes_back_what_was_granted(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    d.apply_payment(1, "c1", 100, MONTH)
    d.apply_payment(1, "p1", 25, PACK)
    assert d.mark_refunded("c1") is True and d.mark_refunded("c1") is False
    assert not d.is_pro(1)
    assert d.mark_refunded("p1") and d.get_user(1)["bonus_credits"] == 0
    assert d.mark_refunded("nope") is False
    assert d.stats(7)["stars"] == 0 and d.stats(7)["refunds"] == 2


def test_grant_pro(tmp_path):
    d = mk(tmp_path)
    assert d.grant_pro(5, 7) is None
    d.ensure_user(5, "en")
    assert d.grant_pro(5, 7) > now() and d.is_pro(5)


def test_expiry_reminder_once_per_expiry(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    d.ensure_user(2, "en")
    d.grant_pro(1, 2)   # ends in 2 days -> remind
    d.grant_pro(2, 20)  # too far
    rows = d.expiring(3)
    assert [r["user_id"] for r in rows] == [1]
    d.mark_reminded(1, rows[0]["pro_until"])
    assert d.expiring(3) == []
    d.grant_pro(1, 0 + 1)  # extended, still inside the window -> new reminder allowed
    assert [r["user_id"] for r in d.expiring(5)] == [1]


def test_referral_pays_only_after_first_success(tmp_path):
    d = mk(tmp_path)
    d.ensure_user(1, "en")
    d.ensure_user(2, "en")
    assert d.add_referral(2, 1)
    assert d.get_user(1)["bonus_credits"] == 0  # nothing at /start
    assert d.record_success(2, 1, 10) == 1
    assert d.get_user(1)["bonus_credits"] == 1 and d.get_user(2)["bonus_credits"] == 1
    assert d.record_success(2, 1, 10) is None  # paid once


def test_referral_abuse_blocked(tmp_path):
    d = mk(tmp_path)
    for u in (1, 2, 3):
        d.ensure_user(u, "en")
    assert not d.add_referral(1, 1)          # self
    assert not d.add_referral(2, 999)        # unknown referrer
    assert d.add_referral(2, 1)
    assert not d.add_referral(2, 3)          # already referred
    assert not d.add_referral(1, 2)          # A<->B loop


def test_cache_roundtrip_and_prune(tmp_path):
    d = mk(tmp_path)
    d.cache_put("k", "FILE", "video", "Title")
    assert d.cache_get("k", 30)["file_id"] == "FILE"
    assert d.cache_get("k", 0) is None and d.cache_get("other", 30) is None
    d.cache_drop("k")
    assert d.cache_get("k", 30) is None
    d.cache_put("k", "FILE", "video", "Title")
    d.log_event(1, "download_ok")
    d.prune(-1, -1)
    assert d.cache_get("k", 30) is None and d.stats(7)["events"] == {}


def test_upgrade_from_the_2026_09_database(tmp_path):
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.executescript(SEPT_SCHEMA)
    until = (now() + timedelta(days=5)).isoformat()
    c.execute("INSERT INTO users VALUES(1,'ru',?,2,'2026-09-18',3,NULL,'2026-09-01T00:00:00+00:00')", (until,))
    c.execute("INSERT INTO payments VALUES('old',1,100,'2026-09-10T00:00:00+00:00')")
    c.execute("INSERT INTO referrals VALUES(2,1,'2026-09-11T00:00:00+00:00')")
    c.commit()
    c.close()
    d = DB(path)
    u = d.get_user(1)
    assert u["bonus_credits"] == 3 and u["language"] == "ru" and d.is_pro(1)
    assert d.get_payment("old")["product"] == ""
    assert d.apply_payment(1, "new", 25, PACK)["bonus"] == 13
    assert d.record_success(2, 1, 10) is None  # old referral was already paid
    DB(path)  # second start is a no-op
    assert parse_dt(d.get_user(1)["pro_until"]) > now()
