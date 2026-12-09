-- nous-home local PostgreSQL 17 initialization
-- Enables extensions used by NOUS Alembic migrations (including pgvector HNSW
-- in jd01_document_embeddings) and creates NOLOGIN compatibility roles so
-- RLS/REVOKE statements from Alembic migrations and AWS RDS dumps apply cleanly
-- without running a local Supabase stack.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS pgcrypto;

DO $$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated', 'service_role']
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT', role_name);
        END IF;
    END LOOP;
END
$$;
