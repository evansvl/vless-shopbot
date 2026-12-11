# Administration

Telegram uses the core app's screens (`vless_shopbot_core`) and the standalone Telegram admin (`shop_bot/standalone/telegram_admin`), with Redis-backed conversations. Website `/admin`, `/tariffs`, `/users`, `/broadcasts` and `/settings` retain Flask templates/CSS, authentication and CSRF. `port.Web` connects these pages to the same PostgreSQL accounts/products/payments. The customer-facing frontend is Telegram; the website remains administrative.

Website tariff fields map to native product name, description, RUB price, rank, included devices, extra-device price, base period, period discounts and one internal squad. Disabling preserves subscriptions and immutable paid snapshots. UUID request identities and durable markers avoid duplicate new tariffs/campaigns on repeated confirmation; campaign recipients/delivery use native durable jobs/outbox. Native Telegram provides its additional catalog/admin controls without copying another website.

Site settings are `site:*` native Setting rows, with typed environment overrides. Shared native discounts/legal/maintenance settings are updated atomically; secrets are masked and blank inputs preserve existing values. Telegram edits of shared discount/legal policy are reflected by the site's configuration read model. Telegram allowlist removal is effective immediately; configured bot/Remnawave/client changes apply on Stop/Start.

Tests: test_customer_runtime.py exercises real dispatcher/Redis restart, native website routes, shared tariff edits and actual gateway-to-provisioning services on disposable PostgreSQL. Never issue access, reset devices, create invoices or send broadcasts to verify production navigation.
