CREATE EXTENSION IF NOT EXISTS vector;

-- One row per registered service, refreshed from its consumers.yaml on every registration.
CREATE TABLE services (
  name        text PRIMARY KEY,
  owner       text,
  owner_email text,
  http_consumers  jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {consumer: ["GET /path", ...]}
  event_consumers jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Every OpenAPI spec a service has registered. Re-registering the latest spec unchanged is a no-op.
CREATE TABLE contract_versions (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service     text NOT NULL REFERENCES services(name),
  version     text NOT NULL,
  git_sha     text,
  branch      text,
  spec        jsonb NOT NULL,
  spec_hash   text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX contract_versions_service_idx ON contract_versions (service, created_at DESC);

-- Output of the diff engine between a version and the one before it.
CREATE TABLE api_changes (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  contract_version_id uuid NOT NULL REFERENCES contract_versions(id) ON DELETE CASCADE,
  previous_version_id uuid REFERENCES contract_versions(id) ON DELETE SET NULL,
  service             text NOT NULL,
  severity            text NOT NULL CHECK (severity IN ('breaking', 'warning', 'info')),
  kind                text NOT NULL,
  method              text,
  path                text,
  location            text NOT NULL,
  message             text NOT NULL,
  position            integer NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX api_changes_service_idx ON api_changes (service, created_at DESC);
CREATE INDEX api_changes_version_idx ON api_changes (contract_version_id, position);

-- Which consumers a change affects (from the producer's consumers.yaml).
CREATE TABLE change_impacts (
  change_id uuid NOT NULL REFERENCES api_changes(id) ON DELETE CASCADE,
  consumer  text NOT NULL,
  endpoint  text NOT NULL,
  PRIMARY KEY (change_id, consumer)
);

-- RAG chunks: one per endpoint of each service's latest contract, plus one per recorded change.
CREATE TABLE chunks (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service             text NOT NULL,
  contract_version_id uuid NOT NULL REFERENCES contract_versions(id) ON DELETE CASCADE,
  kind                text NOT NULL CHECK (kind IN ('endpoint', 'change')),
  endpoint            text,
  title               text NOT NULL,
  content             text NOT NULL,
  embedding           vector(384) NOT NULL,
  tsv                 tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || content)) STORED,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tsv_idx ON chunks USING gin (tsv);
CREATE INDEX chunks_service_kind_idx ON chunks (service, kind);

-- Every breaking-change alert, whether it was sent, failed or skipped (no SMTP / no recipient).
CREATE TABLE notifications (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  contract_version_id uuid NOT NULL REFERENCES contract_versions(id) ON DELETE CASCADE,
  consumer            text NOT NULL,
  recipients          text[] NOT NULL,
  subject             text NOT NULL,
  body                text NOT NULL,
  status              text NOT NULL CHECK (status IN ('sent', 'failed', 'skipped')),
  error               text,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX notifications_version_idx ON notifications (contract_version_id);
