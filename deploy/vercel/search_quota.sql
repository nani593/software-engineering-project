-- Execute in one transaction as the owner of the isolated hosted database.
-- A fixed singleton serializes admissions, with at most 60 admitted principals
-- per UTC day. Direct writes are denied to both application roles.
CREATE SCHEMA IF NOT EXISTS atlas_hosted;
CREATE TABLE IF NOT EXISTS atlas_hosted.search_quota_global (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    day_bucket date NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    day_count integer NOT NULL CHECK (day_count BETWEEN 0 AND 60),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 6)
);
CREATE TABLE IF NOT EXISTS atlas_hosted.search_quota_principal (
    principal_id bigint PRIMARY KEY CHECK (principal_id > 0),
    day_bucket date NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    day_count integer NOT NULL CHECK (day_count BETWEEN 1 AND 20),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 1 AND 3)
);
REVOKE ALL ON TABLE atlas_hosted.search_quota_global
FROM PUBLIC, atlas_preview, atlas_indexer;
REVOKE ALL ON TABLE atlas_hosted.search_quota_principal
FROM PUBLIC, atlas_preview, atlas_indexer;
INSERT INTO atlas_hosted.search_quota_global
VALUES (true, DATE '1970-01-01', TIMESTAMP '1970-01-01', 0, 0)
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION atlas_hosted.reserve_search(p_principal_id bigint)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    global_state atlas_hosted.search_quota_global%ROWTYPE;
    principal_state atlas_hosted.search_quota_principal%ROWTYPE;
    utc_now timestamp without time zone;
    utc_day date;
    utc_minute timestamp without time zone;
    global_day_count integer;
    global_minute_count integer;
    principal_day_count integer := 0;
    principal_minute_count integer := 0;
BEGIN
    IF p_principal_id IS NULL OR p_principal_id <= 0 THEN
        RETURN false;
    END IF;
    -- All admissions acquire this row lock before consulting the database
    -- clock. This serializes both limits and the bounded principal table.
    SELECT * INTO STRICT global_state
    FROM atlas_hosted.search_quota_global
    WHERE singleton FOR UPDATE;
    utc_now := timezone('UTC', clock_timestamp());
    utc_day := utc_now::date;
    utc_minute := date_trunc('minute', utc_now);
    -- A backwards-moving clock must not reopen the previous quota bucket.
    IF utc_day < global_state.day_bucket
        OR utc_minute < global_state.minute_bucket THEN
        RETURN false;
    END IF;
    global_day_count := CASE WHEN global_state.day_bucket = utc_day
        THEN global_state.day_count ELSE 0 END;
    global_minute_count := CASE WHEN global_state.minute_bucket = utc_minute
        THEN global_state.minute_count ELSE 0 END;
    IF global_day_count >= 60 OR global_minute_count >= 6 THEN
        RETURN false;
    END IF;

    SELECT * INTO principal_state
    FROM atlas_hosted.search_quota_principal
    WHERE principal_id = p_principal_id;
    IF FOUND THEN
        IF utc_day < principal_state.day_bucket
            OR utc_minute < principal_state.minute_bucket THEN
            RETURN false;
        END IF;
        principal_day_count := CASE WHEN principal_state.day_bucket = utc_day
            THEN principal_state.day_count ELSE 0 END;
        principal_minute_count := CASE WHEN principal_state.minute_bucket = utc_minute
            THEN principal_state.minute_count ELSE 0 END;
    END IF;
    IF principal_day_count >= 20 OR principal_minute_count >= 3 THEN
        RETURN false;
    END IF;

    IF global_state.day_bucket < utc_day THEN
        -- No historical ID retention is necessary. Bound storage on rollover
        -- and never insert denied principals.
        DELETE FROM atlas_hosted.search_quota_principal
        WHERE day_bucket < utc_day;
    END IF;
    UPDATE atlas_hosted.search_quota_global
    SET day_bucket = utc_day, minute_bucket = utc_minute,
        day_count = global_day_count + 1,
        minute_count = global_minute_count + 1
    WHERE singleton;
    INSERT INTO atlas_hosted.search_quota_principal
        (principal_id, day_bucket, minute_bucket, day_count, minute_count)
    VALUES
        (p_principal_id, utc_day, utc_minute,
         principal_day_count + 1, principal_minute_count + 1)
    ON CONFLICT (principal_id) DO UPDATE
    SET day_bucket = EXCLUDED.day_bucket,
        minute_bucket = EXCLUDED.minute_bucket,
        day_count = EXCLUDED.day_count,
        minute_count = EXCLUDED.minute_count;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION atlas_hosted.reserve_search(bigint)
FROM PUBLIC, atlas_indexer;
GRANT USAGE ON SCHEMA atlas_hosted TO atlas_preview;
GRANT EXECUTE ON FUNCTION atlas_hosted.reserve_search(bigint) TO atlas_preview;