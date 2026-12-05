CREATE TABLE business_setup_drafts (
    chat_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    currency TEXT NOT NULL,
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('mock', 'mcp')),
    connection_ref TEXT,
    catalog_json TEXT CHECK (catalog_json IS NULL OR json_valid(catalog_json)),
    PRIMARY KEY (chat_id, actor_id)
) STRICT;

CREATE TABLE business_payment_configs (
    business_id TEXT PRIMARY KEY NOT NULL REFERENCES businesses (id),
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('mock', 'mcp')),
    connection_ref TEXT,
    CHECK (
        (payment_mode = 'mock' AND connection_ref IS NULL)
        OR (payment_mode = 'mcp' AND connection_ref IS NOT NULL AND length(connection_ref) > 0)
    )
) STRICT;
