-- Additive, owner-run migration. No existing sessions or quotas are changed.
CREATE TABLE IF NOT EXISTS atlas_auth_data.oauth_admission_global (
    purpose text PRIMARY KEY CHECK (purpose IN ('signin', 'access_request')),
    hour_bucket timestamp without time zone NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    hour_count integer NOT NULL CHECK (hour_count BETWEEN 0 AND 240),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 30)
);
INSERT INTO atlas_auth_data.oauth_admission_global
VALUES
    ('signin', TIMESTAMP '1970-01-01', TIMESTAMP '1970-01-01', 0, 0),
    ('access_request', TIMESTAMP '1970-01-01', TIMESTAMP '1970-01-01', 0, 0)
ON CONFLICT (purpose) DO NOTHING;

CREATE TABLE IF NOT EXISTS atlas_auth_data.oauth_admission_clients (
    purpose text NOT NULL CHECK (purpose IN ('signin', 'access_request')),
    client_key bytea NOT NULL CHECK (octet_length(client_key) = 32),
    hour_bucket timestamp without time zone NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    hour_count integer NOT NULL CHECK (hour_count BETWEEN 0 AND 20),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 5),
    PRIMARY KEY (purpose, client_key)
);
CREATE INDEX IF NOT EXISTS ix_oauth_admission_clients_expiry
    ON atlas_auth_data.oauth_admission_clients (purpose, hour_bucket);

CREATE OR REPLACE FUNCTION atlas_auth_data.reserve_client_oauth(
    p_purpose text, p_client bytea
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    global_state atlas_auth_data.oauth_admission_global%ROWTYPE;
    client_state atlas_auth_data.oauth_admission_clients%ROWTYPE;
    utc_now timestamp without time zone;
    utc_hour timestamp without time zone;
    utc_minute timestamp without time zone;
    global_hour integer;
    global_minute integer;
    client_hour integer;
    client_minute integer;
    max_global_hour integer;
    max_global_minute integer;
    max_client_hour integer;
    max_client_minute integer;
BEGIN
    IF p_purpose IS NULL OR p_purpose NOT IN ('signin', 'access_request')
       OR p_client IS NULL OR octet_length(p_client) <> 32 THEN
        RAISE EXCEPTION 'Invalid OAuth admission input';
    END IF;
    IF p_purpose = 'signin' THEN
        max_global_hour := 240;
        max_global_minute := 30;
        max_client_hour := 20;
        max_client_minute := 5;
    ELSE
        max_global_hour := 60;
        max_global_minute := 12;
        max_client_hour := 12;
        max_client_minute := 3;
    END IF;

    -- One fixed row per purpose serializes admission across functions/regions.
    SELECT * INTO STRICT global_state
    FROM atlas_auth_data.oauth_admission_global
    WHERE purpose = p_purpose FOR UPDATE;
    utc_now := timezone('UTC', clock_timestamp());
    utc_hour := date_trunc('hour', utc_now);
    utc_minute := date_trunc('minute', utc_now);
    global_hour := CASE WHEN global_state.hour_bucket = utc_hour
        THEN global_state.hour_count ELSE 0 END;
    global_minute := CASE WHEN global_state.minute_bucket = utc_minute
        THEN global_state.minute_count ELSE 0 END;
    IF global_hour >= max_global_hour OR global_minute >= max_global_minute THEN
        RETURN false;
    END IF;
    SELECT * INTO client_state
    FROM atlas_auth_data.oauth_admission_clients
    WHERE purpose = p_purpose AND client_key = p_client;
    client_hour := CASE WHEN client_state.hour_bucket = utc_hour
        THEN client_state.hour_count ELSE 0 END;
    client_minute := CASE WHEN client_state.minute_bucket = utc_minute
        THEN client_state.minute_count ELSE 0 END;
    IF client_hour >= max_client_hour OR client_minute >= max_client_minute THEN
        -- A rejected client never consumes the shared global budget.
        RETURN false;
    END IF;
    -- Only keep the current hour. Distinct keys cannot exceed global admissions.
    DELETE FROM atlas_auth_data.oauth_admission_clients
    WHERE purpose = p_purpose AND hour_bucket < utc_hour;
    INSERT INTO atlas_auth_data.oauth_admission_clients
    VALUES (p_purpose, p_client, utc_hour, utc_minute, client_hour + 1,
            client_minute + 1)
    ON CONFLICT (purpose, client_key) DO UPDATE SET
        hour_bucket = EXCLUDED.hour_bucket,
        minute_bucket = EXCLUDED.minute_bucket,
        hour_count = EXCLUDED.hour_count,
        minute_count = EXCLUDED.minute_count;
    UPDATE atlas_auth_data.oauth_admission_global
    SET hour_bucket = utc_hour, minute_bucket = utc_minute,
        hour_count = global_hour + 1, minute_count = global_minute + 1
    WHERE purpose = p_purpose;
    RETURN true;
END;
$$;

REVOKE ALL ON TABLE atlas_auth_data.oauth_admission_global,
    atlas_auth_data.oauth_admission_clients
FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
REVOKE ALL ON FUNCTION atlas_auth_data.reserve_client_oauth(text, bytea)
FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
GRANT EXECUTE ON FUNCTION atlas_auth_data.reserve_client_oauth(text, bytea)
TO atlas_auth;

-- Fail closed if inherited or pre-existing grants would expose the counters.
DO $$
BEGIN
    IF NOT has_function_privilege('atlas_auth',
        'atlas_auth_data.reserve_client_oauth(text,bytea)', 'EXECUTE')
       OR has_function_privilege('atlas_preview',
        'atlas_auth_data.reserve_client_oauth(text,bytea)', 'EXECUTE')
       OR has_function_privilege('atlas_indexer',
        'atlas_auth_data.reserve_client_oauth(text,bytea)', 'EXECUTE')
       OR EXISTS (
           SELECT 1 FROM unnest(ARRAY['atlas_auth','atlas_preview','atlas_indexer']) r
           WHERE has_table_privilege(r, 'atlas_auth_data.oauth_admission_global',
                 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
              OR has_table_privilege(r, 'atlas_auth_data.oauth_admission_clients',
                 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
       ) THEN
        RAISE EXCEPTION 'Unexpected OAuth limit grants';
    END IF;
END;
$$;
