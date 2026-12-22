from savebox.bot import format_stats
from savebox.config import Product
from savebox.db import DB


def test_stats_and_format(tmp_path):
    d = DB(str(tmp_path / "x.db"))
    d.ensure_user(1, "en")
    d.ensure_user(2, "ru")
    d.log_event(1, "download_ok", "a.com", "private")
    d.log_event(1, "audio_ok", "a.com", "supergroup")
    d.log_event(1, "cache_hit", "a.com", "private")
    d.log_event(2, "download_fail", "b.com", "private")
    d.log_event(2, "limit_hit", "b.com", "private")
    d.apply_payment(2, "c1", 100, Product("month", 100, days=30))
    d.apply_payment(2, "c2", 25, Product("pack", 25, credits=10))
    s = d.stats(7)
    assert s["users_total"] == 2 and s["group_downloads"] == 1 and s["active"] == 1
    assert s["payers"] == 1 and s["stars"] == 125 and s["pro_active"] == 1 and s["subs_active"] == 0
    assert s["payers_after_friction"] == 1
    assert s["sales"] == [("month", 1, 100), ("pack", 1, 25)]
    assert s["top_fail"] == [("b.com", 1)] and s["top_ok"] == [("a.com", 2)]
    text = format_stats(s)
    assert "success 67%" in text and "125⭐ ≈ $1.62" in text and "from cache 50%" in text


def test_format_stats_on_empty_database(tmp_path):
    assert "success n/a" in format_stats(DB(str(tmp_path / "e.db")).stats(7))
