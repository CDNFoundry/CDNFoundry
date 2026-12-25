-- A search for one client address or one request ID reads only the blocks that can hold it, not every stored event of the
-- window. Parts stored before this migration have no index and are read in full until they age out with the raw retention.
ALTER TABLE cdnf.edge_events
    ADD INDEX IF NOT EXISTS client_address client_ip TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE cdnf.edge_events
    ADD INDEX IF NOT EXISTS request_identity request_id TYPE bloom_filter(0.01) GRANULARITY 1;
