# Repository memory

- Shared customer runtime uses PostgreSQL/Redis; read STATE.md for current behavior and DEPLOYMENT.md for live operations.

- Read ARCHITECTURE.md for boundaries and payment invariants.
- Read PAYMENTS.md for provider API contracts, configuration and reconciliation.
- Read NOTIFICATIONS.md for durable event delivery and signed Remnawave device events.
- Read ADMIN.md for Telegram/web administration, tariff editing and broadcast safety.
- Read TESTING.md for validation.
- Read PRODUCTION_REVIEW.md for crash boundaries, production review fixes and remaining limitations.
- Read DEPLOYMENT.md for the production server, current release and rollback details.
- Read STATE.md for active migration and deployment limitations.
- Package: src/shop_bot; metadata: pyproject.toml; deployment: Dockerfile, docker-compose.yml, install.sh.
