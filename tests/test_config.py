from savebox.config import Settings, load_settings


def test_products_and_discount():
    s = Settings(bot_token="x")
    assert set(s.products) == {"pack", "month", "year"}
    assert s.products["month"].recurring and not s.products["year"].recurring
    assert s.year_discount == 33
    assert "pack" not in Settings(bot_token="x", pack_stars=0).products


def test_cloud_limits_are_clamped(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "x")
    monkeypatch.setenv("FREE_MAX_MB", "500")
    monkeypatch.setenv("PRO_MAX_MB", "2000")
    monkeypatch.delenv("BOT_API_URL", raising=False)
    s = load_settings()
    assert s.free_max_mb == 50 and s.pro_max_mb == 50


def test_local_bot_api_unlocks_large_files_and_old_price_name(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "x")
    monkeypatch.setenv("BOT_API_URL", "http://bot-api:8081/")
    monkeypatch.setenv("PRO_PRICE_STARS", "150")
    for key in ("FREE_MAX_MB", "PRO_MAX_MB", "PRO_MONTH_STARS"):
        monkeypatch.delenv(key, raising=False)
    s = load_settings()
    assert s.bot_api_url == "http://bot-api:8081"
    assert s.free_max_mb == 49 and s.pro_max_mb == 500 and s.pro_month_stars == 150
