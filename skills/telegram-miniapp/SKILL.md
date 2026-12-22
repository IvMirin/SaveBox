---
name: telegram-miniapp
description: Use this skill when building or modifying the Telegram Mini App web surface for this project (Phase 1 of docs/WEB_VERSION_PLAN.md) — anything involving Telegram WebApp initData verification, the Mini App frontend, or wiring Mini App requests into the existing bot backend (app/db.py, app/downloader.py, app/payments.py). Do NOT use this for a standalone public website unrelated to Telegram (that's Phase 2, different auth/payment model).
---

# Telegram Mini App

## Когда применять
Только для Фазы 1 из `docs/WEB_VERSION_PLAN.md`: веб-интерфейс, встроенный
в Telegram и запускаемый через кнопку/меню бота. Не для отдельного
публичного сайта — там другая модель auth и платежей (Фаза 2).

## Обязательный Gate перед началом
Применить пять вопросов из раздела 34 `docs/PROJECT_MASTER.md` к
конкретной фиче Mini App, которую собираетесь делать — не ко всей Фазе 1
разом, а к одному узкому изменению за раз.

## Аутентификация — не изобретать заново

Telegram Mini App передаёт `initData` — подписанную строку с данными
пользователя. **Обязательно верифицировать подпись на бэкенде** перед
доверием к любым данным из неё:

```python
import hashlib, hmac
from urllib.parse import parse_qsl

def verify_init_data(init_data: str, bot_token: str) -> dict | None:
    parsed = dict(parse_qsl(init_data))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(
        f"{k}={v}" for k, v in sorted(parsed.items())
    )
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None
    return parsed
```

- Никогда не доверять `user_id`, пришедшему в теле запроса от фронтенда,
  без этой проверки. Источник правды — верифицированный `initData`, не
  параметр из JS.
- `auth_date` в `initData` нужно проверять на свежесть (например, не
  старше 24 часов) — иначе перехваченный `initData` работает вечно.

## Переиспользование бэкенда — не форкать логику

Mini App должен вызывать **те же** `app/db.py`, `app/downloader.py`,
`app/security.py`, что и бот. Не копировать SQL-запросы или SSRF-проверку
в отдельный веб-слой — это гарантированно разойдётся с ботом со временем
и создаст дыру там, где бот уже защищён.

Правильная структура: тонкий HTTP-слой (FastAPI роуты), который вызывает
существующие async-методы `Database`/`Downloader`/`validate_public_url`.
Разница с ботом — только в способе получения `user_id` (verified initData
вместо `message.from_user.id`) и в способе доставки результата (HTTP
response/progress вместо `bot.send_video`).

## Платежи

Telegram Stars работают и внутри Mini App через `Telegram.WebApp.openInvoice()`
на фронтенде — тот же XTR currency, тот же `pre_checkout_query`/
`successful_payment` флоу на бэкенде бота, что уже реализован в
`app/payments.py` и `app/bot.py`. Не вводить отдельную платёжную систему
для Mini App, если параллельно работает бот — это создаёт два источника
истины о PRO-статусе пользователя. `activate_pro()` в `db.py` уже общий.

## Rate limiting и лимиты

`db.reserve_download()` уже центрально считает дневной лимит по
`user_id`. Mini App обязан идти через тот же метод, а не иметь свой
счётчик — иначе пользователь получит два независимых бесплатных лимита
(один через бота, один через Mini App), что напрямую бьёт по unit-экономике
(раздел 32 PROJECT_MASTER.md: «стоимость инфраструктуры не уничтожает
margin» — это гипотеза №9, требующая данных, а двойной лимит эту гипотезу
портит заранее).

## Frontend

- Использовать `window.Telegram.WebApp` API для темы (авто dark/light от
  Telegram), `MainButton`/`BackButton` вместо кастомных навигационных
  элементов — это то, что делает Mini App нативным, а не веб-страницей
  внутри iframe.
- Немного экранов: ввод ссылки → прогресс → результат/ошибка. Не тянуть
  роутер/тяжёлый стейт-менеджер ради трёх состояний.
- Прогресс скачивания: либо polling `GET /jobs/{id}` (переиспользуя
  `jobs` таблицу из `db.py`), либо WebSocket — polling проще и достаточен
  на этом масштабе (принцип «можно ли сделать проще» из Gate).

## Проверка перед тем, как считать фичу готовой

- `initData` верификация имеет тест с валидной и невалидной подписью.
- Повторный запрос с истёкшим `auth_date` отклоняется.
- Скачивание через Mini App корректно списывает тот же дневной лимит,
  что и скачивание через бота (проверить в одном тесте: лимит исчерпан
  через Mini App → бот тоже отказывает, и наоборот).
