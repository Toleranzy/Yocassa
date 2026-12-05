CREATE TABLE businesses (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    currency TEXT NOT NULL CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
    settings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(settings_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (id, currency)
) STRICT;

CREATE TABLE business_chats (
    business_id TEXT NOT NULL REFERENCES businesses (id),
    telegram_chat_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    linked_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (business_id, telegram_chat_id)
) STRICT;

CREATE UNIQUE INDEX one_active_business_per_chat
    ON business_chats (telegram_chat_id) WHERE enabled = 1;

CREATE TABLE users (
    telegram_user_id INTEGER PRIMARY KEY,
    username TEXT,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE business_members (
    business_id TEXT NOT NULL REFERENCES businesses (id),
    telegram_user_id INTEGER NOT NULL REFERENCES users (telegram_user_id),
    role TEXT NOT NULL CHECK (role IN ('owner', 'manager', 'participant')),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    PRIMARY KEY (business_id, telegram_user_id)
) STRICT;

CREATE TABLE business_secrets (
    business_id TEXT NOT NULL REFERENCES businesses (id),
    name TEXT NOT NULL,
    secret_ref TEXT NOT NULL CHECK (length(trim(secret_ref)) > 0),
    PRIMARY KEY (business_id, name)
) STRICT;

CREATE TABLE catalog_items (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    sku TEXT NOT NULL CHECK (length(trim(sku)) > 0),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    description TEXT NOT NULL DEFAULT '',
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor >= 0),
    currency TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    PRIMARY KEY (business_id, id),
    UNIQUE (business_id, sku),
    FOREIGN KEY (business_id, currency) REFERENCES businesses (id, currency)
) STRICT;

CREATE INDEX active_catalog_names ON catalog_items (business_id, name, sku) WHERE active = 1;

CREATE TABLE orders (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'collecting', 'awaiting_confirmation', 'confirmed', 'partially_paid', 'paid', 'cancelled')
    ),
    total_minor INTEGER NOT NULL CHECK (total_minor >= 0),
    currency TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (business_id, id),
    UNIQUE (business_id, id, chat_id),
    UNIQUE (business_id, id, currency),
    FOREIGN KEY (business_id, currency) REFERENCES businesses (id, currency),
    FOREIGN KEY (business_id, chat_id) REFERENCES business_chats (business_id, telegram_chat_id),
    FOREIGN KEY (business_id, created_by) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;

CREATE UNIQUE INDEX one_active_order_per_chat ON orders (business_id, chat_id)
    WHERE status NOT IN ('paid', 'cancelled');

CREATE TABLE participants (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'invoiced', 'partially_paid', 'paid', 'cancelled',
                   'refund_pending', 'partially_refunded', 'refunded')
    ),
    PRIMARY KEY (business_id, order_id, telegram_user_id),
    FOREIGN KEY (business_id, order_id) REFERENCES orders (business_id, id),
    FOREIGN KEY (business_id, telegram_user_id) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;

CREATE TABLE order_items (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    id TEXT NOT NULL,
    catalog_item_id TEXT NOT NULL,
    beneficiary_id INTEGER NOT NULL,
    name_snapshot TEXT NOT NULL,
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor >= 0),
    currency TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    notes TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (business_id, order_id, id),
    FOREIGN KEY (business_id, order_id, currency) REFERENCES orders (business_id, id, currency),
    FOREIGN KEY (business_id, catalog_item_id) REFERENCES catalog_items (business_id, id),
    FOREIGN KEY (business_id, order_id, beneficiary_id)
        REFERENCES participants (business_id, order_id, telegram_user_id)
) STRICT;

CREATE INDEX order_items_catalog_fk ON order_items (business_id, catalog_item_id);
CREATE INDEX order_items_beneficiary_fk ON order_items (business_id, order_id, beneficiary_id);

