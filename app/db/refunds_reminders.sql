ALTER TABLE refunds ADD COLUMN requested_by INTEGER;

CREATE TABLE reminder_orders (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    PRIMARY KEY (business_id, order_id),
    FOREIGN KEY (business_id, order_id) REFERENCES orders (business_id, id)
) STRICT;

CREATE TABLE reminder_attempts (
    business_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    attempts INTEGER NOT NULL CHECK (attempts >= 0),
    next_check_at TEXT NOT NULL,
    PRIMARY KEY (business_id, payment_id),
    FOREIGN KEY (business_id, payment_id) REFERENCES payments (business_id, id)
) STRICT;

CREATE TABLE order_revisions (
    business_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    previous_order_id TEXT NOT NULL CHECK (previous_order_id <> order_id),
    PRIMARY KEY (business_id, order_id),
    UNIQUE (business_id, previous_order_id),
    FOREIGN KEY (business_id, order_id) REFERENCES orders (business_id, id),
    FOREIGN KEY (business_id, previous_order_id) REFERENCES orders (business_id, id)
) STRICT;
