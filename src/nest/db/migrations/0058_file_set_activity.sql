-- 0058: File sets of #527 (part 4a): a page accepted writes the time of the last
-- activity as the links of an upload do.
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- nest_file_set_page_counted() wrote the time of the last activity with now(),
-- which the database fixes at the start of the transaction. A page is accepted
-- in a transaction that may have begun before another act marked the activity
-- of the same file set and then got its lock: it then wrote a time before the
-- last one, and the trigger that refuses a time that goes back stopped the page.
--
-- The time is now read while the row of the file set is locked, right before it
-- is written: the clock of the database at that reading, or the time that stands
-- when that is later. `updated_at` is written from the same value. No table and
-- no column change, and no row is rewritten.

CREATE OR REPLACE FUNCTION nest_file_set_page_counted() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    marked timestamptz;
BEGIN
    SELECT GREATEST(last_activity_at, clock_timestamp()) INTO marked
      FROM file_sets WHERE id = NEW.file_set_id FOR UPDATE;
    UPDATE file_sets
       SET pages = pages + 1,
           files = files + NEW.files,
           bytes = bytes + NEW.bytes,
           manifest_bytes = manifest_bytes + NEW.size,
           last_activity_at = marked,
           updated_at = GREATEST(updated_at, marked)
     WHERE id = NEW.file_set_id;
    RETURN NEW;
END;
$$;
