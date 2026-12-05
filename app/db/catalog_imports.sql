ALTER TABLE catalog_items ADD COLUMN unit TEXT NOT NULL DEFAULT '';

CREATE TABLE catalog_import_previews (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    rows_json TEXT NOT NULL CHECK (json_valid(rows_json)),
    PRIMARY KEY (business_id, id),
    FOREIGN KEY (business_id, actor_id) REFERENCES business_members (business_id, telegram_user_id)
) STRICT;
