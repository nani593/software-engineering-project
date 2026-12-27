-- Run after the 0003 snapshot commit migration, as Neon database owner.
-- atlas_indexer is a separately generated, non-owner login, not a superuser.
CREATE SCHEMA IF NOT EXISTS atlas_hosted;
CREATE TABLE IF NOT EXISTS atlas_hosted.index_jobs (
    id uuid PRIMARY KEY,
    repository_url varchar(500) NOT NULL,
    mode text NOT NULL CHECK (mode IN ('add','refresh')),
    status text NOT NULL CHECK (status IN ('queued','running','succeeded','failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    run_token uuid,
    repository_id uuid,
    commit_sha varchar(40),
    files_indexed integer,
    chunks_indexed integer,
    error text
);
REVOKE ALL ON TABLE atlas_hosted.index_jobs FROM PUBLIC, atlas_preview;
GRANT USAGE ON SCHEMA public, atlas_hosted TO atlas_indexer;
GRANT SELECT, INSERT, UPDATE ON TABLE atlas_hosted.index_jobs TO atlas_indexer;
GRANT SELECT, INSERT, UPDATE ON TABLE public.repositories TO atlas_indexer;
GRANT SELECT, INSERT, DELETE ON TABLE public.code_chunks TO atlas_indexer;
