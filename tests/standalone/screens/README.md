# Снимки экранов на standalone

Тот же стенд, что `tests/core/screens/` (описание там), на портах standalone и Postgres.
Сценарии, сравнение и `deviations.toml` общие, отступление только для standalone помечается
`backend = "standalone"`.

`StandaloneScreens` (`backend.py`) делает магазин через `StandaloneHarness` с часами на
2026-12-01 09:00 UTC, меняет стандартные тарифы на тарифы снимков, документы на URL снимков
и пишет подписки строками движка.

```sh
SHOPBOT_TEST_PG_BASE_URL=postgresql+psycopg://user:password@127.0.0.1:5432 \
  .venv/bin/python -m pytest -q tests/standalone/screens
```

Без `SHOPBOT_TEST_PG_BASE_URL` всё пропускается. Базы создаются с префиксом
`SHOPBOT_TEST_PG_DB_PREFIX` и удаляются в конце прогона (`tests/standalone/conftest.py`).
