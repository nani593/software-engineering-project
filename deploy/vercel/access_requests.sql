-- Owner-only additive migration for GitHub-verified viewer requests.
-- Apply in ONE transaction after the existing hosted auth schema. This does
-- not create, reset, or rotate any password or existing authentication role.
DO $$
BEGIN
    IF to_regclass('atlas_auth_data.sessions') IS NULL
       OR to_regclass('atlas_auth_data.oauth_states') IS NULL
       OR NOT EXISTS (
           SELECT 1 FROM pg_catalog.pg_roles
           WHERE rolname = 'atlas_auth' AND rolcanlogin
             AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                      OR rolreplication OR rolbypassrls)
       ) OR EXISTS (
           SELECT 1 FROM pg_catalog.pg_auth_members m
           JOIN pg_catalog.pg_roles r ON r.oid = m.member
           WHERE r.rolname = 'atlas_auth'
       ) THEN
        RAISE EXCEPTION 'Existing scoped authentication setup required';
    END IF;
END
$$;

-- Legacy rows remain NULL, and old deployed code can continue to read/write
-- them without using the opt-in request workflow.
ALTER TABLE atlas_auth_data.oauth_states
ADD COLUMN IF NOT EXISTS purpose text CHECK (purpose IN ('signin', 'access_request'));
ALTER TABLE atlas_auth_data.sessions
ADD COLUMN IF NOT EXISTS viewer_generation uuid;
CREATE INDEX IF NOT EXISTS ix_auth_sessions_dynamic_account
ON atlas_auth_data.sessions (account_id) WHERE viewer_generation IS NOT NULL;

CREATE SEQUENCE IF NOT EXISTS atlas_auth_data.viewer_access_revision_seq
AS bigint MINVALUE 1 NO CYCLE;

CREATE TABLE IF NOT EXISTS atlas_auth_data.viewer_access_requests (
    account_id bigint PRIMARY KEY CHECK (account_id > 0),
    github_login varchar(100) NOT NULL
        CHECK (github_login ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$'),
    status text NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'revoked')),
    revision bigint NOT NULL DEFAULT nextval('atlas_auth_data.viewer_access_revision_seq')
        CHECK (revision > 0),
    generation uuid,
    requested_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    expires_at timestamptz,
    decided_by bigint CHECK (decided_by > 0),
    CHECK (updated_at >= requested_at),
    CHECK (expires_at IS NULL OR expires_at > updated_at),
    CHECK (
        (status = 'pending' AND generation IS NULL AND expires_at IS NOT NULL
         AND decided_by IS NULL)
        OR (status = 'approved' AND generation IS NOT NULL AND expires_at IS NULL
            AND decided_by IS NOT NULL)
        OR (status IN ('rejected', 'revoked') AND generation IS NULL
            AND expires_at IS NOT NULL AND decided_by IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_viewer_access_expiry
ON atlas_auth_data.viewer_access_requests (expires_at)
WHERE status <> 'approved';

-- One fixed-size counter, with distinct request initiation and submission
-- budgets. Never stores account IDs, IP addresses, or tokens. Ordinary
-- sign-in reserves its existing independent login_quota row.
CREATE TABLE IF NOT EXISTS atlas_auth_data.viewer_access_quota (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    day_bucket date NOT NULL,
    hour_bucket timestamp without time zone NOT NULL,
    minute_bucket timestamp without time zone NOT NULL,
    submission_count integer NOT NULL CHECK (submission_count BETWEEN 0 AND 20),
    hour_count integer NOT NULL CHECK (hour_count BETWEEN 0 AND 30),
    minute_count integer NOT NULL CHECK (minute_count BETWEEN 0 AND 6)
);
INSERT INTO atlas_auth_data.viewer_access_quota VALUES (
    true, DATE '1970-01-01', TIMESTAMP '1970-01-01', TIMESTAMP '1970-01-01', 0, 0, 0
) ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION atlas_auth_data.reserve_access_quota(kind text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    current_state atlas_auth_data.viewer_access_quota%ROWTYPE;
    utc_now timestamp without time zone;
    utc_day date;
    utc_hour timestamp without time zone;
    utc_minute timestamp without time zone;
    per_day integer;
    per_hour integer;
    per_minute integer;
BEGIN
    SELECT * INTO STRICT current_state FROM atlas_auth_data.viewer_access_quota
    WHERE singleton FOR UPDATE;
    utc_now := timezone('UTC', clock_timestamp());
    utc_day := utc_now::date;
    utc_hour := date_trunc('hour', utc_now);
    utc_minute := date_trunc('minute', utc_now);
    IF kind = 'submission' THEN
        per_day := CASE WHEN current_state.day_bucket = utc_day
            THEN current_state.submission_count ELSE 0 END;
        IF per_day >= 20 THEN
            RETURN false;
        END IF;
        UPDATE atlas_auth_data.viewer_access_quota
        SET day_bucket = utc_day, submission_count = per_day + 1
        WHERE singleton;
        RETURN true;
    ELSIF kind = 'login' THEN
        per_hour := CASE WHEN current_state.hour_bucket = utc_hour
            THEN current_state.hour_count ELSE 0 END;
        per_minute := CASE WHEN current_state.minute_bucket = utc_minute
            THEN current_state.minute_count ELSE 0 END;
        IF per_hour >= 30 OR per_minute >= 6 THEN
            RETURN false;
        END IF;
        UPDATE atlas_auth_data.viewer_access_quota
        SET hour_bucket = utc_hour, minute_bucket = utc_minute,
            hour_count = per_hour + 1, minute_count = per_minute + 1
        WHERE singleton;
        RETURN true;
    END IF;
    RAISE EXCEPTION 'Invalid access quota kind';
END;
$$;

REVOKE ALL ON TABLE atlas_auth_data.viewer_access_requests,
    atlas_auth_data.viewer_access_quota FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
REVOKE ALL ON SEQUENCE atlas_auth_data.viewer_access_revision_seq
FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;
REVOKE ALL ON FUNCTION atlas_auth_data.reserve_access_quota(text)
FROM PUBLIC, atlas_preview, atlas_indexer, atlas_auth;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE atlas_auth_data.viewer_access_requests
TO atlas_auth;
GRANT USAGE ON SEQUENCE atlas_auth_data.viewer_access_revision_seq TO atlas_auth;
GRANT EXECUTE ON FUNCTION atlas_auth_data.reserve_access_quota(text) TO atlas_auth;

-- Validate the effective role boundaries, not just the direct GRANT text.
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
        SELECT 1 FROM pg_catalog.pg_namespace n
        WHERE n.nspname IN ('public', 'atlas_hosted', 'atlas_auth_data')
          AND has_schema_privilege('atlas_auth', n.oid, 'CREATE')
    ) OR has_table_privilege(
        'atlas_auth', 'atlas_auth_data.viewer_access_quota',
        'SELECT, INSERT, UPDATE, DELETE, TRUNCATE'
    ) OR has_table_privilege(
        'atlas_preview', 'atlas_auth_data.viewer_access_requests',
        'SELECT, INSERT, UPDATE, DELETE'
    ) OR has_table_privilege(
        'atlas_indexer', 'atlas_auth_data.viewer_access_requests',
        'SELECT, INSERT, UPDATE, DELETE'
    ) THEN
        RAISE EXCEPTION 'Unexpected access request grants';
    END IF;
END
$$;
