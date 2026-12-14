-- Task 4 additions; 001_initial.sql and the Event schema remain immutable.
ALTER TABLE permissions DROP CONSTRAINT permissions_action_check;
ALTER TABLE permissions ADD CONSTRAINT permissions_action_check
    CHECK (action IN ('artifact.ingest', 'artifact.project'));

-- Task 3 inserts continue to produce registered artifacts. No lifecycle API.
ALTER TABLE artifacts ADD COLUMN lifecycle_state text NOT NULL DEFAULT 'registered'
    CHECK (lifecycle_state IN ('registered', 'withdrawn'));
ALTER TABLE artifacts ADD CONSTRAINT artifacts_scope_source_unique
    UNIQUE (scope_id, artifact_id, digest);

CREATE TABLE projections (
    projection_id uuid PRIMARY KEY,
    scope_id text NOT NULL REFERENCES scopes,
    provider text NOT NULL CHECK (provider = 'openviking'),
    provider_version text NOT NULL,
    sdk_version text NOT NULL,
    generation bigint NOT NULL CHECK (generation > 0),
    recipe jsonb NOT NULL CHECK (jsonb_typeof(recipe) = 'object'),
    recipe_digest text NOT NULL CHECK (recipe_digest ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('submitted', 'processing', 'completed', 'failed')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (scope_id, provider, generation),
    UNIQUE (projection_id, scope_id)
);

CREATE TABLE projection_sources (
    projection_id uuid NOT NULL,
    scope_id text NOT NULL,
    artifact_id uuid NOT NULL,
    source_digest text NOT NULL,
    provider_uri text NOT NULL,
    provider_task_id text,
    status text NOT NULL CHECK (status IN ('submitted', 'processing', 'completed', 'failed')),
    PRIMARY KEY (projection_id, artifact_id),
    UNIQUE (provider_uri),
    FOREIGN KEY (projection_id, scope_id) REFERENCES projections (projection_id, scope_id),
    FOREIGN KEY (scope_id, artifact_id, source_digest)
        REFERENCES artifacts (scope_id, artifact_id, digest)
);
