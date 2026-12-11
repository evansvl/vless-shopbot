CREATE TABLE shop_checkout_events (
    id character varying(64) NOT NULL,
    checkout_id character varying(64) NOT NULL,
    status character varying(40) NOT NULL,
    received_at timestamp with time zone NOT NULL
);
CREATE TABLE shop_checkouts (
    id character varying(64) NOT NULL,
    provider character varying(32) NOT NULL,
    context character varying(64) NOT NULL,
    amount_minor bigint NOT NULL,
    currency character varying(3) NOT NULL,
    external_id character varying(128),
    url text,
    state character varying(40) NOT NULL,
    review boolean NOT NULL,
    provider_status character varying(40),
    attempts integer NOT NULL,
    next_attempt timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    last_error character varying(100),
    provider_amount bigint,
    provider_currency character varying(3)
);
CREATE TABLE v10_admin_authenticators (
    account_id bigint NOT NULL,
    secret_ciphertext text,
    activated_at timestamp with time zone,
    pending_ciphertext text,
    pending_session_id character varying(64),
    pending_expires_at timestamp with time zone,
    last_totp_step bigint,
    trusted_ip_digest character varying(64),
    trust_verified_at timestamp with time zone,
    CONSTRAINT ck_mfa_active CHECK (((secret_ciphertext IS NULL) = (activated_at IS NULL))),
    CONSTRAINT ck_mfa_pending CHECK ((((pending_ciphertext IS NULL) AND (pending_session_id IS NULL) AND (pending_expires_at IS NULL)) OR ((pending_ciphertext IS NOT NULL) AND (pending_session_id IS NOT NULL) AND (pending_expires_at IS NOT NULL)))),
    CONSTRAINT ck_mfa_trust CHECK (((trusted_ip_digest IS NULL) = (trust_verified_at IS NULL)))
);
CREATE TABLE v11_campaign_visits (
    id character varying(64) NOT NULL,
    campaign_id character varying(100) NOT NULL,
    visitor_hash character varying(64) NOT NULL,
    secret_hash character varying(64) NOT NULL,
    account_id bigint,
    created_at timestamp with time zone NOT NULL,
    last_seen_at timestamp with time zone NOT NULL
);
CREATE TABLE v11_identity_operations (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    session_id character varying(64) NOT NULL,
    kind character varying(32) NOT NULL,
    state character varying(32) NOT NULL,
    old_email character varying(320),
    old_telegram_id bigint,
    new_email character varying(320),
    secret_hash character varying(64),
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    payload json NOT NULL
);
CREATE TABLE v11_notification_deliveries (
    id character varying(64) NOT NULL,
    notification_id character varying(64) NOT NULL,
    channel character varying(20) NOT NULL,
    recipient character varying(512) NOT NULL,
    state character varying(32) NOT NULL,
    attempts integer NOT NULL,
    available_at timestamp with time zone NOT NULL,
    delivered_at timestamp with time zone,
    last_error character varying(100)
);
CREATE TABLE v11_notifications (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    event_key character varying(200) NOT NULL,
    kind character varying(64) NOT NULL,
    title character varying(200) NOT NULL,
    body text NOT NULL,
    severity character varying(20) NOT NULL,
    target character varying(300),
    nodes json NOT NULL,
    actions json NOT NULL,
    created_at timestamp with time zone NOT NULL,
    audience character varying(20) DEFAULT 'account'::character varying NOT NULL
);
CREATE TABLE v11_panel_events (
    id character varying(64) NOT NULL,
    event_key character varying(200) NOT NULL,
    kind character varying(100) NOT NULL,
    panel_user_id bigint,
    subscription_id character varying(64),
    payload json NOT NULL,
    state character varying(32) NOT NULL,
    received_at timestamp with time zone NOT NULL,
    available_at timestamp with time zone NOT NULL,
    attempts integer NOT NULL,
    last_error character varying(100)
);
CREATE TABLE v11_panel_observations (
    id character varying(64) NOT NULL,
    subscription_id character varying(64),
    kind character varying(20) NOT NULL,
    resource_id character varying(100) NOT NULL,
    status character varying(40),
    traffic_bytes bigint,
    traffic_limit_bytes bigint,
    observed_at timestamp with time zone NOT NULL,
    last_error character varying(100),
    payload json NOT NULL
);
CREATE TABLE v11_staff_roles (
    account_id bigint NOT NULL,
    role character varying(20) NOT NULL,
    granted_at timestamp with time zone NOT NULL,
    granted_by bigint,
    CONSTRAINT v11_staff_roles_role_check CHECK (((role)::text = ANY ((ARRAY['owner'::character varying, 'admin'::character varying])::text[])))
);
CREATE TABLE v5_account_aliases (
    old_id bigint NOT NULL,
    canonical_id bigint NOT NULL
);
CREATE SEQUENCE v5_account_aliases_old_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;
ALTER SEQUENCE v5_account_aliases_old_id_seq OWNED BY v5_account_aliases.old_id;
CREATE TABLE v5_accounts (
    id bigint NOT NULL,
    email character varying(320),
    email_verified boolean NOT NULL,
    telegram_id bigint,
    password_hash text,
    credit_balance numeric(24,6) NOT NULL,
    bonus_balance numeric(24,6) NOT NULL,
    bonus_reserved numeric(24,6) NOT NULL,
    referrer_id bigint,
    created_at timestamp with time zone NOT NULL,
    credit_reserved numeric(24,6) DEFAULT '0'::numeric NOT NULL,
    credit_currency character varying(3),
    credit_provenance character varying(40) DEFAULT 'unverified'::character varying NOT NULL,
    legacy_consent json DEFAULT '{}'::json NOT NULL,
    pending_promo json,
    telegram_username character varying(32),
    unlink_warnings integer DEFAULT 0 NOT NULL,
    unlink_warnings_total integer DEFAULT 0 NOT NULL,
    unlink_blocked boolean DEFAULT false NOT NULL,
    telegram_notifications_blocked boolean DEFAULT false NOT NULL
);
CREATE SEQUENCE v5_accounts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;
ALTER SEQUENCE v5_accounts_id_seq OWNED BY v5_accounts.id;
CREATE TABLE v5_agreements (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    subscription_id character varying(64) NOT NULL,
    provider_id character varying(128),
    state character varying(32) NOT NULL,
    consent_amount numeric(18,2) NOT NULL,
    currency character varying(3) NOT NULL,
    consent json NOT NULL,
    next_charge_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE v5_alembic_version (
    version_num character varying(32) NOT NULL
);
CREATE TABLE v5_audit (
    id character varying(64) NOT NULL,
    actor_id bigint,
    action character varying(80) NOT NULL,
    target character varying(200) NOT NULL,
    reason character varying(500) NOT NULL,
    details json NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_bonus_ledger (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    operation character varying(200) NOT NULL,
    amount numeric(24,6) NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_challenges (
    id character varying(64) NOT NULL,
    email character varying(320) NOT NULL,
    digest character varying(64) NOT NULL,
    context character varying(128) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used boolean NOT NULL
);
CREATE TABLE v5_credit_ledger (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    original_account_id bigint NOT NULL,
    operation character varying(200) NOT NULL,
    amount numeric(24,6) NOT NULL,
    currency character varying(3) NOT NULL,
    provenance character varying(40) NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_devices (
    id character varying(64) NOT NULL,
    subscription_id character varying(64) NOT NULL,
    name character varying(200) NOT NULL,
    last_seen_at timestamp with time zone,
    revoked boolean NOT NULL,
    panel_hwid character varying(512),
    generation integer DEFAULT 1 NOT NULL,
    observed_at timestamp with time zone,
    platform character varying(100)
);
CREATE TABLE v5_jobs (
    id character varying(64) NOT NULL,
    key character varying(200) NOT NULL,
    kind character varying(40) NOT NULL,
    account_id bigint,
    payload json NOT NULL,
    state character varying(32) NOT NULL,
    attempts integer NOT NULL,
    available_at timestamp with time zone NOT NULL,
    last_error character varying(100)
);
CREATE TABLE v5_legacy_issues (
    id character varying(64) NOT NULL,
    source_table character varying(80) NOT NULL,
    source_id character varying(128) NOT NULL,
    reason character varying(100) NOT NULL
);
CREATE TABLE v5_legacy_purchases (
    id character varying(64) NOT NULL,
    account_id bigint,
    original_account_id bigint NOT NULL,
    amount numeric(24,6) NOT NULL,
    status character varying(40) NOT NULL,
    item_name text NOT NULL,
    raw_date character varying(64),
    provider character varying(80),
    invoice_id text,
    source character varying(80) NOT NULL
);
CREATE TABLE v5_merge_proofs (
    id character varying(64) NOT NULL,
    source_id bigint NOT NULL,
    target_id bigint NOT NULL,
    secret_hash character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used boolean NOT NULL
);
CREATE TABLE v5_orders (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    quote_id character varying(64) NOT NULL,
    idempotency_key character varying(128) NOT NULL,
    status character varying(40) NOT NULL,
    amount numeric(18,2) NOT NULL,
    currency character varying(3) NOT NULL,
    source character varying(20) NOT NULL,
    environment character varying(30) NOT NULL,
    subscription_id character varying(64),
    created_at timestamp with time zone NOT NULL,
    fulfilled_at timestamp with time zone
);
CREATE TABLE v5_payment_inbox (
    id character varying(64) NOT NULL,
    event_key character varying(200) NOT NULL,
    payload json NOT NULL,
    state character varying(32) NOT NULL,
    created_at timestamp with time zone NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    available_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_error character varying(100)
);
CREATE TABLE v5_payments (
    id character varying(64) NOT NULL,
    provider character varying(32) NOT NULL,
    provider_id character varying(128) NOT NULL,
    terminal character varying(64) NOT NULL,
    environment character varying(30) NOT NULL,
    order_id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    amount numeric(18,2) NOT NULL,
    currency character varying(3) NOT NULL,
    fee numeric(24,8),
    fee_currency character varying(5),
    net_usdt numeric(24,8),
    status character varying(32) NOT NULL,
    paid_at timestamp with time zone NOT NULL,
    original_account_id bigint
);
CREATE TABLE v5_products (
    id character varying(64) NOT NULL,
    code character varying(64) NOT NULL,
    name character varying(200) NOT NULL,
    description text NOT NULL,
    tier_level integer NOT NULL,
    price numeric(18,2) NOT NULL,
    currency character varying(3) NOT NULL,
    included_devices integer NOT NULL,
    extra_device_price numeric(18,2),
    internal_squad_uuid character varying(36),
    available boolean NOT NULL,
    version integer NOT NULL,
    content json NOT NULL,
    presentation json DEFAULT '{}'::json NOT NULL,
    CONSTRAINT v5_products_check CHECK (((price > (0)::numeric) AND (included_devices > 0)))
);
CREATE TABLE v5_promo_uses (
    order_id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    code character varying(40) NOT NULL,
    state character varying(20) NOT NULL
);
CREATE TABLE v5_provider_operations (
    id character varying(64) NOT NULL,
    order_id character varying(64) NOT NULL,
    provider_id character varying(128),
    terminal character varying(64) NOT NULL,
    state character varying(32) NOT NULL,
    request json NOT NULL,
    pay_url text
);
CREATE TABLE v5_quotes (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    subscription_id character varying(64),
    snapshot json NOT NULL,
    expires_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_recurring_attempts (
    id character varying(64) NOT NULL,
    agreement_id character varying(64) NOT NULL,
    cycle_number integer NOT NULL,
    state character varying(32) NOT NULL,
    occurred_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_recurring_cycles (
    id character varying(64) NOT NULL,
    agreement_id character varying(64) NOT NULL,
    cycle_number integer NOT NULL,
    order_id character varying(64) NOT NULL,
    provider_payment_id character varying(128) NOT NULL,
    state character varying(30) NOT NULL
);
CREATE TABLE v5_refunds (
    id character varying(64) NOT NULL,
    payment_id character varying(64) NOT NULL,
    operation_id character varying(128) NOT NULL,
    amount numeric(18,2) NOT NULL,
    occurred_at timestamp with time zone NOT NULL
);
CREATE TABLE v5_security_blocks (
    id character varying(64) NOT NULL,
    context character varying(128) NOT NULL,
    rule character varying(64) NOT NULL,
    count integer NOT NULL,
    threshold integer NOT NULL,
    started_at timestamp with time zone NOT NULL,
    ends_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone
);
CREATE TABLE v5_segments (
    id character varying(64) NOT NULL,
    subscription_id character varying(64) NOT NULL,
    order_id character varying(64),
    product_id character varying(64) NOT NULL,
    starts_at timestamp with time zone NOT NULL,
    ends_at timestamp with time zone NOT NULL,
    devices integer NOT NULL,
    paid_value numeric(18,2) NOT NULL,
    price_basis json NOT NULL,
    kind character varying(30) NOT NULL
);
CREATE TABLE v5_sessions (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    csrf character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    confirmed_at timestamp with time zone NOT NULL,
    mfa_at timestamp with time zone,
    email_confirmed_at timestamp with time zone,
    public_id character varying(64),
    auth_method character varying(32) DEFAULT 'unknown'::character varying NOT NULL,
    created_at timestamp with time zone,
    last_seen_at timestamp with time zone,
    ip_address character varying(64),
    browser_label character varying(200)
);
CREATE TABLE v5_settings (
    key character varying(80) NOT NULL,
    value json NOT NULL
);
CREATE TABLE v5_settlements (
    id character varying(64) NOT NULL,
    payment_id character varying(64) NOT NULL,
    operation_id character varying(200) NOT NULL,
    fee numeric(24,8),
    fee_currency character varying(5),
    net_usdt numeric(24,8),
    occurred_at timestamp with time zone NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    source character varying(32) NOT NULL,
    time_source character varying(32) NOT NULL
);
CREATE TABLE v5_subscriptions (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    product_id character varying(64),
    name character varying(200) NOT NULL,
    status character varying(40) NOT NULL,
    expires_at timestamp with time zone,
    devices_limit integer,
    panel_uuid character varying(64),
    short_uuid character varying(200),
    connection_url text,
    version integer NOT NULL,
    environment character varying(30) NOT NULL,
    panel_user_id bigint
);
CREATE TABLE v6_legal_consents (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    original_account_id bigint NOT NULL,
    document_type character varying(20) NOT NULL,
    document_version character varying(100) NOT NULL,
    document_url text NOT NULL,
    accepted_at timestamp with time zone NOT NULL,
    source character varying(20) NOT NULL,
    context character varying(40) NOT NULL,
    CONSTRAINT v6_legal_consents_check CHECK ((((document_type)::text = ANY ((ARRAY['offer'::character varying, 'privacy'::character varying])::text[])) AND ((source)::text = ANY ((ARRAY['website'::character varying, 'telegram'::character varying])::text[]))))
);
CREATE TABLE v6_promo_claims (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    code character varying(40) NOT NULL,
    segment_id character varying(64) NOT NULL,
    result json NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE v6_refund_reviews (
    id character varying(64) NOT NULL,
    refund_id character varying(64) NOT NULL,
    payment_id character varying(64) NOT NULL,
    segment_id character varying(64),
    state character varying(32) NOT NULL,
    evidence json NOT NULL,
    resolution json NOT NULL,
    created_at timestamp with time zone NOT NULL,
    resolved_at timestamp with time zone
);
CREATE TABLE v9_device_unlinks (
    id character varying(64) NOT NULL,
    account_id bigint NOT NULL,
    original_account_id bigint NOT NULL,
    subscription_id character varying(64) NOT NULL,
    device_id character varying(64) NOT NULL,
    completed_at timestamp with time zone NOT NULL,
    generation integer DEFAULT 1 NOT NULL,
    unlink_mode character varying(16),
    unlink_operation character varying(200),
    device_name character varying(200),
    CONSTRAINT ck_device_unlink_provenance CHECK (((unlink_mode IS NULL) OR (((unlink_mode)::text = ANY ((ARRAY['single'::character varying, 'bulk'::character varying])::text[])) AND (unlink_operation IS NOT NULL))))
);
ALTER TABLE ONLY v5_account_aliases ALTER COLUMN old_id SET DEFAULT nextval('v5_account_aliases_old_id_seq'::regclass);
ALTER TABLE ONLY v5_accounts ALTER COLUMN id SET DEFAULT nextval('v5_accounts_id_seq'::regclass);
INSERT INTO shop_checkout_events (id, checkout_id, status, received_at) VALUES ('0bb594db-8b49-41d1-b9fd-b7caee650f4e', '3f10ee97-5312-46c5-a247-6c40fca285a5', 'paid', '2026-11-30 11:39:48.897041+00');
INSERT INTO shop_checkout_events (id, checkout_id, status, received_at) VALUES ('b9dc774d-f98a-4277-8f3d-5d4835e3e766', '2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'paid', '2026-11-30 11:39:49.522895+00');
INSERT INTO shop_checkout_events (id, checkout_id, status, received_at) VALUES ('59c8fab0-b86e-4c11-bb0c-9288133417f0', '84dfa33d-969a-491d-8af7-7f0436ae75dc', 'paid', '2026-11-30 11:39:49.963711+00');
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('3f10ee97-5312-46c5-a247-6c40fca285a5', 'platega', 'f1dee2c838d9fcb74339af1a541b01637e6f7dc86d84d7c53e8b04343f13d4be', 19900, 'RUB', 'platega-100000004', 'https://pay.example.com/platega/platega-100000004', 'fulfilled', false, 'paid', 0, '2026-11-30 11:40:19.381153+00', '2026-11-30 11:39:48.829065+00', NULL, NULL, NULL);
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'cryptobot', 'e04832dd4414159029195bce8dcd25f05c1ff8fd10c974e7cc513ec395eb0d59', 318288, 'RUB', 'cryptobot-100000005', 'https://pay.example.com/cryptobot/cryptobot-100000005', 'fulfilled', false, 'paid', 0, '2026-11-30 11:40:19.832389+00', '2026-11-30 11:39:49.47828+00', NULL, NULL, NULL);
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('84dfa33d-969a-491d-8af7-7f0436ae75dc', 'heleket', '90fe2d2b238cb3bf7606f87bc155c3ee559d754cf6d89b5841cfa468049e965d', 53730, 'RUB', 'heleket-100000006', 'https://pay.example.com/heleket/heleket-100000006', 'fulfilled', false, 'paid', 0, '2026-11-30 11:40:20.312518+00', '2026-11-30 11:39:49.909368+00', NULL, NULL, NULL);
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('64d06475-cdbd-463b-a7a7-ce285efc54f4', 'platega', 'f1dee2c838d9fcb74339af1a541b01637e6f7dc86d84d7c53e8b04343f13d4be', 101490, 'RUB', 'platega-100000007', 'https://pay.example.com/platega/platega-100000007', 'pending', false, NULL, 0, '2026-11-30 11:40:50.412391+00', '2026-11-30 11:39:50.394317+00', NULL, NULL, NULL);
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('3a89b7eb-7f4c-4ec4-b76c-9c16b042fad2', 'cryptobot', 'e04832dd4414159029195bce8dcd25f05c1ff8fd10c974e7cc513ec395eb0d59', 18905, 'RUB', 'cryptobot-100000008', 'https://pay.example.com/cryptobot/cryptobot-100000008', 'pending', false, NULL, 0, '2026-11-30 11:40:50.524199+00', '2026-11-30 11:39:50.508825+00', NULL, NULL, NULL);
INSERT INTO shop_checkouts (id, provider, context, amount_minor, currency, external_id, url, state, review, provider_status, attempts, next_attempt, created_at, last_error, provider_amount, provider_currency) VALUES ('88edd84f-c981-4154-a0b2-75f9e28327f5', 'heleket', '90fe2d2b238cb3bf7606f87bc155c3ee559d754cf6d89b5841cfa468049e965d', 34900, 'RUB', 'heleket-100000009', 'https://pay.example.com/heleket/heleket-100000009', 'pending', false, NULL, 0, '2026-11-30 11:40:50.631176+00', '2026-11-30 11:39:50.612894+00', NULL, NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('3de27c89-f749-4b31-bdaa-70d0ec5e2476', '0ba6f07a-1a55-4d1a-93a7-47e130c072f1', 'telegram', '100000003', 'pending', 0, '2026-11-30 11:39:48.563006+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('0e758484-1fcc-4585-96a2-cdb4cf9b4e8f', '4aab8059-3b2f-4028-840e-54fafad764f9', 'telegram', '100000004', 'pending', 0, '2026-11-30 11:39:49.150362+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('1292022c-563b-42e6-8ec7-a4a6e9b2f859', '25bc66f8-5e25-48aa-9edf-993881665250', 'telegram', '100000001', 'pending', 0, '2026-11-30 11:39:49.161372+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('2e70dccd-b29b-4b1a-9e9b-077b5ddeaf53', 'a27fca13-b580-43de-a629-301b4c6e3f1a', 'telegram', '100000005', 'pending', 0, '2026-11-30 11:39:49.606675+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('c25273aa-2462-480a-b311-75d4ada47340', 'fa36436c-4306-4d6e-9258-bb72aac4dad0', 'telegram', '100000001', 'pending', 0, '2026-11-30 11:39:49.616662+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('a2837871-6be6-41d4-9ccd-54307cb76235', 'a7b97145-9bcb-4dc8-99d0-a842f06ee7d8', 'telegram', '100000006', 'pending', 0, '2026-11-30 11:39:50.029783+00', NULL, NULL);
INSERT INTO v11_notification_deliveries (id, notification_id, channel, recipient, state, attempts, available_at, delivered_at, last_error) VALUES ('971b44fd-6689-4486-9456-bdecca9d3526', 'd6f1f411-5563-40ca-90d2-6014d297d166', 'telegram', '100000001', 'pending', 0, '2026-11-30 11:39:50.038931+00', NULL, NULL);
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('0ba6f07a-1a55-4d1a-93a7-47e130c072f1', 3, 'grant:admin_op:1:75af3cc9b0d3fa879beee93a679f8fa1dcb101c2', 'gift', 'Вам добавлены дни подписки', 'Добавлено 3 дн. Готовим доступ.', 'info', '/#subscriptions', '[]', '[]', '2026-11-30 11:39:48.559953+00', 'account');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('4aab8059-3b2f-4028-840e-54fafad764f9', 4, 'payment:3f10ee97-5312-46c5-a247-6c40fca285a5', 'payment_received', 'Заказ оплачен', 'Заказ оплачен. Готовим доступ. Статус подписки можно проверить в меню.', 'info', '/#subscriptions', '[]', '[]', '2026-11-30 11:39:49.148923+00', 'account');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('25bc66f8-5e25-48aa-9edf-993881665250', 1, 'sale:3f10ee97-5312-46c5-a247-6c40fca285a5', 'sale', 'Новая покупка!', 'Покупатель: @example_paid_platega (ID: 100000004)
Товар: Подписка: Базовый (30 дн.)
Метод: Platega
Сумма: 199.00 RUB', 'info', '/admin#statistics', '[]', '[]', '2026-11-30 11:39:49.16009+00', 'staff');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('a27fca13-b580-43de-a629-301b4c6e3f1a', 5, 'payment:2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'payment_received', 'Заказ оплачен', 'Заказ оплачен. Готовим доступ. Статус подписки можно проверить в меню.', 'info', '/#subscriptions', '[]', '[]', '2026-11-30 11:39:49.604986+00', 'account');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('fa36436c-4306-4d6e-9258-bb72aac4dad0', 1, 'sale:2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'sale', 'Новая покупка!', 'Покупатель: @example_paid_cryptobot (ID: 100000005)
Товар: Подписка: Семейный (365 дн.)
Метод: CryptoBot
Сумма: 3182.88 RUB', 'info', '/admin#statistics', '[]', '[]', '2026-11-30 11:39:49.614967+00', 'staff');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('a7b97145-9bcb-4dc8-99d0-a842f06ee7d8', 6, 'payment:84dfa33d-969a-491d-8af7-7f0436ae75dc', 'payment_received', 'Заказ оплачен', 'Заказ оплачен. Готовим доступ. Статус подписки можно проверить в меню.', 'info', '/#subscriptions', '[]', '[]', '2026-11-30 11:39:50.028432+00', 'account');
INSERT INTO v11_notifications (id, account_id, event_key, kind, title, body, severity, target, nodes, actions, created_at, audience) VALUES ('d6f1f411-5563-40ca-90d2-6014d297d166', 1, 'sale:84dfa33d-969a-491d-8af7-7f0436ae75dc', 'sale', 'Новая покупка!', 'Покупатель: @example_paid_heleket (ID: 100000006)
Товар: Подписка: Базовый (90 дн.)
Метод: Heleket
Сумма: 537.30 RUB', 'info', '/admin#statistics', '[]', '[]', '2026-11-30 11:39:50.037562+00', 'staff');
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (1, NULL, false, 100000001, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077748+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_owner', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (3, NULL, false, 100000003, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077762+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_trial', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (6, NULL, false, 100000006, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.07777+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_paid_heleket', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (7, NULL, false, 100000007, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077772+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_pending_platega', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (9, NULL, false, 100000009, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077777+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_pending_heleket', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (10, NULL, false, 100000010, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077779+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_banned', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (11, NULL, false, 100000011, NULL, 0.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077781+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_old_trial', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (5, NULL, false, 100000005, NULL, 0.000000, 0.000000, 0.000000, 2, '2026-11-30 11:39:48.077768+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_paid_cryptobot', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (8, NULL, false, 100000008, NULL, 0.000000, 0.000000, 0.000000, 2, '2026-11-30 11:39:48.077775+00', 0.000000, 'RUB', 'application_import', '{}', NULL, 'example_pending_cryptobot', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (4, NULL, false, 100000004, NULL, 250.000000, 0.000000, 0.000000, NULL, '2026-11-30 11:39:48.077765+00', 0.000000, 'RUB', 'owner_adjustment', '{}', NULL, 'example_paid_platega', 0, 0, false, false);
INSERT INTO v5_accounts (id, email, email_verified, telegram_id, password_hash, credit_balance, bonus_balance, bonus_reserved, referrer_id, created_at, credit_reserved, credit_currency, credit_provenance, legacy_consent, pending_promo, telegram_username, unlink_warnings, unlink_warnings_total, unlink_blocked, telegram_notifications_blocked) VALUES (2, NULL, false, 100000002, NULL, 120.500000, 468.290000, 0.000000, NULL, '2026-11-30 11:39:48.077758+00', 0.000000, 'RUB', 'owner_adjustment', '{}', NULL, 'example_referrer', 0, 0, false, false);
INSERT INTO v5_alembic_version (version_num) VALUES ('shop_0023');
INSERT INTO v5_audit (id, actor_id, action, target, reason, details, created_at) VALUES ('5b82010a-5ece-4fa5-9bef-b51dbbed5d5b', 1, 'catalog_create', '058325f8-0259-448c-b9e4-87f73249447b', 'Создание тарифа через панель', '{"before": {}, "after": {"id": "058325f8-0259-448c-b9e4-87f73249447b", "code": "plan_4b284b04fecf27ee94a46ce8712b4e96e28199d7", "name": "\u0411\u0430\u0437\u043e\u0432\u044b\u0439", "description": "\u0414\u0432\u0430 \u0443\u0441\u0442\u0440\u043e\u0439\u0441\u0442\u0432\u0430, \u0431\u0435\u0437\u043b\u0438\u043c\u0438\u0442\u043d\u044b\u0439 \u0442\u0440\u0430\u0444\u0438\u043a.", "tier_level": 1, "currency": "RUB", "included_devices": 2, "version": 1, "available": true, "price": "199", "extra_device_price": null, "content": {}, "semantic_role": "plan_4b284b04fecf27ee94a46ce8712b4e96e28199d7", "visible_landing": true, "visible_bot": true, "sort_order": 1, "highlighted": false, "icon": null, "base_period_days": 30, "periods": [{"days": 30, "months": 1, "discount_percent": "0", "price": "199.00"}, {"days": 90, "months": 3, "discount_percent": "10", "price": "537.30"}, {"days": 180, "months": 6, "discount_percent": "15", "price": "1014.90"}], "eligibility": {"allow_upgrade": true, "allow_downgrade": true}, "extra_device_rules": [], "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000001", "mapping_type": "internal_squad", "recurring_plan_mapping": {}, "presentation_overrides": {"periods": [{"days": 30, "months": 1, "discount_percent": "0"}, {"days": 90, "months": 3, "discount_percent": "10"}, {"days": 180, "months": 6, "discount_percent": "15"}], "base_period_days": 30}}}', '2026-11-30 11:39:48.388617+00');
INSERT INTO v5_audit (id, actor_id, action, target, reason, details, created_at) VALUES ('41170d5b-2149-4e4b-8070-8e915397f3af', 1, 'catalog_create', 'd8da2853-b24f-4c0d-bf2b-5a9c6750dadc', 'Создание тарифа через панель', '{"before": {}, "after": {"id": "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc", "code": "plan_3f759b317471dc2043124fbd045d3b9a9e101d4f", "name": "\u0421\u0435\u043c\u0435\u0439\u043d\u044b\u0439", "description": "\u041f\u044f\u0442\u044c \u0443\u0441\u0442\u0440\u043e\u0439\u0441\u0442\u0432 \u0434\u043b\u044f \u0432\u0441\u0435\u0439 \u0441\u0435\u043c\u044c\u0438.", "tier_level": 2, "currency": "RUB", "included_devices": 5, "version": 1, "available": true, "price": "349", "extra_device_price": null, "content": {}, "semantic_role": "plan_3f759b317471dc2043124fbd045d3b9a9e101d4f", "visible_landing": true, "visible_bot": true, "sort_order": 2, "highlighted": false, "icon": null, "base_period_days": 30, "periods": [{"days": 30, "months": 1, "discount_percent": "0", "price": "349.00"}, {"days": 365, "months": 12, "discount_percent": "20", "price": "3350.40"}], "eligibility": {"allow_upgrade": true, "allow_downgrade": true}, "extra_device_rules": [], "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000002", "mapping_type": "internal_squad", "recurring_plan_mapping": {}, "presentation_overrides": {"periods": [{"days": 30, "months": 1, "discount_percent": "0"}, {"days": 365, "months": 12, "discount_percent": "20"}], "base_period_days": 30}}}', '2026-11-30 11:39:48.437845+00');
INSERT INTO v5_audit (id, actor_id, action, target, reason, details, created_at) VALUES ('51cea783-74b5-4490-931c-a4da981a2780', 1, 'owner_grant', '5fac4cf5-603b-4c6f-aceb-4889953e8480', 'Пробный период по настройкам сервиса', '{"days": 3, "paid_value": "0.00", "idempotency_key_digest": "75af3cc9b0d3fa879beee93a679f8fa1dcb101c2c3d00ddbd1e299f27a0ee0d1"}', '2026-11-30 11:39:48.550761+00');
INSERT INTO v5_audit (id, actor_id, action, target, reason, details, created_at) VALUES ('2d62c754-3651-45ba-875b-877e337f8862', 1, 'credit_adjustment', '4', 'Компенсация за перерыв в работе', '{"before": {"credit_balance": "0.000000", "credit_reserved": "0.000000", "credit_available": "0.00", "credit_currency": "RUB", "credit_provenance": "application_import"}, "after": {"credit_balance": "250.000000", "credit_reserved": "0.000000", "credit_available": "250.00", "credit_currency": "RUB", "credit_provenance": "owner_adjustment"}}', '2026-11-30 11:39:50.676888+00');
INSERT INTO v5_audit (id, actor_id, action, target, reason, details, created_at) VALUES ('9035ccc6-e2d8-44f3-8360-cd4a2db9c06d', 1, 'credit_adjustment', '2', 'Компенсация за перерыв в работе', '{"before": {"credit_balance": "0.000000", "credit_reserved": "0.000000", "credit_available": "0.00", "credit_currency": "RUB", "credit_provenance": "application_import"}, "after": {"credit_balance": "120.500000", "credit_reserved": "0.000000", "credit_available": "120.50", "credit_currency": "RUB", "credit_provenance": "owner_adjustment"}}', '2026-11-30 11:39:50.71221+00');
INSERT INTO v5_bonus_ledger (id, account_id, operation, amount, created_at) VALUES ('4cbf7a3c-7e72-473a-a926-7f128c09ffc9', 2, 'referral_payment:3e44f118-c4fe-428e-9bab-68967d78f663', 318.290000, '2026-11-30 11:39:49.600941+00');
INSERT INTO v5_credit_ledger (id, account_id, original_account_id, operation, amount, currency, provenance, created_at) VALUES ('5e10aebb-5a59-48e3-8ac4-bf453dea526a', 4, 4, 'admin-credit:4:fixture-credit-outage', 250.000000, 'RUB', 'owner_adjustment', '2026-11-30 11:39:50.662059+00');
INSERT INTO v5_credit_ledger (id, account_id, original_account_id, operation, amount, currency, provenance, created_at) VALUES ('d0dd0929-4279-442b-9720-c940807878ba', 2, 2, 'admin-credit:2:fixture-credit-refund', 120.500000, 'RUB', 'owner_adjustment', '2026-11-30 11:39:50.6973+00');
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('c68dd8da-9627-457a-a263-c3e72d63a7e9', 'panel_contact:da759beb27ba81a558c25937a821b8c1947b900878ca0241ce7b6513fa607784', 'panel_contact', 3, '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "environment": "live", "subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "account_id": "3", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "user_id": "1", "uuid": null, "username": "shop__example_trial_100000003_1", "short_uuid": "0b15827403634a4683faf0b01abde240"}, "goal_generation": 1, "goal": {"telegramId": 100000003}, "source_event": "provisioned:36b3a5e9-7e3e-4870-a3bb-5c70ce4a8db2", "attempt": null}', 'pending', 1, '2026-11-30 11:41:48.734768+00', 'provider_unavailable');
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('36b3a5e9-7e3e-4870-a3bb-5c70ce4a8db2', 'owner-grant:admin_op:1:75af3cc9b0d3fa879beee93a679f8fa1dcb101c2', 'provision', 3, '{"subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "expires_at": "2026-12-03T11:39:48.507523+00:00", "active_segment_id": "653b6793-1d7c-4416-a450-4017c9edf8f1", "devices_limit": 2, "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "version": 2, "environment": "live", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000001", "panel_object_type": "internal_squad", "issued_at": "2026-11-30T11:39:48.518139+00:00", "target_origin": "owner", "prior_local_status": "active", "future_paid_segment_ids": [], "desired_subscription_status": "active", "external_squad_uuid": null, "project_prefix": null, "panel_status": "ACTIVE", "owner_grant_marker": "admin_op:1:75af3cc9b0d3fa879beee93a679f8fa1dcb101c2", "owner_segment_id": "653b6793-1d7c-4416-a450-4017c9edf8f1", "panel_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "user_id": "1", "uuid": null, "username": "shop__example_trial_100000003_1", "short_uuid": "0b15827403634a4683faf0b01abde240"}, "panel_create": false, "create_started": false, "lease": "5074400f-a62f-4ab9-8e15-db4e7c4a324c", "applied_target": {"status": "ACTIVE", "expires_at": "2026-12-03T11:39:48.508000+00:00", "devices_limit": 2, "internal_squad_uuids": ["5e6f0a1c-0000-4000-8000-000000000001"]}, "applied_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "user_id": "1", "uuid": null, "username": "shop__example_trial_100000003_1", "short_uuid": "0b15827403634a4683faf0b01abde240"}, "applied_at": "2026-11-30T11:39:48.713354+00:00"}', 'done', 1, '2026-11-30 11:41:48.647538+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('f7f4dee4-c21b-4f8a-9f58-bab9d785772e', 'notify:3f10ee97-5312-46c5-a247-6c40fca285a5', 'notification', 4, '{"order_id": "3f10ee97-5312-46c5-a247-6c40fca285a5", "template": "payment_received"}', 'done', 1, '2026-11-30 11:39:49.145114+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('6448c153-b450-4049-a3e9-72a7cc2d558d', 'provision:3f10ee97-5312-46c5-a247-6c40fca285a5', 'provision', 4, '{"subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "expires_at": "2026-12-30T11:39:48.753752+00:00", "active_segment_id": "4f5f941c-6885-44b0-9cf2-c9ca8735d7b0", "devices_limit": 2, "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "version": 2, "environment": "live", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000001", "panel_object_type": "internal_squad", "issued_at": "2026-11-30T11:39:48.951357+00:00", "target_origin": "paid", "prior_local_status": "active", "future_paid_segment_ids": [], "desired_subscription_status": "active", "external_squad_uuid": null, "project_prefix": null, "panel_status": "ACTIVE", "order_id": "3f10ee97-5312-46c5-a247-6c40fca285a5", "panel_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "user_id": "2", "uuid": null, "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727"}, "panel_create": false, "create_started": false, "lease": "d61895b2-a741-4ff8-8254-db230c5a4023", "creation_intent": {"version": 1, "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "owner_id": "4", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727", "job_id": "6448c153-b450-4049-a3e9-72a7cc2d558d", "order_id": "3f10ee97-5312-46c5-a247-6c40fca285a5", "attempted_at": "2026-11-30T11:39:49.264787+00:00"}, "applied_target": {"status": "ACTIVE", "expires_at": "2026-12-30T11:39:48.754000+00:00", "devices_limit": 2, "internal_squad_uuids": ["5e6f0a1c-0000-4000-8000-000000000001"]}, "applied_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "user_id": "2", "uuid": null, "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727"}, "applied_at": "2026-11-30T11:39:49.314381+00:00"}', 'done', 1, '2026-11-30 11:41:49.242198+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('0a82b56e-0ce1-495b-842a-1bc873d0f602', 'panel_contact:bb525703b337158aedd2162ace01cbf392087711be35be153367330a30b8107d', 'panel_contact', 4, '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "environment": "live", "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "account_id": "4", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "user_id": "2", "uuid": null, "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727"}, "goal_generation": 1, "goal": {"telegramId": 100000004}, "source_event": "provisioned:6448c153-b450-4049-a3e9-72a7cc2d558d", "attempt": null}', 'pending', 1, '2026-11-30 11:41:49.325977+00', 'provider_unavailable');
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('559bee02-dcc7-4300-afae-d71f3559bfb9', 'notify:2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'notification', 5, '{"order_id": "2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb", "template": "payment_received"}', 'done', 1, '2026-11-30 11:39:49.593893+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('bcbfebf8-526d-4453-9f3a-4851067d66ce', 'provision:2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'provision', 5, '{"subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "expires_at": "2027-11-30T11:39:49.401069+00:00", "active_segment_id": "170aa87d-6f12-4d3b-a3dc-a4b66f07779a", "devices_limit": 5, "product_id": "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc", "version": 2, "environment": "live", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000002", "panel_object_type": "internal_squad", "issued_at": "2026-11-30T11:39:49.573636+00:00", "target_origin": "paid", "prior_local_status": "active", "future_paid_segment_ids": [], "desired_subscription_status": "active", "external_squad_uuid": null, "project_prefix": null, "panel_status": "ACTIVE", "order_id": "2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb", "panel_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "user_id": "3", "uuid": null, "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d"}, "panel_create": false, "create_started": false, "lease": "a2811e9c-2a91-4996-bba7-39e95b402537", "creation_intent": {"version": 1, "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "owner_id": "5", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d", "job_id": "bcbfebf8-526d-4453-9f3a-4851067d66ce", "order_id": "2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb", "attempted_at": "2026-11-30T11:39:49.721295+00:00"}, "applied_target": {"status": "ACTIVE", "expires_at": "2027-11-30T11:39:49.402000+00:00", "devices_limit": 5, "internal_squad_uuids": ["5e6f0a1c-0000-4000-8000-000000000002"]}, "applied_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "user_id": "3", "uuid": null, "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d"}, "applied_at": "2026-11-30T11:39:49.767759+00:00"}', 'done', 1, '2026-11-30 11:41:49.695479+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('56a53325-c630-44df-a833-a1d33578eb74', 'panel_contact:601de0e3e49ea2a41b68b7ec0a3461d96b2232c1869255d1d4b17720e2c46558', 'panel_contact', 5, '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "environment": "live", "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "account_id": "5", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "user_id": "3", "uuid": null, "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d"}, "goal_generation": 1, "goal": {"telegramId": 100000005}, "source_event": "provisioned:bcbfebf8-526d-4453-9f3a-4851067d66ce", "attempt": null}', 'pending', 1, '2026-11-30 11:41:49.78491+00', 'provider_unavailable');
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('a7d659ee-9848-4a7c-b281-a9f1201f1a3c', 'provision:84dfa33d-969a-491d-8af7-7f0436ae75dc', 'provision', 6, '{"subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "expires_at": "2027-02-28T11:39:49.855040+00:00", "active_segment_id": "7e586daa-0785-4647-8a30-1e9156577d5f", "devices_limit": 2, "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "version": 2, "environment": "live", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "internal_squad_uuid": "5e6f0a1c-0000-4000-8000-000000000001", "panel_object_type": "internal_squad", "issued_at": "2026-11-30T11:39:49.997579+00:00", "target_origin": "paid", "prior_local_status": "active", "future_paid_segment_ids": [], "desired_subscription_status": "active", "external_squad_uuid": null, "project_prefix": null, "panel_status": "ACTIVE", "order_id": "84dfa33d-969a-491d-8af7-7f0436ae75dc", "panel_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "user_id": "4", "uuid": null, "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125"}, "panel_create": false, "create_started": false, "lease": "cbce3fd4-4305-42b8-b5be-416ded9e830c", "creation_intent": {"version": 1, "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "owner_id": "6", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125", "job_id": "a7d659ee-9848-4a7c-b281-a9f1201f1a3c", "order_id": "84dfa33d-969a-491d-8af7-7f0436ae75dc", "attempted_at": "2026-11-30T11:39:50.185443+00:00"}, "applied_target": {"status": "ACTIVE", "expires_at": "2027-02-28T11:39:49.856000+00:00", "devices_limit": 2, "internal_squad_uuids": ["5e6f0a1c-0000-4000-8000-000000000001"]}, "applied_binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "user_id": "4", "uuid": null, "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125"}, "applied_at": "2026-11-30T11:39:50.235779+00:00"}', 'done', 1, '2026-11-30 11:41:50.158167+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('29d904f7-b023-4d56-aa3c-f47376047593', 'notify:84dfa33d-969a-491d-8af7-7f0436ae75dc', 'notification', 6, '{"order_id": "84dfa33d-969a-491d-8af7-7f0436ae75dc", "template": "payment_received"}', 'done', 1, '2026-11-30 11:39:50.024894+00', NULL);
INSERT INTO v5_jobs (id, key, kind, account_id, payload, state, attempts, available_at, last_error) VALUES ('88e21a14-6cea-44fe-9050-8dd701cce268', 'panel_contact:6285e5ac66212e2831b6018a86d72e0085f62d7aedeb554a715ab1e909d313b1', 'panel_contact', 6, '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "environment": "live", "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "account_id": "6", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "user_id": "4", "uuid": null, "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125"}, "goal_generation": 1, "goal": {"telegramId": 100000006}, "source_event": "provisioned:a7d659ee-9848-4a7c-b281-a9f1201f1a3c", "attempt": null}', 'pending', 1, '2026-11-30 11:41:50.257778+00', 'provider_unavailable');
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('3f10ee97-5312-46c5-a247-6c40fca285a5', 4, '14fd92fb-ee47-4843-84cd-8baa6bfd1610', 'fixture-platega-100000004', 'paid', 199.00, 'RUB', 'site', 'live', '999d344b-db0a-48dd-806e-ff6b7d435b35', '2026-11-30 11:39:48.822035+00', '2026-11-30 11:39:48.942369+00');
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 5, 'e24b7679-6339-451a-81f1-0158fe8bf082', 'fixture-cryptobot-100000005', 'paid', 3182.88, 'RUB', 'site', 'live', '7ea14b6e-b7a9-4945-a582-f1e32af9e285', '2026-11-30 11:39:49.473167+00', '2026-11-30 11:39:49.566313+00');
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('84dfa33d-969a-491d-8af7-7f0436ae75dc', 6, 'abe239b4-6403-45f9-a74f-ffd231c0763e', 'fixture-heleket-100000006', 'paid', 537.30, 'RUB', 'site', 'live', '2121ae0f-eaf9-4cec-9c99-f0528b24fa03', '2026-11-30 11:39:49.905971+00', '2026-11-30 11:39:49.990884+00');
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('64d06475-cdbd-463b-a7a7-ce285efc54f4', 7, 'ffcc6103-24a8-4b5f-bea6-668ee791b179', 'fixture-platega-100000007', 'awaiting_payment', 1014.90, 'RUB', 'site', 'live', NULL, '2026-11-30 11:39:50.388315+00', NULL);
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('3a89b7eb-7f4c-4ec4-b76c-9c16b042fad2', 8, '43e6d38a-53e3-49c3-9c33-be06a4f1406b', 'fixture-cryptobot-100000008', 'awaiting_payment', 189.05, 'RUB', 'site', 'live', NULL, '2026-11-30 11:39:50.503247+00', NULL);
INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount, currency, source, environment, subscription_id, created_at, fulfilled_at) VALUES ('88edd84f-c981-4154-a0b2-75f9e28327f5', 9, '4606c241-9b6e-4019-b19b-668fd5db2da8', 'fixture-heleket-100000009', 'awaiting_payment', 349.00, 'RUB', 'site', 'live', NULL, '2026-11-30 11:39:50.607328+00', NULL);
INSERT INTO v5_payments (id, provider, provider_id, terminal, environment, order_id, account_id, amount, currency, fee, fee_currency, net_usdt, status, paid_at, original_account_id) VALUES ('8fdefb36-e955-4031-9237-b645737a9b12', 'platega', 'platega-100000004', 'f1dee2c838d9fcb74339af1a541b01637e6f7dc86d84d7c53e8b04343f13d4be', 'live', '3f10ee97-5312-46c5-a247-6c40fca285a5', 4, 199.00, 'RUB', NULL, NULL, NULL, 'paid', '2026-11-30 11:39:48.905296+00', 4);
INSERT INTO v5_payments (id, provider, provider_id, terminal, environment, order_id, account_id, amount, currency, fee, fee_currency, net_usdt, status, paid_at, original_account_id) VALUES ('3e44f118-c4fe-428e-9bab-68967d78f663', 'cryptobot', 'cryptobot-100000005', 'e04832dd4414159029195bce8dcd25f05c1ff8fd10c974e7cc513ec395eb0d59', 'live', '2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 5, 3182.88, 'RUB', NULL, NULL, NULL, 'paid', '2026-11-30 11:39:49.5283+00', 5);
INSERT INTO v5_payments (id, provider, provider_id, terminal, environment, order_id, account_id, amount, currency, fee, fee_currency, net_usdt, status, paid_at, original_account_id) VALUES ('922d8434-c9fd-4b8c-bbed-5f7b83938a53', 'heleket', 'heleket-100000006', '90fe2d2b238cb3bf7606f87bc155c3ee559d754cf6d89b5841cfa468049e965d', 'live', '84dfa33d-969a-491d-8af7-7f0436ae75dc', 6, 537.30, 'RUB', NULL, NULL, NULL, 'paid', '2026-11-30 11:39:49.970907+00', 6);
INSERT INTO v5_products (id, code, name, description, tier_level, price, currency, included_devices, extra_device_price, internal_squad_uuid, available, version, content, presentation) VALUES ('058325f8-0259-448c-b9e4-87f73249447b', 'plan_4b284b04fecf27ee94a46ce8712b4e96e28199d7', 'Базовый', 'Два устройства, безлимитный трафик.', 1, 199.00, 'RUB', 2, NULL, '5e6f0a1c-0000-4000-8000-000000000001', true, 1, '{}', '{"periods": [{"days": 30, "months": 1, "discount_percent": "0"}, {"days": 90, "months": 3, "discount_percent": "10"}, {"days": 180, "months": 6, "discount_percent": "15"}], "base_period_days": 30}');
INSERT INTO v5_products (id, code, name, description, tier_level, price, currency, included_devices, extra_device_price, internal_squad_uuid, available, version, content, presentation) VALUES ('d8da2853-b24f-4c0d-bf2b-5a9c6750dadc', 'plan_3f759b317471dc2043124fbd045d3b9a9e101d4f', 'Семейный', 'Пять устройств для всей семьи.', 2, 349.00, 'RUB', 5, NULL, '5e6f0a1c-0000-4000-8000-000000000002', true, 1, '{}', '{"periods": [{"days": 30, "months": 1, "discount_percent": "0"}, {"days": 365, "months": 12, "discount_percent": "20"}], "base_period_days": 30}');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('14fd92fb-ee47-4843-84cd-8baa6bfd1610', 4, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "0.00", "secondary_discount_amount": "0.00", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "platega", "label": "Platega", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "platega", "provider_method": "platega", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "product_version": 1, "product_name": "\u0411\u0430\u0437\u043e\u0432\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "199.00", "device_amount": "0", "device_pricing": null, "discount_amount": "0.00", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "199.00", "currency": "RUB", "resulting_expires_at": "2026-12-30T11:39:48.753752+00:00", "starts_at": "2026-11-30T11:39:48.753752+00:00", "devices_limit": 2, "version": 0, "basis": {"currency": "RUB", "period_days": 30, "months": 1, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "199.00", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "349.00"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [], "near_expiry_renewal_evidence": null, "selected_secondary": null, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "199.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "0.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "199.00"}]}', '2026-11-30 11:49:48.753752+00');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('e24b7679-6339-451a-81f1-0158fe8bf082', 5, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "837.60", "secondary_discount_amount": "167.52", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "cryptobot", "label": "CryptoBot", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "cryptobot", "provider_method": "cryptobot", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc", "product_version": 1, "product_name": "\u0421\u0435\u043c\u0435\u0439\u043d\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "4188.00", "device_amount": "0", "device_pricing": null, "discount_amount": "1005.12", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "3182.88", "currency": "RUB", "resulting_expires_at": "2027-11-30T11:39:49.401069+00:00", "starts_at": "2026-11-30T11:39:49.401069+00:00", "devices_limit": 5, "version": 0, "basis": {"currency": "RUB", "period_days": 365, "months": 12, "products": {"d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "3182.88"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [{"source": "referral_welcome", "percent": "5"}], "near_expiry_renewal_evidence": null, "selected_secondary": {"source": "referral_welcome", "percent": "5"}, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "4188.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "1005.12"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "3182.88"}]}', '2026-11-30 11:49:49.401069+00');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('abe239b4-6403-45f9-a74f-ffd231c0763e', 6, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "59.70", "secondary_discount_amount": "0.00", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "heleket", "label": "Heleket", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "heleket", "provider_method": "heleket", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "product_version": 1, "product_name": "\u0411\u0430\u0437\u043e\u0432\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "597.00", "device_amount": "0", "device_pricing": null, "discount_amount": "59.70", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "537.30", "currency": "RUB", "resulting_expires_at": "2027-02-28T11:39:49.855040+00:00", "starts_at": "2026-11-30T11:39:49.855040+00:00", "devices_limit": 2, "version": 0, "basis": {"currency": "RUB", "period_days": 90, "months": 3, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "537.30", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "942.30"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [], "near_expiry_renewal_evidence": null, "selected_secondary": null, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "597.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "59.70"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "537.30"}]}', '2026-11-30 11:49:49.85504+00');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('ffcc6103-24a8-4b5f-bea6-668ee791b179', 7, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "179.10", "secondary_discount_amount": "0.00", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "platega", "label": "Platega", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "platega", "provider_method": "platega", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "product_version": 1, "product_name": "\u0411\u0430\u0437\u043e\u0432\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "1194.00", "device_amount": "0", "device_pricing": null, "discount_amount": "179.10", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "1014.90", "currency": "RUB", "resulting_expires_at": "2027-05-29T11:39:50.333583+00:00", "starts_at": "2026-11-30T11:39:50.333583+00:00", "devices_limit": 2, "version": 0, "basis": {"currency": "RUB", "period_days": 180, "months": 6, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "1014.90", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "1779.90"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [], "near_expiry_renewal_evidence": null, "selected_secondary": null, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "1194.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "179.10"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "1014.90"}]}', '2026-11-30 11:49:50.333583+00');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('43e6d38a-53e3-49c3-9c33-be06a4f1406b', 8, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "0.00", "secondary_discount_amount": "9.95", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "cryptobot", "label": "CryptoBot", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "cryptobot", "provider_method": "cryptobot", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "product_version": 1, "product_name": "\u0411\u0430\u0437\u043e\u0432\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "199.00", "device_amount": "0", "device_pricing": null, "discount_amount": "9.95", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "189.05", "currency": "RUB", "resulting_expires_at": "2026-12-30T11:39:50.440259+00:00", "starts_at": "2026-11-30T11:39:50.440259+00:00", "devices_limit": 2, "version": 0, "basis": {"currency": "RUB", "period_days": 30, "months": 1, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "189.05", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "331.55"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [{"source": "referral_welcome", "percent": "5"}], "near_expiry_renewal_evidence": null, "selected_secondary": {"source": "referral_welcome", "percent": "5"}, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "199.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "9.95"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "189.05"}]}', '2026-11-30 11:49:50.440259+00');
INSERT INTO v5_quotes (id, account_id, subscription_id, snapshot, expires_at) VALUES ('4606c241-9b6e-4019-b19b-668fd5db2da8', 9, NULL, '{"referral_reward_percent": "10", "period_discount_amount": "0.00", "secondary_discount_amount": "0.00", "promo_discount_amount": "0.00", "promo_reward_amount_rub": null, "payment_method": {"id": "heleket", "label": "Heleket", "discount_percent": "0", "available": true, "unavailable_reason": null}, "payment_method_policy": {"config_hash": "74d89c99a9c49b1ca4ec603244f9160532625099211b803f76e2c052e88b8c73", "version": 1, "provider": "heleket", "provider_method": "heleket", "mapping_contract": "gateway-v1", "minimum_subscription_amount": "0.01"}, "payment_method_discount_amount": "0.00", "minimum_subscription_amount": "0.01", "minimum_external_required": false, "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}, "action": "purchase", "product_id": "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc", "product_version": 1, "product_name": "\u0421\u0435\u043c\u0435\u0439\u043d\u044b\u0439", "product_content_name": null, "subscription_id": null, "base_amount": "349.00", "device_amount": "0", "device_pricing": null, "discount_amount": "0.00", "bonus_amount": "0.00", "credit_amount": "0.00", "credit_currency": null, "total": "349.00", "currency": "RUB", "resulting_expires_at": "2026-12-30T11:39:50.550295+00:00", "starts_at": "2026-11-30T11:39:50.550295+00:00", "devices_limit": 5, "version": 0, "basis": {"currency": "RUB", "period_days": 30, "months": 1, "products": {"d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "349.00"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1"}, "promo_code": null, "promo_terms": null, "promo_activation_id": null, "discount_candidates": [], "near_expiry_renewal_evidence": null, "selected_secondary": null, "breakdown": [{"label": "\u0421\u0442\u043e\u0438\u043c\u043e\u0441\u0442\u044c \u043f\u0435\u0440\u0438\u043e\u0434\u0430", "amount": "349.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430", "amount": "0.00"}, {"label": "\u0421\u043a\u0438\u0434\u043a\u0430 \u0437\u0430 \u0441\u043f\u043e\u0441\u043e\u0431 \u043e\u043f\u043b\u0430\u0442\u044b", "amount": "0.00"}, {"label": "\u0411\u043e\u043d\u0443\u0441\u044b", "amount": "0.00"}, {"label": "\u0414\u0435\u043d\u0435\u0436\u043d\u044b\u0439 \u043e\u0441\u0442\u0430\u0442\u043e\u043a", "amount": "0.00"}, {"label": "\u041a \u043e\u043f\u043b\u0430\u0442\u0435", "amount": "349.00"}]}', '2026-11-30 11:49:50.550295+00');
INSERT INTO v5_security_blocks (id, context, rule, count, threshold, started_at, ends_at, revoked_at) VALUES ('75927f4c-2e52-46fa-abb0-2bd98e209252', 'account:10', 'admin_ban', 1, 1, '2026-11-30 11:39:48.097376+00', '2126-11-06 11:39:48.094504+00', NULL);
INSERT INTO v5_segments (id, subscription_id, order_id, product_id, starts_at, ends_at, devices, paid_value, price_basis, kind) VALUES ('653b6793-1d7c-4416-a450-4017c9edf8f1', '5fac4cf5-603b-4c6f-aceb-4889953e8480', NULL, '058325f8-0259-448c-b9e4-87f73249447b', '2026-11-30 11:39:48.507523+00', '2026-12-03 11:39:48.507523+00', 2, 0.00, '{"currency": "RUB", "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}}', 'owner_gift');
INSERT INTO v5_segments (id, subscription_id, order_id, product_id, starts_at, ends_at, devices, paid_value, price_basis, kind) VALUES ('4f5f941c-6885-44b0-9cf2-c9ca8735d7b0', '999d344b-db0a-48dd-806e-ff6b7d435b35', '3f10ee97-5312-46c5-a247-6c40fca285a5', '058325f8-0259-448c-b9e4-87f73249447b', '2026-11-30 11:39:48.753752+00', '2026-12-30 11:39:48.753752+00', 2, 199.00, '{"currency": "RUB", "period_days": 30, "months": 1, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "199.00", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "349.00"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1", "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}}', 'paid');
INSERT INTO v5_segments (id, subscription_id, order_id, product_id, starts_at, ends_at, devices, paid_value, price_basis, kind) VALUES ('170aa87d-6f12-4d3b-a3dc-a4b66f07779a', '7ea14b6e-b7a9-4945-a582-f1e32af9e285', '2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', 'd8da2853-b24f-4c0d-bf2b-5a9c6750dadc', '2026-11-30 11:39:49.401069+00', '2027-11-30 11:39:49.401069+00', 5, 3182.88, '{"currency": "RUB", "period_days": 365, "months": 12, "products": {"d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "3182.88"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1", "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}}', 'paid');
INSERT INTO v5_segments (id, subscription_id, order_id, product_id, starts_at, ends_at, devices, paid_value, price_basis, kind) VALUES ('7e586daa-0785-4647-8a30-1e9156577d5f', '2121ae0f-eaf9-4cec-9c99-f0528b24fa03', '84dfa33d-969a-491d-8af7-7f0436ae75dc', '058325f8-0259-448c-b9e4-87f73249447b', '2026-11-30 11:39:49.85504+00', '2027-02-28 11:39:49.85504+00', 2, 537.30, '{"currency": "RUB", "period_days": 90, "months": 3, "products": {"058325f8-0259-448c-b9e4-87f73249447b": "537.30", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "942.30"}, "segment_id": null, "device_pricing_included": true, "device_terms": {"058325f8-0259-448c-b9e4-87f73249447b": {"included": 2, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}, "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": {"included": 5, "price": null, "rules": [], "source": "catalog_v9_fixed_monthly"}}, "device_price_factor": "1", "panel_mappings": {"058325f8-0259-448c-b9e4-87f73249447b": "5e6f0a1c-0000-4000-8000-000000000001", "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc": "5e6f0a1c-0000-4000-8000-000000000002"}, "panel_configuration": {}}', 'paid');
INSERT INTO v5_settings (key, value) VALUES ('trial-used:11', '{"source": "previous_application"}');
INSERT INTO v5_settings (key, value) VALUES ('application_instance', '{"id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "source_fingerprint": "0fe3db01dc5d058a83e5095b67357b2a94ead8b7867799cb3dc0d2edb47a68c1", "source": "sqlite-reviewed-empty-commerce"}');
INSERT INTO v5_settings (key, value) VALUES ('recurring', '{"enabled": false}');
INSERT INTO v5_settings (key, value) VALUES ('retention', '{"enabled": false, "days_after_expiry": 30}');
INSERT INTO v5_settings (key, value) VALUES ('periods', '[{"days": 30, "months": "1", "discount_percent": "0"}]');
INSERT INTO v5_settings (key, value) VALUES ('discounts', '{"referrals_enabled": true, "cap": "100", "bonus_cap": "100", "secondary": [], "referral_percent": "10", "referral_welcome": {"enabled": true, "percent": "5"}}');
INSERT INTO v5_settings (key, value) VALUES ('site:panel_login', '{"value": "admin"}');
INSERT INTO v5_settings (key, value) VALUES ('site:trial_enabled', '{"value": "true"}');
INSERT INTO v5_settings (key, value) VALUES ('site:trial_duration_days', '{"value": "3"}');
INSERT INTO v5_settings (key, value) VALUES ('site:enable_referrals', '{"value": "true"}');
INSERT INTO v5_settings (key, value) VALUES ('site:referral_percentage', '{"value": "10"}');
INSERT INTO v5_settings (key, value) VALUES ('site:referral_discount', '{"value": "5"}');
INSERT INTO v5_settings (key, value) VALUES ('site:minimum_withdrawal', '{"value": "100"}');
INSERT INTO v5_settings (key, value) VALUES ('site:force_subscription', '{"value": "false"}');
INSERT INTO v5_settings (key, value) VALUES ('site:android_url', '{"value": "https://example.com/apps/android"}');
INSERT INTO v5_settings (key, value) VALUES ('site:windows_url', '{"value": "https://telegra.ph/Instrukciya-Windows-11-09"}');
INSERT INTO v5_settings (key, value) VALUES ('site:ios_url', '{"value": "https://example.com/apps/ios"}');
INSERT INTO v5_settings (key, value) VALUES ('site:linux_url', '{"value": "https://telegra.ph/Instrukciya-Linux-11-09"}');
INSERT INTO v5_settings (key, value) VALUES ('site:service_name', '{"value": "Example VPN"}');
INSERT INTO v5_settings (key, value) VALUES ('site:telegram_bot_username', '{"value": "example_vpn_bot"}');
INSERT INTO v5_settings (key, value) VALUES ('site:admin_telegram_id', '{"value": "100000001"}');
INSERT INTO v5_settings (key, value) VALUES ('site:remnawave_base_url', '{"value": "https://panel.example.com"}');
INSERT INTO v5_settings (key, value) VALUES ('site:remnawave_subscription_hosts', '{"value": "sub.example.com"}');
INSERT INTO v5_settings (key, value) VALUES ('site:support_user', '{"value": "https://t.me/example_vpn_support"}');
INSERT INTO v5_settings (key, value) VALUES ('site:support_text', '{"value": "\u041f\u0438\u0448\u0438\u0442\u0435 \u0432 \u043f\u043e\u0434\u0434\u0435\u0440\u0436\u043a\u0443 Example VPN, \u043e\u0442\u0432\u0435\u0442\u0438\u043c \u0432 \u0442\u0435\u0447\u0435\u043d\u0438\u0435 \u0434\u043d\u044f."}');
INSERT INTO v5_settings (key, value) VALUES ('site:about_text', '{"value": "Example VPN: \u0441\u0438\u043d\u0442\u0435\u0442\u0438\u0447\u0435\u0441\u043a\u0438\u0439 \u043c\u0430\u0433\u0430\u0437\u0438\u043d \u0434\u043b\u044f \u0442\u0435\u0441\u0442\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u044f."}');
INSERT INTO v5_settings (key, value) VALUES ('site:channel_url', '{"value": "https://t.me/example_vpn_news"}');
INSERT INTO v5_settings (key, value) VALUES ('site:discount_cap', '{"value": "50"}');
INSERT INTO v5_settings (key, value) VALUES ('site:bonus_cap', '{"value": "30"}');
INSERT INTO v5_settings (key, value) VALUES ('site:telegram_custom_emoji', '{"value": "false"}');
INSERT INTO v5_settings (key, value) VALUES ('site:platega_merchant_id', '{"value": "0c0ffee0-0000-4000-8000-000000000001"}');
INSERT INTO v5_settings (key, value) VALUES ('site:heleket_merchant_id', '{"value": "0c0ffee0-0000-4000-8000-000000000002"}');
INSERT INTO v5_settings (key, value) VALUES ('site:cryptobot_environment', '{"value": "testnet"}');
INSERT INTO v5_settings (key, value) VALUES ('telegram_theme', '{"icons": {"catalog": {"custom_emoji_id": "5983399041197675256", "fallback": "\ud83d\udecd"}, "subscriptions": {"custom_emoji_id": "5875462364110787088", "fallback": "\ud83d\uddc2"}, "profile": {"custom_emoji_id": "5771887475421090729", "fallback": "\ud83d\udc64"}, "bonus": {"custom_emoji_id": "6032937473162614352", "fallback": "\ud83d\udd39"}, "stats": {"custom_emoji_id": "5967548335542767952", "fallback": "\ud83d\udd39"}, "help": {"custom_emoji_id": "5886666250158870040", "fallback": "\ud83d\udcac"}, "admin": {"custom_emoji_id": "5877260593903177342", "fallback": "\u2699\ufe0f"}, "referrals": {"custom_emoji_id": "5915556996215476302", "fallback": "\ud83d\udd39"}, "back": {"custom_emoji_id": "5875082500023258804", "fallback": "\u2b05\ufe0f"}, "home": {"custom_emoji_id": "5967822972931542886", "fallback": "\ud83d\udd39"}, "next": {"custom_emoji_id": "6005807101056651268", "fallback": "\ud83d\udd39"}, "bonuses": {"custom_emoji_id": "6032937473162614352", "fallback": "\ud83c\udf81"}, "promo": {"custom_emoji_id": "6032937473162614352", "fallback": "\ud83c\udff7"}, "history": {"custom_emoji_id": "5967548335542767952", "fallback": "\ud83d\udcb3"}, "main": {"custom_emoji_id": "5967822972931542886", "fallback": "\ud83c\udfe0"}, "admin_stats": {"custom_emoji_id": "5967548335542767952", "fallback": "\ud83d\udd39"}, "admin_referrals": {"custom_emoji_id": "5915556996215476302", "fallback": "\ud83d\udd39"}}, "styles": {}}');
INSERT INTO v5_settings (key, value) VALUES ('tariff-save:4b284b04fecf27ee94a46ce8712b4e96e28199d7b25ad193', '{"id": "058325f8-0259-448c-b9e4-87f73249447b"}');
INSERT INTO v5_settings (key, value) VALUES ('tariff-save:3f759b317471dc2043124fbd045d3b9a9e101d4f669586e8', '{"id": "d8da2853-b24f-4c0d-bf2b-5a9c6750dadc"}');
INSERT INTO v5_settings (key, value) VALUES ('trial:3', '{"product_id": "058325f8-0259-448c-b9e4-87f73249447b", "devices": 2, "days": 3}');
INSERT INTO v5_settings (key, value) VALUES ('admin_op:1:75af3cc9b0d3fa879beee93a679f8fa1dcb101c2', '{"request": {"kind": "grant", "target": "3", "product_id": "058325f8-0259-448c-b9e4-87f73249447b", "days": 3, "subscription_id": null, "devices": 2}, "result": {"subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "expires_at": "2026-12-03T11:39:48.507523+00:00", "provisioning_state": "pending"}}');
INSERT INTO v5_settings (key, value) VALUES ('campaign_conversion:3f10ee97-5312-46c5-a247-6c40fca285a5', '{"order_id": "3f10ee97-5312-46c5-a247-6c40fca285a5", "payment_id": "8fdefb36-e955-4031-9237-b645737a9b12", "account_id": "4", "paid_at": "2026-11-30T11:39:48.905296+00:00", "amount": "199", "currency": "RUB", "environment": "live", "first_campaign_id": null, "last_campaign_id": null}');
INSERT INTO v5_settings (key, value) VALUES ('payment_methods', '{"version": 2, "minimum_subscription_amount": "0.01", "methods": [{"id": "platega", "label": "Platega", "provider": "platega", "provider_method": "platega", "discount_percent": "0", "enabled": true, "currencies": ["RUB"], "mapping_contract": "gateway-v1"}, {"id": "cryptobot", "label": "CryptoBot", "provider": "cryptobot", "provider_method": "cryptobot", "discount_percent": "0", "enabled": true, "currencies": ["RUB"], "mapping_contract": "gateway-v1"}, {"id": "telegram_stars", "label": "Telegram Stars", "provider": "telegram_stars", "provider_method": "telegram_stars", "discount_percent": "0", "enabled": true, "currencies": ["RUB"], "mapping_contract": "gateway-v1"}]}');
INSERT INTO v5_settings (key, value) VALUES ('panel_production:5fac4cf5-603b-4c6f-aceb-4889953e8480', '{"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin": "new_project_identity", "contract": "3.4_id", "panel_host": "panel.example.com", "subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "account_id": "3", "environment": "live", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "user_id": "1", "uuid": null, "username": "shop__example_trial_100000003_1", "short_uuid": "0b15827403634a4683faf0b01abde240"}, "connection_url": "https://sub.example.com/0b15827403634a4683faf0b01abde240", "naming": {"version": 1, "prefix": "shop_", "sequence": 1}, "creation_contacts": {"telegramId": 100000003}, "creation_attempt": {"job_id": "36b3a5e9-7e3e-4870-a3bb-5c70ce4a8db2", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "user_id": null, "uuid": null, "username": "shop__example_trial_100000003_1", "short_uuid": "0b15827403634a4683faf0b01abde240"}, "started_at": "2026-11-30T11:39:48.676863+00:00"}}');
INSERT INTO v5_settings (key, value) VALUES ('panel_contact:da759beb27ba81a558c25937a821b8c1947b900878ca0241ce7b6513fa607784', '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "goal_generation": 1}');
INSERT INTO v5_settings (key, value) VALUES ('engagement:5fac4cf5-603b-4c6f-aceb-4889953e8480', '{"version": 1, "subscription_id": "5fac4cf5-603b-4c6f-aceb-4889953e8480", "owner_id": "3", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "user_id": "1", "origin_nonce": "c2806e35775c4062bba4d8bbac1314c0", "created_at": null, "creation_job_id": null, "creation_order_id": null, "ever_connected_at": null, "first_connected_at": null, "known_never_connected": true, "observed_at": "2026-11-30T11:39:48.724857+00:00", "observed_expiry": "2026-12-03T11:39:48.507523+00:00", "observed_status": "ACTIVE", "help_intent_id": null, "connected_intent_id": null, "traffic_intent_cycle": null, "traffic_intent_threshold": null}');
INSERT INTO v5_settings (key, value) VALUES ('site:terms_url', '{"value": "https://example.com/legal/terms"}');
INSERT INTO v5_settings (key, value) VALUES ('site:terms_version', '{"value": "2026-11-01"}');
INSERT INTO v5_settings (key, value) VALUES ('site:privacy_url', '{"value": "https://example.com/legal/privacy"}');
INSERT INTO v5_settings (key, value) VALUES ('site:privacy_version', '{"value": "2026-11-01"}');
INSERT INTO v5_settings (key, value) VALUES ('legal', '{"documents": [{"document_type": "offer", "version": "2026-11-01", "url": "https://example.com/legal/terms"}, {"document_type": "privacy", "version": "2026-11-01", "url": "https://example.com/legal/privacy"}]}');
INSERT INTO v5_settings (key, value) VALUES ('campaign_conversion:84dfa33d-969a-491d-8af7-7f0436ae75dc', '{"order_id": "84dfa33d-969a-491d-8af7-7f0436ae75dc", "payment_id": "922d8434-c9fd-4b8c-bbed-5f7b83938a53", "account_id": "6", "paid_at": "2026-11-30T11:39:49.970907+00:00", "amount": "537.3", "currency": "RUB", "environment": "live", "first_campaign_id": null, "last_campaign_id": null}');
INSERT INTO v5_settings (key, value) VALUES ('panel_production:999d344b-db0a-48dd-806e-ff6b7d435b35', '{"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin": "new_project_identity", "contract": "3.4_id", "panel_host": "panel.example.com", "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "account_id": "4", "environment": "live", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "user_id": "2", "uuid": null, "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727"}, "connection_url": "https://sub.example.com/c970019819674634a8a31d57203da727", "naming": {"version": 1, "prefix": "shop_", "sequence": 1}, "creation_contacts": {"telegramId": 100000004}, "creation_intent": {"version": 1, "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "owner_id": "4", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727", "job_id": "6448c153-b450-4049-a3e9-72a7cc2d558d", "order_id": "3f10ee97-5312-46c5-a247-6c40fca285a5", "attempted_at": "2026-11-30T11:39:49.264787+00:00"}, "creation_attempt": {"job_id": "6448c153-b450-4049-a3e9-72a7cc2d558d", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "user_id": null, "uuid": null, "username": "shop__example_paid_plate_100000004_1", "short_uuid": "c970019819674634a8a31d57203da727"}, "started_at": "2026-11-30T11:39:49.285235+00:00"}}');
INSERT INTO v5_settings (key, value) VALUES ('panel_contact:bb525703b337158aedd2162ace01cbf392087711be35be153367330a30b8107d', '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "goal_generation": 1}');
INSERT INTO v5_settings (key, value) VALUES ('engagement:999d344b-db0a-48dd-806e-ff6b7d435b35', '{"version": 1, "subscription_id": "999d344b-db0a-48dd-806e-ff6b7d435b35", "owner_id": "4", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "user_id": "2", "origin_nonce": "97880110749e406e960c053fdb6dc3ac", "created_at": null, "creation_job_id": null, "creation_order_id": null, "ever_connected_at": null, "first_connected_at": null, "known_never_connected": true, "observed_at": "2026-11-30T11:39:49.320339+00:00", "observed_expiry": "2026-12-30T11:39:48.753752+00:00", "observed_status": "ACTIVE", "help_intent_id": null, "connected_intent_id": null, "traffic_intent_cycle": null, "traffic_intent_threshold": null}');
INSERT INTO v5_settings (key, value) VALUES ('campaign_conversion:2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb', '{"order_id": "2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb", "payment_id": "3e44f118-c4fe-428e-9bab-68967d78f663", "account_id": "5", "paid_at": "2026-11-30T11:39:49.528300+00:00", "amount": "3182.88", "currency": "RUB", "environment": "live", "first_campaign_id": null, "last_campaign_id": null}');
INSERT INTO v5_settings (key, value) VALUES ('panel_contact:601de0e3e49ea2a41b68b7ec0a3461d96b2232c1869255d1d4b17720e2c46558', '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "goal_generation": 1}');
INSERT INTO v5_settings (key, value) VALUES ('panel_production:7ea14b6e-b7a9-4945-a582-f1e32af9e285', '{"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin": "new_project_identity", "contract": "3.4_id", "panel_host": "panel.example.com", "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "account_id": "5", "environment": "live", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "user_id": "3", "uuid": null, "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d"}, "connection_url": "https://sub.example.com/ac7581464d6648aa9f4301e83e75cb9d", "naming": {"version": 1, "prefix": "shop_", "sequence": 1}, "creation_contacts": {"telegramId": 100000005}, "creation_intent": {"version": 1, "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "owner_id": "5", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d", "job_id": "bcbfebf8-526d-4453-9f3a-4851067d66ce", "order_id": "2eab2e5f-9a5d-4bf9-85f2-d6626c669ffb", "attempted_at": "2026-11-30T11:39:49.721295+00:00"}, "creation_attempt": {"job_id": "bcbfebf8-526d-4453-9f3a-4851067d66ce", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "user_id": null, "uuid": null, "username": "shop__example_paid_crypt_100000005_1", "short_uuid": "ac7581464d6648aa9f4301e83e75cb9d"}, "started_at": "2026-11-30T11:39:49.742185+00:00"}}');
INSERT INTO v5_settings (key, value) VALUES ('engagement:7ea14b6e-b7a9-4945-a582-f1e32af9e285', '{"version": 1, "subscription_id": "7ea14b6e-b7a9-4945-a582-f1e32af9e285", "owner_id": "5", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "user_id": "3", "origin_nonce": "b3036fdce39f4921bb7214d104cb50bd", "created_at": null, "creation_job_id": null, "creation_order_id": null, "ever_connected_at": null, "first_connected_at": null, "known_never_connected": true, "observed_at": "2026-11-30T11:39:49.773257+00:00", "observed_expiry": "2027-11-30T11:39:49.401069+00:00", "observed_status": "ACTIVE", "help_intent_id": null, "connected_intent_id": null, "traffic_intent_cycle": null, "traffic_intent_threshold": null}');
INSERT INTO v5_settings (key, value) VALUES ('panel_production:2121ae0f-eaf9-4cec-9c99-f0528b24fa03', '{"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin": "new_project_identity", "contract": "3.4_id", "panel_host": "panel.example.com", "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "account_id": "6", "environment": "live", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "user_id": "4", "uuid": null, "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125"}, "connection_url": "https://sub.example.com/634986abc5d44429b6abe89da7d90125", "naming": {"version": 1, "prefix": "shop_", "sequence": 1}, "creation_contacts": {"telegramId": 100000006}, "creation_intent": {"version": 1, "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "owner_id": "6", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125", "job_id": "a7d659ee-9848-4a7c-b281-a9f1201f1a3c", "order_id": "84dfa33d-969a-491d-8af7-7f0436ae75dc", "attempted_at": "2026-11-30T11:39:50.185443+00:00"}, "creation_attempt": {"job_id": "a7d659ee-9848-4a7c-b281-a9f1201f1a3c", "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "binding": {"scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "generation": 1, "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "user_id": null, "uuid": null, "username": "shop__example_paid_helek_100000006_1", "short_uuid": "634986abc5d44429b6abe89da7d90125"}, "started_at": "2026-11-30T11:39:50.211067+00:00"}}');
INSERT INTO v5_settings (key, value) VALUES ('panel_contact:6285e5ac66212e2831b6018a86d72e0085f62d7aedeb554a715ab1e909d313b1', '{"version": 1, "scope_id": "dd17817a-10b7-470f-bdc2-0e1c7de5c380", "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "goal_generation": 1}');
INSERT INTO v5_settings (key, value) VALUES ('engagement:2121ae0f-eaf9-4cec-9c99-f0528b24fa03', '{"version": 1, "subscription_id": "2121ae0f-eaf9-4cec-9c99-f0528b24fa03", "owner_id": "6", "environment": "live", "contract": "3.4_id", "panel_host": "panel.example.com", "user_id": "4", "origin_nonce": "110a8dbccf3b4a7995076a14af8f7a5a", "created_at": null, "creation_job_id": null, "creation_order_id": null, "ever_connected_at": null, "first_connected_at": null, "known_never_connected": true, "observed_at": "2026-11-30T11:39:50.244264+00:00", "observed_expiry": "2027-02-28T11:39:49.855040+00:00", "observed_status": "ACTIVE", "help_intent_id": null, "connected_intent_id": null, "traffic_intent_cycle": null, "traffic_intent_threshold": null}');
INSERT INTO v5_subscriptions (id, account_id, product_id, name, status, expires_at, devices_limit, panel_uuid, short_uuid, connection_url, version, environment, panel_user_id) VALUES ('5fac4cf5-603b-4c6f-aceb-4889953e8480', 3, '058325f8-0259-448c-b9e4-87f73249447b', 'Моя подписка', 'active', '2026-12-03 11:39:48.507523+00', 2, NULL, '0b15827403634a4683faf0b01abde240', 'https://sub.example.com/0b15827403634a4683faf0b01abde240', 2, 'live', 1);
INSERT INTO v5_subscriptions (id, account_id, product_id, name, status, expires_at, devices_limit, panel_uuid, short_uuid, connection_url, version, environment, panel_user_id) VALUES ('999d344b-db0a-48dd-806e-ff6b7d435b35', 4, '058325f8-0259-448c-b9e4-87f73249447b', 'Моя подписка', 'active', '2026-12-30 11:39:48.753752+00', 2, NULL, 'c970019819674634a8a31d57203da727', 'https://sub.example.com/c970019819674634a8a31d57203da727', 2, 'live', 2);
INSERT INTO v5_subscriptions (id, account_id, product_id, name, status, expires_at, devices_limit, panel_uuid, short_uuid, connection_url, version, environment, panel_user_id) VALUES ('7ea14b6e-b7a9-4945-a582-f1e32af9e285', 5, 'd8da2853-b24f-4c0d-bf2b-5a9c6750dadc', 'Моя подписка', 'active', '2027-11-30 11:39:49.401069+00', 5, NULL, 'ac7581464d6648aa9f4301e83e75cb9d', 'https://sub.example.com/ac7581464d6648aa9f4301e83e75cb9d', 2, 'live', 3);
INSERT INTO v5_subscriptions (id, account_id, product_id, name, status, expires_at, devices_limit, panel_uuid, short_uuid, connection_url, version, environment, panel_user_id) VALUES ('2121ae0f-eaf9-4cec-9c99-f0528b24fa03', 6, '058325f8-0259-448c-b9e4-87f73249447b', 'Моя подписка', 'active', '2027-02-28 11:39:49.85504+00', 2, NULL, '634986abc5d44429b6abe89da7d90125', 'https://sub.example.com/634986abc5d44429b6abe89da7d90125', 2, 'live', 4);
SELECT pg_catalog.setval('v5_account_aliases_old_id_seq', 1, false);
SELECT pg_catalog.setval('v5_accounts_id_seq', 11, true);
ALTER TABLE ONLY shop_checkout_events
    ADD CONSTRAINT shop_checkout_events_checkout_id_status_key UNIQUE (checkout_id, status);
ALTER TABLE ONLY shop_checkout_events
    ADD CONSTRAINT shop_checkout_events_pkey PRIMARY KEY (id);
ALTER TABLE ONLY shop_checkouts
    ADD CONSTRAINT shop_checkouts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY shop_checkouts
    ADD CONSTRAINT shop_checkouts_provider_external_id_key UNIQUE (provider, external_id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT uq_subscription_account UNIQUE (account_id);
ALTER TABLE ONLY v10_admin_authenticators
    ADD CONSTRAINT v10_admin_authenticators_pkey PRIMARY KEY (account_id);
ALTER TABLE ONLY v11_campaign_visits
    ADD CONSTRAINT v11_campaign_visits_campaign_id_visitor_hash_key UNIQUE (campaign_id, visitor_hash);
ALTER TABLE ONLY v11_campaign_visits
    ADD CONSTRAINT v11_campaign_visits_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_campaign_visits
    ADD CONSTRAINT v11_campaign_visits_secret_hash_key UNIQUE (secret_hash);
ALTER TABLE ONLY v11_identity_operations
    ADD CONSTRAINT v11_identity_operations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_notification_deliveries
    ADD CONSTRAINT v11_notification_deliveries_notification_id_channel_recipie_key UNIQUE (notification_id, channel, recipient);
ALTER TABLE ONLY v11_notification_deliveries
    ADD CONSTRAINT v11_notification_deliveries_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_notifications
    ADD CONSTRAINT v11_notifications_account_id_event_key_key UNIQUE (account_id, event_key);
ALTER TABLE ONLY v11_notifications
    ADD CONSTRAINT v11_notifications_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_panel_events
    ADD CONSTRAINT v11_panel_events_event_key_key UNIQUE (event_key);
ALTER TABLE ONLY v11_panel_events
    ADD CONSTRAINT v11_panel_events_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_panel_observations
    ADD CONSTRAINT v11_panel_observations_kind_resource_id_key UNIQUE (kind, resource_id);
ALTER TABLE ONLY v11_panel_observations
    ADD CONSTRAINT v11_panel_observations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v11_staff_roles
    ADD CONSTRAINT v11_staff_roles_pkey PRIMARY KEY (account_id);
ALTER TABLE ONLY v5_account_aliases
    ADD CONSTRAINT v5_account_aliases_pkey PRIMARY KEY (old_id);
ALTER TABLE ONLY v5_accounts
    ADD CONSTRAINT v5_accounts_email_key UNIQUE (email);
ALTER TABLE ONLY v5_accounts
    ADD CONSTRAINT v5_accounts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_accounts
    ADD CONSTRAINT v5_accounts_telegram_id_key UNIQUE (telegram_id);
ALTER TABLE ONLY v5_agreements
    ADD CONSTRAINT v5_agreements_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_agreements
    ADD CONSTRAINT v5_agreements_provider_id_key UNIQUE (provider_id);
ALTER TABLE ONLY v5_alembic_version
    ADD CONSTRAINT v5_alembic_version_pkc PRIMARY KEY (version_num);
ALTER TABLE ONLY v5_audit
    ADD CONSTRAINT v5_audit_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_bonus_ledger
    ADD CONSTRAINT v5_bonus_ledger_operation_key UNIQUE (operation);
ALTER TABLE ONLY v5_bonus_ledger
    ADD CONSTRAINT v5_bonus_ledger_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_challenges
    ADD CONSTRAINT v5_challenges_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_credit_ledger
    ADD CONSTRAINT v5_credit_ledger_operation_key UNIQUE (operation);
ALTER TABLE ONLY v5_credit_ledger
    ADD CONSTRAINT v5_credit_ledger_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_devices
    ADD CONSTRAINT v5_devices_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_devices
    ADD CONSTRAINT v5_devices_subscription_id_panel_hwid_key UNIQUE (subscription_id, panel_hwid);
ALTER TABLE ONLY v5_jobs
    ADD CONSTRAINT v5_jobs_key_key UNIQUE (key);
ALTER TABLE ONLY v5_jobs
    ADD CONSTRAINT v5_jobs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_legacy_issues
    ADD CONSTRAINT v5_legacy_issues_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_legacy_issues
    ADD CONSTRAINT v5_legacy_issues_source_table_source_id_reason_key UNIQUE (source_table, source_id, reason);
ALTER TABLE ONLY v5_legacy_purchases
    ADD CONSTRAINT v5_legacy_purchases_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_merge_proofs
    ADD CONSTRAINT v5_merge_proofs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_account_id_idempotency_key_key UNIQUE (account_id, idempotency_key);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_quote_id_key UNIQUE (quote_id);
ALTER TABLE ONLY v5_payment_inbox
    ADD CONSTRAINT v5_payment_inbox_event_key_key UNIQUE (event_key);
ALTER TABLE ONLY v5_payment_inbox
    ADD CONSTRAINT v5_payment_inbox_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_payments
    ADD CONSTRAINT v5_payments_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_payments
    ADD CONSTRAINT v5_payments_provider_terminal_environment_provider_id_key UNIQUE (provider, terminal, environment, provider_id);
ALTER TABLE ONLY v5_products
    ADD CONSTRAINT v5_products_code_key UNIQUE (code);
ALTER TABLE ONLY v5_products
    ADD CONSTRAINT v5_products_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_promo_uses
    ADD CONSTRAINT v5_promo_uses_pkey PRIMARY KEY (order_id);
ALTER TABLE ONLY v5_provider_operations
    ADD CONSTRAINT v5_provider_operations_order_id_key UNIQUE (order_id);
ALTER TABLE ONLY v5_provider_operations
    ADD CONSTRAINT v5_provider_operations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_provider_operations
    ADD CONSTRAINT v5_provider_operations_provider_id_key UNIQUE (provider_id);
ALTER TABLE ONLY v5_quotes
    ADD CONSTRAINT v5_quotes_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_recurring_attempts
    ADD CONSTRAINT v5_recurring_attempts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_agreement_id_cycle_number_key UNIQUE (agreement_id, cycle_number);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_order_id_key UNIQUE (order_id);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_provider_payment_id_key UNIQUE (provider_payment_id);
ALTER TABLE ONLY v5_refunds
    ADD CONSTRAINT v5_refunds_operation_id_key UNIQUE (operation_id);
ALTER TABLE ONLY v5_refunds
    ADD CONSTRAINT v5_refunds_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_security_blocks
    ADD CONSTRAINT v5_security_blocks_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_segments
    ADD CONSTRAINT v5_segments_order_id_key UNIQUE (order_id);
ALTER TABLE ONLY v5_segments
    ADD CONSTRAINT v5_segments_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_sessions
    ADD CONSTRAINT v5_sessions_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_sessions
    ADD CONSTRAINT v5_sessions_public_id_key UNIQUE (public_id);
ALTER TABLE ONLY v5_settings
    ADD CONSTRAINT v5_settings_pkey PRIMARY KEY (key);
ALTER TABLE ONLY v5_settlements
    ADD CONSTRAINT v5_settlements_operation_id_key UNIQUE (operation_id);
ALTER TABLE ONLY v5_settlements
    ADD CONSTRAINT v5_settlements_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_panel_user_id_key UNIQUE (panel_user_id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_panel_uuid_key UNIQUE (panel_uuid);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_short_uuid_key UNIQUE (short_uuid);
ALTER TABLE ONLY v6_legal_consents
    ADD CONSTRAINT v6_legal_consents_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v6_promo_claims
    ADD CONSTRAINT v6_promo_claims_account_id_code_key UNIQUE (account_id, code);
ALTER TABLE ONLY v6_promo_claims
    ADD CONSTRAINT v6_promo_claims_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v6_promo_claims
    ADD CONSTRAINT v6_promo_claims_segment_id_key UNIQUE (segment_id);
ALTER TABLE ONLY v6_refund_reviews
    ADD CONSTRAINT v6_refund_reviews_pkey PRIMARY KEY (id);
ALTER TABLE ONLY v6_refund_reviews
    ADD CONSTRAINT v6_refund_reviews_refund_id_key UNIQUE (refund_id);
ALTER TABLE ONLY v9_device_unlinks
    ADD CONSTRAINT v9_device_unlinks_device_id_generation_key UNIQUE (device_id, generation);
ALTER TABLE ONLY v9_device_unlinks
    ADD CONSTRAINT v9_device_unlinks_pkey PRIMARY KEY (id);
CREATE INDEX ix_shop_checkout_events_checkout_id ON shop_checkout_events USING btree (checkout_id);
CREATE INDEX ix_shop_checkouts_next_attempt ON shop_checkouts USING btree (next_attempt);
CREATE INDEX ix_shop_checkouts_state ON shop_checkouts USING btree (state);
CREATE INDEX ix_v11_campaign_visits_account_id ON v11_campaign_visits USING btree (account_id);
CREATE INDEX ix_v11_campaign_visits_campaign_id ON v11_campaign_visits USING btree (campaign_id);
CREATE INDEX ix_v11_identity_operations_account_id ON v11_identity_operations USING btree (account_id);
CREATE INDEX ix_v11_notification_deliveries_notification_id ON v11_notification_deliveries USING btree (notification_id);
CREATE INDEX ix_v11_notifications_account_id ON v11_notifications USING btree (account_id);
CREATE INDEX ix_v11_panel_events_panel_user_id ON v11_panel_events USING btree (panel_user_id);
CREATE INDEX ix_v11_panel_events_subscription_id ON v11_panel_events USING btree (subscription_id);
CREATE INDEX ix_v11_panel_observations_subscription_id ON v11_panel_observations USING btree (subscription_id);
CREATE INDEX ix_v5_accounts_telegram_username ON v5_accounts USING btree (telegram_username);
CREATE INDEX ix_v5_bonus_ledger_account_id ON v5_bonus_ledger USING btree (account_id);
CREATE INDEX ix_v5_credit_ledger_account_id ON v5_credit_ledger USING btree (account_id);
CREATE INDEX ix_v5_legacy_purchases_account_id ON v5_legacy_purchases USING btree (account_id);
CREATE INDEX ix_v5_orders_account_id ON v5_orders USING btree (account_id);
CREATE INDEX ix_v5_payments_account_id ON v5_payments USING btree (account_id);
CREATE INDEX ix_v5_promo_uses_account_id ON v5_promo_uses USING btree (account_id);
CREATE INDEX ix_v5_promo_uses_code ON v5_promo_uses USING btree (code);
CREATE INDEX ix_v5_quotes_account_id ON v5_quotes USING btree (account_id);
CREATE INDEX ix_v5_recurring_attempts_agreement_id ON v5_recurring_attempts USING btree (agreement_id);
CREATE INDEX ix_v5_security_blocks_context ON v5_security_blocks USING btree (context);
CREATE INDEX ix_v5_segments_subscription_id ON v5_segments USING btree (subscription_id);
CREATE INDEX ix_v5_sessions_account_id ON v5_sessions USING btree (account_id);
CREATE INDEX ix_v5_settlements_payment_id ON v5_settlements USING btree (payment_id);
CREATE INDEX ix_v5_subscriptions_account_id ON v5_subscriptions USING btree (account_id);
CREATE INDEX ix_v6_legal_consents_account_id ON v6_legal_consents USING btree (account_id);
CREATE INDEX ix_v6_promo_claims_account_id ON v6_promo_claims USING btree (account_id);
CREATE INDEX ix_v6_promo_claims_code ON v6_promo_claims USING btree (code);
CREATE INDEX ix_v6_refund_reviews_payment_id ON v6_refund_reviews USING btree (payment_id);
CREATE INDEX ix_v9_device_unlinks_account_id ON v9_device_unlinks USING btree (account_id);
CREATE UNIQUE INDEX v5_agreements_active_subscription ON v5_agreements USING btree (subscription_id) WHERE ((state)::text <> 'stopped'::text);
ALTER TABLE ONLY shop_checkout_events
    ADD CONSTRAINT shop_checkout_events_checkout_id_fkey FOREIGN KEY (checkout_id) REFERENCES shop_checkouts(id);
ALTER TABLE ONLY shop_checkouts
    ADD CONSTRAINT shop_checkouts_id_fkey FOREIGN KEY (id) REFERENCES v5_orders(id);
ALTER TABLE ONLY v10_admin_authenticators
    ADD CONSTRAINT v10_admin_authenticators_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v11_campaign_visits
    ADD CONSTRAINT v11_campaign_visits_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v11_identity_operations
    ADD CONSTRAINT v11_identity_operations_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v11_notification_deliveries
    ADD CONSTRAINT v11_notification_deliveries_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES v11_notifications(id);
ALTER TABLE ONLY v11_notifications
    ADD CONSTRAINT v11_notifications_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v11_panel_events
    ADD CONSTRAINT v11_panel_events_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v11_panel_observations
    ADD CONSTRAINT v11_panel_observations_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v11_staff_roles
    ADD CONSTRAINT v11_staff_roles_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_account_aliases
    ADD CONSTRAINT v5_account_aliases_canonical_id_fkey FOREIGN KEY (canonical_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_agreements
    ADD CONSTRAINT v5_agreements_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_agreements
    ADD CONSTRAINT v5_agreements_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v5_bonus_ledger
    ADD CONSTRAINT v5_bonus_ledger_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_credit_ledger
    ADD CONSTRAINT v5_credit_ledger_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_devices
    ADD CONSTRAINT v5_devices_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v5_jobs
    ADD CONSTRAINT v5_jobs_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_legacy_purchases
    ADD CONSTRAINT v5_legacy_purchases_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_merge_proofs
    ADD CONSTRAINT v5_merge_proofs_source_id_fkey FOREIGN KEY (source_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_merge_proofs
    ADD CONSTRAINT v5_merge_proofs_target_id_fkey FOREIGN KEY (target_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES v5_quotes(id);
ALTER TABLE ONLY v5_orders
    ADD CONSTRAINT v5_orders_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v5_payments
    ADD CONSTRAINT v5_payments_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_payments
    ADD CONSTRAINT v5_payments_order_id_fkey FOREIGN KEY (order_id) REFERENCES v5_orders(id);
ALTER TABLE ONLY v5_promo_uses
    ADD CONSTRAINT v5_promo_uses_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_promo_uses
    ADD CONSTRAINT v5_promo_uses_order_id_fkey FOREIGN KEY (order_id) REFERENCES v5_orders(id);
ALTER TABLE ONLY v5_provider_operations
    ADD CONSTRAINT v5_provider_operations_order_id_fkey FOREIGN KEY (order_id) REFERENCES v5_orders(id);
ALTER TABLE ONLY v5_quotes
    ADD CONSTRAINT v5_quotes_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_quotes
    ADD CONSTRAINT v5_quotes_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v5_recurring_attempts
    ADD CONSTRAINT v5_recurring_attempts_agreement_id_fkey FOREIGN KEY (agreement_id) REFERENCES v5_agreements(id);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_agreement_id_fkey FOREIGN KEY (agreement_id) REFERENCES v5_agreements(id);
ALTER TABLE ONLY v5_recurring_cycles
    ADD CONSTRAINT v5_recurring_cycles_order_id_fkey FOREIGN KEY (order_id) REFERENCES v5_orders(id);
ALTER TABLE ONLY v5_refunds
    ADD CONSTRAINT v5_refunds_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES v5_payments(id);
ALTER TABLE ONLY v5_segments
    ADD CONSTRAINT v5_segments_product_id_fkey FOREIGN KEY (product_id) REFERENCES v5_products(id);
ALTER TABLE ONLY v5_segments
    ADD CONSTRAINT v5_segments_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
ALTER TABLE ONLY v5_sessions
    ADD CONSTRAINT v5_sessions_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_settlements
    ADD CONSTRAINT v5_settlements_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES v5_payments(id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v5_subscriptions
    ADD CONSTRAINT v5_subscriptions_product_id_fkey FOREIGN KEY (product_id) REFERENCES v5_products(id);
ALTER TABLE ONLY v6_legal_consents
    ADD CONSTRAINT v6_legal_consents_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v6_promo_claims
    ADD CONSTRAINT v6_promo_claims_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v6_promo_claims
    ADD CONSTRAINT v6_promo_claims_segment_id_fkey FOREIGN KEY (segment_id) REFERENCES v5_segments(id);
ALTER TABLE ONLY v6_refund_reviews
    ADD CONSTRAINT v6_refund_reviews_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES v5_payments(id);
ALTER TABLE ONLY v6_refund_reviews
    ADD CONSTRAINT v6_refund_reviews_refund_id_fkey FOREIGN KEY (refund_id) REFERENCES v5_refunds(id);
ALTER TABLE ONLY v6_refund_reviews
    ADD CONSTRAINT v6_refund_reviews_segment_id_fkey FOREIGN KEY (segment_id) REFERENCES v5_segments(id);
ALTER TABLE ONLY v9_device_unlinks
    ADD CONSTRAINT v9_device_unlinks_account_id_fkey FOREIGN KEY (account_id) REFERENCES v5_accounts(id);
ALTER TABLE ONLY v9_device_unlinks
    ADD CONSTRAINT v9_device_unlinks_device_id_fkey FOREIGN KEY (device_id) REFERENCES v5_devices(id);
ALTER TABLE ONLY v9_device_unlinks
    ADD CONSTRAINT v9_device_unlinks_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES v5_subscriptions(id);
