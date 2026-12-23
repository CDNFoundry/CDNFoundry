-- Sampled raw request rows: a domain can keep only errors, security events and a sample as raw rows. Its counts then come
-- from the cells. Rows written before this migration have weight 1 and are counted as before.
-- sample_weight: how many requests this row stands for when the domain's raw rows are sampled (1 for every other row).
-- counted: 1 when the request is also in an edge_count_events record, so the rollup views do not count this row again.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS sample_weight UInt16 DEFAULT 1;
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS counted UInt8 DEFAULT 0;

ALTER TABLE cdnf.edge_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, hostname, status,
       cache_status, country, continent, edge_id, countIf(event_type != 'tls' AND counted = 0) AS requests,
       sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_out,
       sumIf(ifNull(origin_latency_ms, 0), counted = 0) AS origin_latency_sum,
       countIf(origin_latency_ms IS NOT NULL AND counted = 0) AS origin_latency_samples,
       countIf(origin_error != '' AND counted = 0) AS origin_errors,
       countIf(event_type = 'tls') AS tls_failures,
       countIf(security_action = 'block' AND counted = 0) AS security_blocks
FROM cdnf.edge_events
GROUP BY interval_start, domain_id, hostname, status, cache_status, country, continent, edge_id;

ALTER TABLE cdnf.security_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id,
       multiIf(attack_score = 0, 0, attack_score < 20, 1, attack_score < 40, 2, attack_score < 60, 3, attack_score < 80, 4, 5) AS attack_band,
       multiIf(security_action = 'block', 'blocked', security_rule != '', 'logged', 'allowed') AS action,
       security_reason AS reason, country, asn, countIf(counted = 0) AS requests
FROM cdnf.edge_events
WHERE event_type = 'request'
GROUP BY interval_start, domain_id, attack_band, action, reason, country, asn;

ALTER TABLE cdnf.edge_traffic_1m_mv MODIFY QUERY
SELECT toStartOfMinute(occurred_at) AS interval_start,
       domain_id,
       pop,
       region,
       edge_id,
       method,
       server_protocol AS protocol,
       ip_version,
       status,
       cache_status,
       origin_role,
       waf_action,
       security_class,
       country,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent,
       sumIf(ifNull(origin_latency_ms, 0), counted = 0) AS origin_latency_sum, countIf(origin_latency_ms IS NOT NULL AND counted = 0) AS origin_latency_samples,
       countIf(origin_error != '' AND counted = 0) AS origin_errors, countIf(security_action = 'block' AND counted = 0) AS security_blocks,
       quantilesTDigestState(0.5, 0.95, 0.99)(request_time_ms) AS edge_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL) AS origin_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL) AS ttfb_q
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country;

ALTER TABLE cdnf.edge_traffic_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start,
       hostname,
       domain_id,
       pop,
       region,
       edge_id,
       method,
       server_protocol AS protocol,
       ip_version,
       status,
       cache_status,
       origin_role,
       waf_action,
       security_class,
       country,
       ssl_protocol,
       ssl_cipher,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent,
       sumIf(ifNull(origin_latency_ms, 0), counted = 0) AS origin_latency_sum, countIf(origin_latency_ms IS NOT NULL AND counted = 0) AS origin_latency_samples,
       countIf(origin_error != '' AND counted = 0) AS origin_errors, countIf(security_action = 'block' AND counted = 0) AS security_blocks,
       quantilesTDigestState(0.5, 0.95, 0.99)(request_time_ms) AS edge_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL) AS origin_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL) AS ttfb_q
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, hostname, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher;

ALTER TABLE cdnf.edge_usage_5m_mv MODIFY QUERY
SELECT toStartOfFiveMinutes(occurred_at) AS interval_start, domain_id, pop, region, edge_id,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id;

ALTER TABLE cdnf.edge_usage_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, count() AS requests, sum(bytes_in) AS bytes_in,
       sum(bytes_sent) AS bytes_out, countIf(cache_status = 'HIT') AS cache_hits
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_action = 'allow' AND counted = 0
GROUP BY interval_start, domain_id;

