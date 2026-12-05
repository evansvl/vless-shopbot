# Production deployment

- Host: root@77.221.137.204. Ubuntu, Docker Compose, Python 3.12 application container.
- Public site: https://test.evansvl.ru. Nginx terminates TLS and proxies to 127.0.0.1:3002; the app port is not publicly exposed. The bot container exposes `127.0.0.1:3002->3002/tcp`; `/healthz` returns `{"status":"ok"}` through the public HTTPS site.
- Application root: /opt/vless-shopbot. Active Compose project: vless-shopbot; Compose file: /opt/vless-shopbot/docker-compose.yml. Services are the bot, PostgreSQL, Redis and one-shot migration. Bot container: vless-shopbot-bot-1.
- Deployed application image: `vless-shopbot-bot:release-20261101T0928Z` (also tagged `latest`). It was built from the current local working tree and deployed on 2026-11-01. The matching build context is synced at `/opt/vless-shopbot`; these source changes are not committed or pushed to GitHub. The pre-update rollback image is tagged `vless-shopbot-bot:rollback-20261101T0928Z`, with a PostgreSQL dump in `/opt/vless-shopbot/backups/update-20261101T0928Z/`. Do not run `git pull` against the older public branch or overwrite runtime data when updating this uploaded snapshot.
- Root .env is mode 0600. Panel credentials remain in the root-only deployment credential file; do not copy credentials, tokens or database connection strings into repository memory, logs or chat.
- Root-private rollback snapshot: /opt/vless-shopbot/backups/pre-customer-runtime-20261022T042434Z. It contains the prior SQLite/config/source/image material. The preserved original SQLite database remains available; do not remove or reset it as part of routine upgrades.

## Cutover and current data

The customer runtime is healthy and uses Telegram webhooks. Shop is registered at `https://test.evansvl.ru/telegram-webhook?bot=shop`; the last check showed zero pending updates and no recent Telegram delivery error. Support has no token configured. The reviewed legacy database contained one account and no tariffs, subscriptions, payments, transactions or notification history. Only the account and applicable settings were imported into PostgreSQL. No products or customer access were invented. The original SQLite database and deployment files were preserved in the rollback snapshot.

The administration website has a dashboard layout with a desktop sidebar, runtime controls at the top of the work area, responsive mobile navigation, compact cards, and contained horizontal table scrolling. Existing Start/Stop actions and CSRF forms remain in place. Its new **Юридические документы** section at `/legal-documents` edits the offer and privacy policy with formatted paste, headings, emphasis, lists, quotes and HTTPS links; the public documents are served at `/legal/offer` and `/legal/privacy`. The database was empty for legal content, so clearly marked test placeholders were seeded. Replace them with approved text and bump each version before public launch.

The updated image passed `/healthz`; `/cabinet`, both public legal pages and the new editor assets returned successfully, and the service is healthy on `127.0.0.1:3002`. A 320/360/390/430px phone-width browser check found no horizontal overflow or JavaScript errors on the cabinet. Both legal pages fit a 390px viewport. The one-time Telegram deep-link flow was exercised against Redis for browser binding, approval and atomic one-time consumption. Actual Telegram account authentication was not exercised end-to-end in the phone browser. No invoices, subscriptions, trials, device resets, broadcasts or Remnawave entitlement mutations were triggered.

The runtime presents the native customer/admin Telegram menus and product workflows, with Platega, CryptoBot and Telegram Stars offered for new orders. Stars use the configured RUB-per-Star rate, frozen on each checkout. The database is migrated through `shop_0023`. Heleket callbacks remain only for outstanding legacy invoices. The authorized Telegram user-session helper could not connect because its configured session file is absent in this environment; no new login was attempted, so a live chat visual check remains outstanding.

## Operations

Run from `/opt/vless-shopbot`:

- Inspect service state with `docker compose ps`.
- Read recent application logs with `docker compose logs --tail 100 bot`.
- Restart with `docker compose restart bot`.
- Wait for health after an update with `docker compose up -d --wait --wait-timeout 120`.
- Keep PostgreSQL, Redis, SQLite/archive data and `.env` backups together. Never use `docker compose down -v` during an update.
- Pre-update backups from 2026-11-01 are in `/opt/vless-shopbot/backups/`: source tarball, root-only environment copy, Nginx copies, and a verified PostgreSQL dump. The old bot image tag remains available for rollback.

Do not publish the private deployment backups. The source archive at `/source` is managed separately from this deployment and must be refreshed before describing it as the exact deployed source.
