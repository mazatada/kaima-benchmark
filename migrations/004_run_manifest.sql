-- Extend existing evidence contracts; Event + Artifact remain the durable truth.
ALTER TABLE permissions DROP CONSTRAINT permissions_action_check;
ALTER TABLE permissions ADD CONSTRAINT permissions_action_check
    CHECK (action IN ('artifact.ingest', 'artifact.project', 'context.retrieve', 'run.record'));

ALTER TABLE events DROP CONSTRAINT events_type_check;
ALTER TABLE events ADD CONSTRAINT events_type_check
    CHECK (type IN ('artifact.registered', 'run.recorded'));

ALTER TABLE idempotency_receipts DROP CONSTRAINT idempotency_receipts_operation_check;
ALTER TABLE idempotency_receipts ADD CONSTRAINT idempotency_receipts_operation_check
    CHECK (operation IN ('artifact.ingest', 'run.record'));
