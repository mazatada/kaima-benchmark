-- Apply once to an empty Kaima database, inside a transaction.
CREATE TABLE scopes (
    scope_id text PRIMARY KEY CHECK (scope_id ~ '^[a-z][a-z0-9_-]{0,62}$'),
    head_sequence bigint NOT NULL DEFAULT 0 CHECK (head_sequence >= 0)
);

CREATE TABLE principals (
    principal_id text PRIMARY KEY CHECK (principal_id ~ '^[a-z][a-z0-9_-]{0,62}$')
);

CREATE TABLE permissions (
    principal_id text NOT NULL REFERENCES principals,
    scope_id text NOT NULL REFERENCES scopes,
    action text NOT NULL CHECK (action = 'artifact.ingest'),
    PRIMARY KEY (principal_id, scope_id, action)
);

CREATE TABLE events (
    event_id uuid PRIMARY KEY,
    scope_id text NOT NULL REFERENCES scopes,
    sequence bigint NOT NULL CHECK (sequence > 0),
    envelope_version integer NOT NULL CHECK (envelope_version = 1),
    type text NOT NULL CHECK (type = 'artifact.registered'),
    schema_version integer NOT NULL CHECK (schema_version = 1),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor_id text NOT NULL REFERENCES principals,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    UNIQUE (scope_id, sequence),
    UNIQUE (scope_id, event_id)
);

-- The application only appends. Reject accidental ledger edits by SQL too.
CREATE FUNCTION reject_event_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Kaima events are append-only';
END;
$$;
CREATE TRIGGER events_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_event_mutation();

CREATE TABLE artifacts (
    artifact_id uuid PRIMARY KEY,
    scope_id text NOT NULL REFERENCES scopes,
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    byte_length bigint NOT NULL CHECK (byte_length >= 0),
    media_type text NOT NULL,
    classification text NOT NULL CHECK (classification = 'internal'),
    storage_locator text NOT NULL,
    created_by_event uuid NOT NULL UNIQUE,
    UNIQUE (scope_id, artifact_id, created_by_event),
    FOREIGN KEY (scope_id, created_by_event) REFERENCES events (scope_id, event_id)
);

CREATE TABLE idempotency_receipts (
    principal_id text NOT NULL REFERENCES principals,
    scope_id text NOT NULL REFERENCES scopes,
    operation text NOT NULL CHECK (operation = 'artifact.ingest'),
    idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    artifact_id uuid NOT NULL,
    event_id uuid NOT NULL,
    PRIMARY KEY (principal_id, scope_id, operation, idempotency_key),
    FOREIGN KEY (scope_id, artifact_id, event_id)
        REFERENCES artifacts (scope_id, artifact_id, created_by_event)
);
