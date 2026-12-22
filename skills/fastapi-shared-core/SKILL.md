---
name: fastapi-shared-core
description: Use this skill when adding an HTTP/web layer (FastAPI) on top of the existing Telegram bot backend in app/ — for Mini App endpoints, a future public web API, or any HTTP surface that needs to call app/db.py, app/downloader.py, or app/security.py. Ensures the web layer stays a thin wrapper instead of duplicating business logic that already exists and is tested for the bot.
---

# FastAPI поверх существующего ядра

## Принцип: один источник бизнес-логики

`app/db.py`, `app/downloader.py`, `app/security.py`, `app/payments.py`,
`app/i18n.py` уже содержат всю бизнес-логику и уже покрыты тестами
(`tests/test_db.py`, `tests/test_security.py`). Веб-слой — это **только**
HTTP-адаптер над ними. Признак нарушения этого принципа: если в новом
файле веб-роутов появляется SQL-запрос, вызов `subprocess`, или своя
копия проверки URL — стоп, это должно быть вызовом существующего метода.

## Структура

```
app/
  web/
    __init__.py
    server.py        # FastAPI app, роуты — тонкие, без бизнес-логики
    auth.py           # verify_init_data (см. skill telegram-miniapp)
    schemas.py         # pydantic-модели запросов/ответов
```

`server.py` импортирует те же `Database`, `Downloader`, `validate_public_url`,
что и `app/bot.py` — не пересоздаёт их. Если бот и веб-сервер запускаются
в одном процессе, они делят один экземпляр `Database`/`Downloader`. Если
в разных процессах — оба указывают на один и тот же `DATABASE_URL` (SQLite
файл, пока не выполнена миграция на PostgreSQL — см. `db.py`, который
явно требует `sqlite:///` в текущей фазе и кидает `RuntimeError` иначе,
это осознанное ограничение, не баг).

## Очередь задач — переиспользовать, не дублировать

`db.claim_job()` / `db.create_job()` / `db.finish_job()` уже реализуют
атомарную очередь через `UPDATE ... WHERE status='queued'` (защита от
гонки при нескольких воркерах). Веб-роут для запуска скачивания должен
вызывать `db.create_job()` и возвращать `job_id`, а не создавать
параллельный механизм очереди. Обработку задачи по-прежнему делает тот же
`worker_loop()`/`process_job()` из `app/bot.py` — фактически нужно either
(a) вынести `process_job` в общий модуль, откуда его импортируют и бот, и
веб-воркер, либо (b) запускать один и тот же воркер-процесс для обеих
поверхностей. Не писать вторую версию `process_job` для веба.

## Ошибки — те же классы исключений

`DownloadTooLarge`, `DownloadTimedOut`, `DownloadFailed`, `UnsafeURL` уже
определены. HTTP-слой транслирует их в HTTP-статусы (413, 504, 422, 400
соответственно) вместо придумывания новой системы кодов ошибок.

## Пример минимального роута

```python
from fastapi import FastAPI, HTTPException
from ..db import Database
from ..security import validate_public_url, UnsafeURL
from ..config import get_settings

settings = get_settings()
db = Database(settings.database_url)
app = FastAPI()

@app.post("/api/jobs")
async def create_job(payload: JobRequest, user_id: int = Depends(verified_user)):
    if not await db.reserve_download(user_id, settings.free_daily_limit):
        raise HTTPException(429, "daily_limit_reached")
    try:
        url = await validate_public_url(payload.url)
    except UnsafeURL:
        raise HTTPException(400, "unsupported_url")
    job_id = await db.create_job(user_id, chat_id=0, status_message_id=0,
                                   reply_to_message_id=0, url=url)
    return {"job_id": job_id}
```

Обратите внимание: `chat_id`/`status_message_id`/`reply_to_message_id` в
текущей схеме `jobs` таблицы специфичны для Telegram-доставки результата.
Для веб-доставки (просто отдать файл по HTTP) эти поля не нужны, но менять
схему таблицы — отдельное решение уровня LOOP-цикла с собственным Gate,
не менять её мимоходом при первой веб-фиче. Временное решение: писать
нули/заглушки в эти поля для веб-задач и различать способ доставки по
отдельному полю `delivery` (`telegram`/`http`), добавленному явной
миграцией.

## Проверка перед тем, как считать фичу готовой

- Нет ни одного нового SQL-запроса или subprocess-вызова в `app/web/*`.
- Один и тот же дневной лимит блокирует скачивание что через бота, что
  через HTTP API (тест на общий `user_id`).
- Ошибки существующих классов исключений транслируются в осмысленные
  HTTP-статусы, а не в generic 500.
