-- The edge time to first byte: the time from the first byte of the request to the cell sending the response headers. Null when
-- the cell did not reach that point (for example a TLS error), so a missing sample is never a zero.
ALTER TABLE cdnf.edge_events
    ADD COLUMN IF NOT EXISTS edge_ttfb_ms Nullable(UInt32) AFTER upstream_header_ms;

-- Latency states a percentile needs beyond the traffic rollups, by hour and day, keyed only by what the response time panel
-- reads. The total, origin response, and origin first byte states stay in edge_traffic_hourly and edge_traffic_daily. A
-- percentile cannot be taken from other percentiles, so each derived measure has its own state. Times are milliseconds,
-- except the WAF state, which is microseconds. A missing sample never enters a state. History starts when the views are
-- created and is not backfilled.
CREATE TABLE IF NOT EXISTS cdnf.edge_latency_hourly
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    hostname String,
    country LowCardinality(String),
    edge_id LowCardinality(String),
    cache_status LowCardinality(String),
    ttfb_samples SimpleAggregateFunction(sum, UInt64),
    processing_samples SimpleAggregateFunction(sum, UInt64),
    transfer_samples SimpleAggregateFunction(sum, UInt64),
    connect_samples SimpleAggregateFunction(sum, UInt64),
    origin_ttfb_samples SimpleAggregateFunction(sum, UInt64),
    waf_samples SimpleAggregateFunction(sum, UInt64),
    edge_ttfb_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    edge_processing_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    content_transfer_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    origin_connect_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    waf_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, country, edge_id, cache_status)
TTL interval_start + INTERVAL 400 DAY DELETE;

-- Edge processing is the time to the first byte without the wait for the origin. A request that reached the origin but never
-- got its response headers has no split, so it has no processing sample.
CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_latency_hourly_mv TO cdnf.edge_latency_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, hostname, country, edge_id, cache_status,
       countIf(edge_ttfb_ms IS NOT NULL) AS ttfb_samples,
       countIf(edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)) AS processing_samples,
       countIf(edge_ttfb_ms IS NOT NULL) AS transfer_samples,
       countIf(ifNull(upstream_connect_ms, 0) > 0) AS connect_samples,
       countIf(upstream_header_ms IS NOT NULL) AS origin_ttfb_samples,
       countIf(waf_processing_us > 0) AS waf_samples,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(edge_ttfb_ms, 0), edge_ttfb_ms IS NOT NULL) AS edge_ttfb_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(toUInt32(greatest(toInt64(ifNull(edge_ttfb_ms, 0)) - toInt64(ifNull(upstream_header_ms, 0)), 0)),
           edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)) AS edge_processing_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(toUInt32(greatest(toInt64(request_time_ms) - toInt64(ifNull(edge_ttfb_ms, 0)), 0)),
           edge_ttfb_ms IS NOT NULL) AS content_transfer_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(upstream_connect_ms, 0), ifNull(upstream_connect_ms, 0) > 0) AS origin_connect_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(waf_processing_us, waf_processing_us > 0) AS waf_q
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;

CREATE TABLE IF NOT EXISTS cdnf.edge_latency_daily
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    hostname String,
    country LowCardinality(String),
    edge_id LowCardinality(String),
    cache_status LowCardinality(String),
    ttfb_samples SimpleAggregateFunction(sum, UInt64),
    processing_samples SimpleAggregateFunction(sum, UInt64),
    transfer_samples SimpleAggregateFunction(sum, UInt64),
    connect_samples SimpleAggregateFunction(sum, UInt64),
    origin_ttfb_samples SimpleAggregateFunction(sum, UInt64),
    waf_samples SimpleAggregateFunction(sum, UInt64),
    edge_ttfb_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    edge_processing_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    content_transfer_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    origin_connect_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    waf_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, country, edge_id, cache_status)
TTL interval_start + INTERVAL 3 YEAR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_latency_daily_mv TO cdnf.edge_latency_daily DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfDay(interval_start) AS interval_start, domain_id, hostname, country, edge_id, cache_status,
       sum(ttfb_samples) AS ttfb_samples, sum(processing_samples) AS processing_samples, sum(transfer_samples) AS transfer_samples,
       sum(connect_samples) AS connect_samples, sum(origin_ttfb_samples) AS origin_ttfb_samples, sum(waf_samples) AS waf_samples,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(edge_ttfb_q) AS edge_ttfb_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(edge_processing_q) AS edge_processing_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(content_transfer_q) AS content_transfer_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(origin_connect_q) AS origin_connect_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(waf_q) AS waf_q
FROM cdnf.edge_latency_hourly
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;
