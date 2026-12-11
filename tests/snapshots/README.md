# Эталон экранов бота

Каждый JSON-файл здесь это один сценарий из `tests/core/screens/scenarios.py`, записанный с ядра
на бэкенде memory: настоящий aiogram Dispatcher, фейковые данные (бот `@example_vpn_bot`, бренд
«Example VPN»), без сети. До строки 3.8 здесь лежали снимки старого бота (этап 0); с 3.8 эталон
пишет ядро, а замороженная копия старых снимков осталась только для каталога текстов
(`tests/core/stage0_snapshots/`).

В запись попадает каждый запрос бота к Telegram за шаг сценария:

- `send` / `edit`: HTML-текст как он уходит в Telegram и клавиатура по рядам;
- кнопка: подпись, затем `callback` (действие меню и `<token N>` вместо случайного токена)
  с `data`, либо `url`, `copy_text` или `web_app`; плюс `style`, если он задан;
- `photo`: имя файла и подпись (QR-код), `invoice`, `answer_callback`.

Часы заморожены на 2026-12-01 09:00 UTC, поэтому «осталось N дней» не плывёт.

## Проверка

```sh
.venv/bin/python -m pytest -q tests/core/screens
SHOPBOT_TEST_PG_BASE_URL=... .venv/bin/python -m pytest -q tests/standalone/screens
```

Отличие падает с путём, значением эталона, значением ядра и полным diff. Отличия standalone
от эталона объявлены в `tests/core/screens/deviations.toml` с `backend = "standalone"`.

## Обновление

Если экран изменён намеренно, эталон переписывает только команда с именами сценариев:

```sh
.venv/bin/python tests/core/screens/update_reference.py main_menu promo
git diff tests/snapshots/
```

Подробности в `tests/core/screens/README.md`, раздел «Обновление эталона».