ALTER TABLE cdnf.edge_compression_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, compression_encoding, compression_profile, compression_fallback,
       countIf(counted = 0) AS requests, sumIf(bytes_out, counted = 0) AS compressed_bytes, sumIf(bytes_out * compression_ratio, counted = 0) AS uncompressed_bytes
FROM cdnf.edge_events
GROUP BY interval_start, domain_id, compression_encoding, compression_profile, compression_fallback;

ALTER TABLE cdnf.edge_volume_1m_mv MODIFY QUERY
SELECT toStartOfMinute(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

ALTER TABLE cdnf.edge_volume_hourly_mv MODIFY QUERY
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

-- Exact counts of the requests of domains whose raw rows are sampled (see edge_events.counted). A cell sends one record
-- per few seconds and combination of dimensions; the views below add them to the same rollups the raw rows feed. The table
-- stores nothing itself.
CREATE TABLE IF NOT EXISTS cdnf.edge_count_events
(
    occurred_at DateTime64(3, 'UTC'), domain_id UInt64, hostname String, method LowCardinality(String), status UInt16,
    requests UInt64, bytes_in UInt64, bytes_out UInt64, bytes_sent UInt64, uncompressed_bytes Float64,
    origin_latency_sum UInt64, origin_latency_samples UInt64, origin_error String, origin_role LowCardinality(String),
    cache_status LowCardinality(String), country LowCardinality(String), continent LowCardinality(String), asn UInt32,
    edge_id LowCardinality(String), cell LowCardinality(String), pop LowCardinality(String), region LowCardinality(String),
    server_protocol LowCardinality(String), ip_version LowCardinality(String), ssl_protocol LowCardinality(String), ssl_cipher LowCardinality(String),
    security_action LowCardinality(String), security_reason LowCardinality(String), security_class LowCardinality(String),
    waf_action LowCardinality(String), attack_score UInt8,
    compression_encoding LowCardinality(String), compression_profile LowCardinality(String), compression_fallback LowCardinality(String)
)
ENGINE = Null;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_hourly_mv TO cdnf.edge_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, hostname, status, cache_status, country, continent, edge_id,
       sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_out, sum(latency_sum) AS origin_latency_sum,
       sum(latency_samples) AS origin_latency_samples, sumIf(n, origin_error != '') AS origin_errors, sumIf(n, security_action = 'block') AS security_blocks
FROM (SELECT occurred_at, domain_id, hostname, status, cache_status, country, continent, edge_id, requests AS n, bytes_in AS received, bytes_sent AS sent,
      origin_latency_sum AS latency_sum, origin_latency_samples AS latency_samples, origin_error, security_action FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, hostname, status, cache_status, country, continent, edge_id;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.security_count_hourly_mv TO cdnf.security_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, multiIf(attack_score = 0, 0, attack_score < 20, 1, attack_score < 40, 2, attack_score < 60, 3, attack_score < 80, 4, 5) AS attack_band,
       multiIf(security_action = 'block', 'blocked', 'allowed') AS action, security_reason AS reason, country, asn, sum(n) AS requests
FROM (SELECT occurred_at, domain_id, attack_score, security_action, security_reason, country, asn, requests AS n FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, attack_band, action, reason, country, asn;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_traffic_1m_mv TO cdnf.edge_traffic_1m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfMinute(occurred_at) AS interval_start, domain_id, pop, region, edge_id, method, server_protocol AS protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country,
       sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_sent,
       sum(latency_sum) AS origin_latency_sum, sum(latency_samples) AS origin_latency_samples,
       sumIf(n, origin_error != '') AS origin_errors, sumIf(n, security_action = 'block') AS security_blocks
FROM (SELECT *, requests AS n, bytes_in AS received, bytes_sent AS sent, origin_latency_sum AS latency_sum, origin_latency_samples AS latency_samples FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_traffic_hourly_mv TO cdnf.edge_traffic_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, hostname, domain_id, pop, region, edge_id, method, server_protocol AS protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher,
       sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_sent,
       sum(latency_sum) AS origin_latency_sum, sum(latency_samples) AS origin_latency_samples,
       sumIf(n, origin_error != '') AS origin_errors, sumIf(n, security_action = 'block') AS security_blocks
FROM (SELECT *, requests AS n, bytes_in AS received, bytes_sent AS sent, origin_latency_sum AS latency_sum, origin_latency_samples AS latency_samples FROM cdnf.edge_count_events)
GROUP BY interval_start, hostname, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_usage_5m_mv TO cdnf.edge_usage_5m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfFiveMinutes(occurred_at) AS interval_start, domain_id, pop, region, edge_id, sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_sent
FROM (SELECT occurred_at, domain_id, pop, region, edge_id, requests AS n, bytes_in AS received, bytes_sent AS sent, cache_status AS result FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, pop, region, edge_id;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_usage_hourly_mv TO cdnf.edge_usage_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, sum(n) AS requests, sum(received) AS bytes_in,
       sum(sent) AS bytes_out, sumIf(n, result = 'HIT') AS cache_hits
FROM (SELECT occurred_at, domain_id, requests AS n, bytes_in AS received, bytes_sent AS sent, cache_status AS result FROM cdnf.edge_count_events WHERE security_action = 'allow')
GROUP BY interval_start, domain_id;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_compression_hourly_mv TO cdnf.edge_compression_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, compression_encoding, compression_profile, compression_fallback,
       sum(n) AS requests, sum(body) AS compressed_bytes, sum(identity) AS uncompressed_bytes
FROM (SELECT occurred_at, domain_id, compression_encoding, compression_profile, compression_fallback, requests AS n, bytes_out AS body, uncompressed_bytes AS identity FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, compression_encoding, compression_profile, compression_fallback;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_volume_1m_mv TO cdnf.edge_volume_1m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfMinute(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country, sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_sent
FROM (SELECT occurred_at, domain_id, pop, region, edge_id, cell, country, requests AS n, bytes_in AS received, bytes_sent AS sent, cache_status AS result FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_count_volume_hourly_mv TO cdnf.edge_volume_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country, sum(n) AS requests, sum(received) AS bytes_in, sum(sent) AS bytes_sent
FROM (SELECT occurred_at, domain_id, pop, region, edge_id, cell, country, requests AS n, bytes_in AS received, bytes_sent AS sent, cache_status AS result FROM cdnf.edge_count_events)
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

-- A sampled raw row stands for sample_weight requests in latency percentiles: these add the other copies to the states only.
CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_traffic_1m_weighted_mv TO cdnf.edge_traffic_1m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfMinute(occurred_at) AS interval_start,
       domain_id,
       pop,
       region,
       edge_id,
       method,
       server_protocol AS protocol,
       ip_version,
       status,
       cache_status,
       origin_role,
       waf_action,
       security_class,
       country,
       quantilesTDigestState(0.5, 0.95, 0.99)(request_time_ms) AS edge_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL) AS origin_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL) AS ttfb_q
FROM cdnf.edge_events
ARRAY JOIN range(toUInt32(greatest(toInt32(sample_weight) - 1, 0))) AS copy
WHERE sample_weight > 1 AND event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_traffic_hourly_weighted_mv TO cdnf.edge_traffic_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start,
       hostname,
       domain_id,
       pop,
       region,
       edge_id,
       method,
       server_protocol AS protocol,
       ip_version,
       status,
       cache_status,
       origin_role,
       waf_action,
       security_class,
       country,
       ssl_protocol,
       ssl_cipher,
       quantilesTDigestState(0.5, 0.95, 0.99)(request_time_ms) AS edge_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL) AS origin_latency_q,
       quantilesTDigestStateIf(0.5, 0.95, 0.99)(ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL) AS ttfb_q
FROM cdnf.edge_events
ARRAY JOIN range(toUInt32(greatest(toInt32(sample_weight) - 1, 0))) AS copy
WHERE sample_weight > 1 AND event_type != 'tls'
GROUP BY interval_start, hostname, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_latency_hourly_weighted_mv TO cdnf.edge_latency_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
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
ARRAY JOIN range(toUInt32(greatest(toInt32(sample_weight) - 1, 0))) AS copy
WHERE sample_weight > 1 AND event_type != 'tls'
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;
