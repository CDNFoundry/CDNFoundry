-- What compression saved, by hour and domain. The platform view reads this rollup, never the raw events of every domain.
-- The view starts empty when it is created, so history begins at that hour and nothing is backfilled or estimated.
CREATE TABLE IF NOT EXISTS cdnf.edge_compression_hourly
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    compression_encoding LowCardinality(String),
    compression_profile LowCardinality(String),
    compression_fallback LowCardinality(String),
    requests UInt64,
    compressed_bytes UInt64,
    uncompressed_bytes Float64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, compression_encoding, compression_profile, compression_fallback)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_compression_hourly_mv TO cdnf.edge_compression_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, compression_encoding, compression_profile, compression_fallback,
       count() AS requests, sum(bytes_out) AS compressed_bytes, sum(bytes_out * compression_ratio) AS uncompressed_bytes
FROM cdnf.edge_events
GROUP BY interval_start, domain_id, compression_encoding, compression_profile, compression_fallback;
