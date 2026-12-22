---
name: savebox-platform-watch
description: Use before any SaveBox release and whenever Telegram announces bot changes - checks Bot API changelog, aiogram version and platform news, and decides what SaveBox adopts, ignores or must migrate.
---

# SaveBox: контроль изменений платформы Telegram

## Зачем
Telegram выпускает Bot API примерно раз в 1–2 месяца и иногда ломает типы (10.5: `getMe` → `BotFullInfo`). Пропуск релиза = падение бота или упущенный канал роста. Новинка ≠ задача: берём только то, что двигает «ссылка → файл → повтор → оплата».

## Источники (только официальные + PyPI)
1. Bot API changelog — `core.telegram.org/bots/api-changelog` (есть `.md`-версия). Если прямой fetch запрещён — сначала WebSearch «Telegram Bot API changelog <месяц год>», затем fetch результата.
2. aiogram на PyPI — какая версия поддерживает последний Bot API.
3. Новости платформы (блог Telegram, @BotNews) — анонсы, которых ещё нет в API.
4. Telegram Stars / ToS для разработчиков — при любых изменениях оплат.

## Процедура
1. Записать текущие версии: Bot API в changelog, aiogram в requirements, yt-dlp.
2. Для каждого релиза после последней проверки выписать пункты, которые касаются: отправки файлов и лимитов; оплат Stars и подписок; групп, guest/inline mode, privacy; типов, которые использует код (breaking).
3. Каждому пункту — решение: **берём** / **не берём (почему)** / **миграция обязательна**. Критерий «берём»: измеримое влияние на revenue, retention, PRO-конверсию или привлечение, при сопоставимой сложности.
4. Для «берём»: флаг в конфиге, метрика, порог отката — в Project_Master (правило владельца).
5. Обновить `docs/platform/TELEGRAM_PLATFORM_<ГГГГ-ММ>.md`: таблица «дата / что / для SaveBox», раздел «Что не подтверждено».
6. Сбор фактов (шаги 1–2) можно отдать Haiku; решения (3–4) — только лидер.

## Зафиксированные решения (перепроверять, не верить вслепую)
- Telegram Serverless (публичный запуск 2026-12-02): не подходит загрузчику — только JS, без ФС и бинарников, ответы ≤ ~30 МБ.
- HTML-виджеты (10.4): ограничены для обычных ботов с 2026-11-15.
- Guest mode, setMySettings, эфемерные ответы в группах: приняты, пакет `savebox/platform10/` и `App.notice` (2026-12-04, aiogram 3.34.0 / Bot API 10.5).
- Облачный Bot API: загрузка от бота до 50 МБ; больше — только Local Bot API Server.

## Красные флаги
- Утверждение «поддерживается» без ссылки на changelog/документацию.
- Апгрейд aiogram без прогона всех тестов и поиска ломающих изменений в его changelog.
- Новинка добавлена «потому что вышла», без метрики и порога отката.
