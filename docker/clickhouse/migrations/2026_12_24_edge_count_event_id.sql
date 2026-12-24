-- Count records carry an id from the collector while telemetry goes through hubs or a cluster. Stored batches of a
-- replicated table are recognised by their content, and without an id two identical counts would pass for one retry.
ALTER TABLE cdnf.edge_count_events ADD COLUMN IF NOT EXISTS event_id UUID;
