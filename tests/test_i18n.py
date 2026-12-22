import string

from savebox.i18n import SUPPORTED, T, detect_language, t


def fields(text):
    return {f for _, f, _, _ in string.Formatter().parse(text) if f}


def test_every_language_is_complete_and_placeholders_match():
    assert set(T) == set(SUPPORTED)
    for lang, texts in T.items():
        assert set(texts) == set(T["en"]), lang
        for key, text in texts.items():
            assert fields(text) == fields(T["en"][key]), (lang, key)


def test_telegram_length_limits():
    for lang, texts in T.items():
        for key, text in texts.items():
            if key.startswith("btn_"):
                assert len(text) <= 40, (lang, key)
            if key.startswith("c_"):
                assert 1 <= len(text) <= 256, (lang, key)
        assert len(texts["share_text"]) <= 120, lang
        assert len(texts["unsubscribed"]) <= 200, lang  # answerCallbackQuery alert limit


def test_detect_and_fallback():
    assert detect_language("ru-RU") == "ru"
    assert detect_language("pt_BR") == "pt"
    assert detect_language("xx") == "en" and detect_language(None) == "en"
    assert t("zz", "btn_shop") == t("en", "btn_shop")


def test_missing_placeholder_does_not_crash():
    assert "{free}" in t("en", "welcome")
