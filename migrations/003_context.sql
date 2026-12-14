ALTER TABLE permissions DROP CONSTRAINT permissions_action_check;
ALTER TABLE permissions ADD CONSTRAINT permissions_action_check
    CHECK (action IN ('artifact.ingest', 'artifact.project', 'context.retrieve'));

ALTER TABLE artifacts ADD COLUMN source_ref text;
CREATE UNIQUE INDEX artifacts_scope_source_ref_unique
    ON artifacts (scope_id, source_ref) WHERE source_ref IS NOT NULL;
