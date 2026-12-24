-- Traced requests (Log push, OpenTelemetry traces). Empty on every other row. The span ids are computed from request_id.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS trace_id String DEFAULT '' CODEC(ZSTD(1));
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS parent_span_id String DEFAULT '' CODEC(ZSTD(1));
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS trace_start_ms UInt64 DEFAULT 0 CODEC(ZSTD(1));
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS origin_connect_ms Nullable(UInt32) CODEC(ZSTD(1));
