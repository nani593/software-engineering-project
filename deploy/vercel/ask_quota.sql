-- Execute as the owner of the isolated hosted Neon database, never as atlas_preview.
-- One fixed-size row stores counts only; no questions, user IDs, or source code.
CREATE SCHEMA IF NOT EXISTS atlas_hosted;
REVOKE ALL ON SCHEMA atlas_hosted FROM PUBLIC, atlas_preview;
CREATE TABLE IF NOT EXISTS atlas_hosted.ask_quota (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    day_bucket date NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    day_count integer NOT NULL CHECK (day_count BETWEEN 0 AND 20),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 2)
);
REVOKE ALL ON TABLE atlas_hosted.ask_quota FROM PUBLIC, atlas_preview;
INSERT INTO atlas_hosted.ask_quota VALUES (true, DATE '1970-01-01', TIMESTAMP '1970-01-01', 0, 0)
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION atlas_hosted.reserve_ask()
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    current_state atlas_hosted.ask_quota%ROWTYPE;
    utc_now timestamp without time zone;
    utc_day date;
    utc_minute timestamp without time zone;
    daily integer;
    per_minute integer;
BEGIN
    SELECT * INTO STRICT current_state FROM atlas_hosted.ask_quota
    WHERE singleton FOR UPDATE;
    -- Read the database clock only after obtaining the row lock so requests
    -- waiting across a minute/day boundary cannot reset counters backwards.
    utc_now := timezone('UTC', clock_timestamp());
    utc_day := utc_now::date;
    utc_minute := date_trunc('minute', utc_now);
    daily := CASE WHEN current_state.day_bucket = utc_day THEN current_state.day_count ELSE 0 END;
    per_minute := CASE WHEN current_state.minute_bucket = utc_minute THEN current_state.minute_count ELSE 0 END;
    IF daily >= 20 OR per_minute >= 2 THEN
        RETURN false;
    END IF;
    UPDATE atlas_hosted.ask_quota
    SET day_bucket = utc_day, minute_bucket = utc_minute,
        day_count = daily + 1, minute_count = per_minute + 1
    WHERE singleton;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION atlas_hosted.reserve_ask() FROM PUBLIC;
GRANT USAGE ON SCHEMA atlas_hosted TO atlas_preview;
GRANT EXECUTE ON FUNCTION atlas_hosted.reserve_ask() TO atlas_preview;
