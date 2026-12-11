# Baseline audit

Inspected all Python modules, templates, static JS/CSS, installer, Docker files, README and GitHub issue templates (no workflows/tests existed).

- handlers.py combines registration, broadcasts, purchases, providers and fulfillment (~1650 lines). app.py mixes routes, credentials, remote calls and webhooks.
- Synchronous panel SDK and payment API calls block asyncio. Database connections lack timeouts, foreign keys, explicit local identities and transactional business operations; SQL exceptions are swallowed.
- Fulfillment invents random payment IDs, allowing unlimited replay. Payment notifications trust caller metadata. Heleket hashes sorted JSON instead of provider serialization.
- Hardcoded Flask secret and plaintext admin/admin; no CSRF; arbitrary referrer redirects; form saving clears absent fields.
- Shutdown calls nonexistent stop() and status key; scheduler checks wrong status, caches notifications only in RAM and deletes keys on remote absence. Bot close() invokes Telegram API instead of closing HTTP session.
- Trial is race-prone; callback IDs include unrestricted host names; renewal/back callbacks parse unrelated data; nested unknown-message registration; terms agreement does not guard protected routes; malformed channel URLs fail open.
- Trial/purchase represents one remote client on a host, exposes raw credentials and has no durable recovery.
- Installer decides update by nginx config, runs deprecated compose, can misidentify checkout and modifies unrelated system config. Docker bind mounts source and database location is hardcoded.

Preservation baseline: Russian texts, menu/button labels, Flask routes and CSS. Host selection is removed in favor of tariff-to-squad mappings. Existing optional support bot and referral flows are retained.
