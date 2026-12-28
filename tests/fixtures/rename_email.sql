-- Rename, then tighten.
ALTER TABLE customers RENAME COLUMN email TO email_address;
ALTER TABLE customers ALTER COLUMN email_address SET NOT NULL;