CREATE TABLE allocations (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    id TEXT NOT NULL,
    order_item_id TEXT NOT NULL,
    beneficiary_id INTEGER NOT NULL,
    payer_id INTEGER NOT NULL,
    amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (business_id, order_id, id),
    FOREIGN KEY (business_id, order_id, order_item_id) REFERENCES order_items (business_id, order_id, id),
    FOREIGN KEY (business_id, order_id, beneficiary_id)
        REFERENCES participants (business_id, order_id, telegram_user_id),
    FOREIGN KEY (business_id, payer_id) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;

CREATE INDEX allocations_item_fk ON allocations (business_id, order_id, order_item_id);
CREATE INDEX allocations_beneficiary_fk ON allocations (business_id, order_id, beneficiary_id);

CREATE TABLE payments (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    id TEXT NOT NULL,
    payer_id INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('mock', 'mcp')),
    connection_ref TEXT NOT NULL,
    provider_payment_id TEXT,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    currency TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('creating', 'pending', 'succeeded', 'canceled', 'expired', 'partially_refunded', 'refunded')
    ),
    confirmation_url TEXT,
    expires_at TEXT,
    idempotency_key TEXT NOT NULL,
    PRIMARY KEY (business_id, id),
    UNIQUE (business_id, order_id, id),
    UNIQUE (business_id, mode, connection_ref, provider_payment_id),
    UNIQUE (business_id, idempotency_key),
    FOREIGN KEY (business_id, order_id, currency) REFERENCES orders (business_id, id, currency),
    FOREIGN KEY (business_id, payer_id) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;

CREATE TABLE payment_allocations (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    released_at TEXT,
    PRIMARY KEY (business_id, payment_id, allocation_id),
    FOREIGN KEY (business_id, order_id, payment_id) REFERENCES payments (business_id, order_id, id),
    FOREIGN KEY (business_id, order_id, allocation_id) REFERENCES allocations (business_id, order_id, id)
) STRICT;

CREATE UNIQUE INDEX one_live_payment_per_allocation
    ON payment_allocations (business_id, order_id, allocation_id) WHERE released_at IS NULL;

CREATE TABLE refunds (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    provider_refund_id TEXT,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    status TEXT NOT NULL CHECK (status IN ('awaiting_approval', 'submitting', 'pending', 'succeeded', 'failed')),
    reason TEXT NOT NULL,
    approved_by INTEGER,
    idempotency_key TEXT,
    PRIMARY KEY (business_id, id),
    UNIQUE (business_id, payment_id, id),
    UNIQUE (business_id, payment_id, provider_refund_id),
    UNIQUE (business_id, idempotency_key),
    FOREIGN KEY (business_id, order_id, payment_id) REFERENCES payments (business_id, order_id, id),
    FOREIGN KEY (business_id, approved_by) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;

CREATE TABLE refund_splits (
    business_id TEXT NOT NULL,
    refund_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    PRIMARY KEY (business_id, refund_id, allocation_id),
    FOREIGN KEY (business_id, payment_id, refund_id) REFERENCES refunds (business_id, payment_id, id),
    FOREIGN KEY (business_id, payment_id, allocation_id)
        REFERENCES payment_allocations (business_id, payment_id, allocation_id)
) STRICT;

CREATE TABLE order_events (
    event_id INTEGER PRIMARY KEY,
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('telegram', 'system')),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    occurred_at TEXT NOT NULL,
    FOREIGN KEY (business_id, order_id, chat_id) REFERENCES orders (business_id, id, chat_id)
) STRICT;

CREATE INDEX order_event_history ON order_events (business_id, order_id, event_id);

CREATE TABLE command_results (
    business_id TEXT NOT NULL REFERENCES businesses (id),
    operation TEXT NOT NULL,
    request_key TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    request_json TEXT NOT NULL CHECK (json_valid(request_json)),
    result_json TEXT NOT NULL CHECK (json_valid(result_json)),
    PRIMARY KEY (business_id, operation, request_key)
) STRICT;

CREATE TABLE financial_attempts (
    business_id TEXT NOT NULL REFERENCES businesses (id),
    idempotency_key TEXT NOT NULL,
    payment_id TEXT,
    refund_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'in_flight', 'unknown', 'resolved', 'failed')),
    request_json TEXT NOT NULL CHECK (json_valid(request_json)),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK ((payment_id IS NULL) <> (refund_id IS NULL)),
    PRIMARY KEY (business_id, idempotency_key),
    UNIQUE (business_id, payment_id),
    UNIQUE (business_id, refund_id),
    FOREIGN KEY (business_id, payment_id) REFERENCES payments (business_id, id),
    FOREIGN KEY (business_id, refund_id) REFERENCES refunds (business_id, id)
) STRICT;

CREATE INDEX unfinished_financial_attempts
    ON financial_attempts (business_id, state, updated_at)
    WHERE state IN ('prepared', 'in_flight', 'unknown');
