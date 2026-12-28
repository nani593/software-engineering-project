-- Run in ONE transaction as the isolated hosted database owner, after
-- provisioning a dedicated non-owner LOGIN role named atlas_auth.
-- The owner sets the role password personally; never put it in this file.
-- This role must not be a member of another role or own the application data.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'atlas_auth' AND rolcanlogin
          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                   OR rolreplication OR rolbypassrls)
    ) OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members m
        JOIN pg_catalog.pg_roles r ON r.oid = m.member
        WHERE r.rolname = 'atlas_auth'
    ) THEN
        RAISE EXCEPTION 'atlas_auth must be a dedicated, unprivileged login';
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS atlas_auth_data;
REVOKE ALL ON SCHEMA atlas_auth_data FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
CREATE TABLE IF NOT EXISTS atlas_auth_data.oauth_states (
    state_hash bytea PRIMARY KEY CHECK (octet_length(state_hash) = 32),
    browser_hash bytea NOT NULL CHECK (octet_length(browser_hash) = 32),
    code_verifier varchar(128) NOT NULL CHECK (length(code_verifier) BETWEEN 43 AND 128),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_oauth_states_expiry ON atlas_auth_data.oauth_states (expires_at);

CREATE TABLE IF NOT EXISTS atlas_auth_data.sessions (
    token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    account_id bigint NOT NULL CHECK (account_id > 0),
    expires_at timestamptz NOT NULL
);
-- Additive upgrade: rows from an older release keep NULL and cannot validate.
-- Only digests are stored; never store the operator epoch or token as plaintext.
ALTER TABLE atlas_auth_data.sessions
ADD COLUMN IF NOT EXISTS epoch_hash bytea CHECK (octet_length(epoch_hash) = 32);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_epoch_account
ON atlas_auth_data.sessions (epoch_hash, account_id);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_expiry ON atlas_auth_data.sessions (expires_at);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_account ON atlas_auth_data.sessions (account_id);

-- Singleton only: no untrusted IP/account data, no provider/session tokens.
CREATE TABLE IF NOT EXISTS atlas_auth_data.login_quota (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    hour_bucket timestamp without time zone NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    hour_count integer NOT NULL CHECK (hour_count BETWEEN 0 AND 30),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 6)
);
INSERT INTO atlas_auth_data.login_quota
VALUES (true, TIMESTAMP '1970-01-01', TIMESTAMP '1970-01-01', 0, 0)
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION atlas_auth_data.reserve_login()
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    current_state atlas_auth_data.login_quota%ROWTYPE;
    utc_now timestamp without time zone;
    utc_hour timestamp without time zone;
    utc_minute timestamp without time zone;
    per_hour integer;
    per_minute integer;
BEGIN
    SELECT * INTO STRICT current_state FROM atlas_auth_data.login_quota
    WHERE singleton FOR UPDATE;
    -- Re-read the clock after acquiring the singleton lock.
    utc_now := timezone('UTC', clock_timestamp());
    utc_hour := date_trunc('hour', utc_now);
    utc_minute := date_trunc('minute', utc_now);
    per_hour := CASE WHEN current_state.hour_bucket = utc_hour
        THEN current_state.hour_count ELSE 0 END;
    per_minute := CASE WHEN current_state.minute_bucket = utc_minute
        THEN current_state.minute_count ELSE 0 END;
    IF per_hour >= 30 OR per_minute >= 6 THEN
        RETURN false;
    END IF;
    UPDATE atlas_auth_data.login_quota
    SET hour_bucket = utc_hour, minute_bucket = utc_minute,
        hour_count = per_hour + 1, minute_count = per_minute + 1
    WHERE singleton;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION atlas_auth_data.reserve_login() FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
GRANT EXECUTE ON FUNCTION atlas_auth_data.reserve_login() TO atlas_auth;


REVOKE ALL ON TABLE atlas_auth_data.oauth_states, atlas_auth_data.sessions, atlas_auth_data.login_quota FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
GRANT USAGE ON SCHEMA atlas_auth_data TO atlas_auth;
GRANT SELECT, INSERT, DELETE ON TABLE atlas_auth_data.oauth_states, atlas_auth_data.sessions TO atlas_auth;

-- Fail if a pre-existing grant or ownership would expose application data.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
          ON n.oid = c.relnamespace
        WHERE n.nspname IN ('public', 'atlas_hosted')
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND has_table_privilege(
              'atlas_auth', c.oid,
              'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER'
          )
    ) OR EXISTS (
        SELECT 1
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n
          ON n.oid = p.pronamespace
        WHERE n.nspname = 'atlas_hosted'
          AND p.proname IN ('reserve_ask', 'reserve_search')
          AND has_function_privilege('atlas_auth', p.oid, 'EXECUTE')
    ) OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_namespace n
        WHERE n.nspname IN ('public', 'atlas_hosted', 'atlas_auth_data')
          AND has_schema_privilege('atlas_auth', n.oid, 'CREATE')
    ) THEN
        RAISE EXCEPTION 'atlas_auth must not have application data privileges';
    END IF;
END
$$;
