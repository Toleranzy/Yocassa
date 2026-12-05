CREATE TABLE payment_status_checks (
    business_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    next_check_at TEXT NOT NULL,
    PRIMARY KEY (business_id, payment_id),
    FOREIGN KEY (business_id, payment_id) REFERENCES payments (business_id, id)
) STRICT;

CREATE INDEX mcp_payments_to_check ON payments (business_id, id)
    WHERE mode = 'mcp' AND status IN ('creating', 'pending');
