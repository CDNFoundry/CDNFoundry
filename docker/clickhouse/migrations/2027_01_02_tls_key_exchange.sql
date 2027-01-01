-- The key exchange group of a visitor's TLS connection: a name from a short fixed list, `none` for a TLS 1.2 connection without
-- one, and empty for plain HTTP and for an edge that does not report it yet.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS tls_group LowCardinality(String) DEFAULT '';
ALTER TABLE cdnf.edge_count_events ADD COLUMN IF NOT EXISTS tls_group LowCardinality(String) DEFAULT '';

-- What TLS negotiated, per domain and edge. It is a table of its own, so the large traffic rollups do not grow by one more dimension.
CREATE TABLE IF NOT EXISTS cdnf.edge_tls_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, pop LowCardinality(String), region LowCardinality(String), edge_id LowCardinality(String),
    ssl_protocol LowCardinality(String), tls_group LowCardinality(String), requests SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, pop, region, edge_id, ssl_protocol, tls_group)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_tls_hourly_mv TO cdnf.edge_tls_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, pop, region, edge_id, ssl_protocol, tls_group, count() AS requests
FROM cdnf.edge_events
WHERE event_type != 'tls' AND counted = 0 AND ssl_protocol != ''
GROUP BY interval_start, domain_id, pop, region, edge_id, ssl_protocol, tls_group;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_tls_hourly_mv TO cdnf.edge_tls_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, pop, region, edge_id, ssl_protocol, tls_group, sum(n) AS requests
FROM (SELECT occurred_at, domain_id, pop, region, edge_id, ssl_protocol, tls_group, requests AS n FROM cdnf.edge_count_events WHERE ssl_protocol != '')
GROUP BY interval_start, domain_id, pop, region, edge_id, ssl_protocol, tls_group;
