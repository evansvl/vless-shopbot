# Notification and conversation boundaries

The Telegram payment-history, server-news and notification-inbox screens are removed. Promo and FAQ buttons use the existing Sunrise custom emoji IDs, merged into saved themes without overwriting customized icons. Aiogram button styles remain; an explicit emoji rejection permits the existing iconless fallback.

NotificationService persists outgoing Notification/NotificationDelivery records in PostgreSQL. Payment, device, and administrative events enqueue in the same local transaction as their business operation. Delivery claims commit before HTTP; completed results persist; expired in-flight/ambiguous results become review. Telegram delivery is not exactly once, and ambiguous sends are not blindly retried. Native owner alerts retain durable claim semantics and run only while the Shop webhook is active; normal queued deliveries have an independent worker. The `/notifications` web route and inbox read-state UI are removed; event/outbox records remain for delivery and audit.

Server-news chronology, its ephemeral `node_news:*` settings, and the unused browser-push channel are removed. Migration `shop_0022` drops browser-push credentials/preferences and the obsolete notification `read_at` marker, cancels pending browser deliveries, and preserves notification rows plus Telegram/email delivery history.

The Remnawave endpoint passes exact raw bytes and signature to native PanelEvents. Numeric remote identity must match proven local ownership. Normalized event deduplication and notices commit transactionally. Webhooks do not grant access or reset devices. Sender hookup still requires configuration on the separate panel; no live device event/reset is used in production verification. External bulk resets may emit no event, so no complete external bulk-reset guarantee is made.

Redis persists menu generations, action tokens and drafts; every handler restores owner-scoped state before action and rechecks authorization. Per-user serialization and durable business identities make repeated callbacks/restarts safe. Redis loss can lose navigation but does not erase payment/accounting history.

See test_customer_runtime.py for dispatcher restart, removed-route and configured-theme tests; test_notification_system.py and test_notifications_recovery.py cover durable outgoing event delivery; test_port_conversations.py covers state outages/replays and native production tests for ownership/event behavior. Legacy SQLite notification/crash tests cover only the sender/outbox; they are not an inbox.
