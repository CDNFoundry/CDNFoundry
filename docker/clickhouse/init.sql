CREATE DATABASE IF NOT EXISTS cdnf;

-- The migrations applied to this database, kept by migrate.sh.
CREATE TABLE IF NOT EXISTS cdnf.schema_migrations (name String, checksum FixedString(64), applied_at DateTime DEFAULT now()) ENGINE = MergeTree ORDER BY name;

CREATE TABLE IF NOT EXISTS cdnf.edge_events
(
    occurred_at DateTime64(3, 'UTC'),
    event_id UUID DEFAULT generateUUIDv4(),
    domain_id UInt64,
    hostname String,
    method LowCardinality(String),
    path String,
    status UInt16,
    bytes_in UInt64,
    bytes_out UInt64,
    cache_status LowCardinality(String),
    origin_latency_ms Nullable(UInt32),
    origin_error String,
    origin_role LowCardinality(String) DEFAULT 'primary',
    origin_transition LowCardinality(String) DEFAULT 'none',
    tls_error String,
    security_action LowCardinality(String),
    security_reason LowCardinality(String),
    edge_id LowCardinality(String),
    client_ip String,
    country LowCardinality(String),
    continent LowCardinality(String),
    user_agent String,
    referrer String,
    event_type LowCardinality(String) DEFAULT 'request',
    compression_encoding LowCardinality(String) DEFAULT 'identity',
    compression_ratio Float32 DEFAULT 1,
    compression_profile LowCardinality(String) DEFAULT 'off',
    compression_fallback LowCardinality(String) DEFAULT 'none',
    waf_profile LowCardinality(String) DEFAULT 'off',
    waf_rule_id UInt32 DEFAULT 0,
    waf_rule_ids String DEFAULT '',
    waf_score UInt16 DEFAULT 0,
    waf_action LowCardinality(String) DEFAULT 'off',
    waf_processing_us UInt32 DEFAULT 0,
    waf_body_limit LowCardinality(String) DEFAULT 'none',
    waf_exclusion_id UInt64 DEFAULT 0,
    waf_engine LowCardinality(String) DEFAULT '',
    upload_verdict LowCardinality(String) DEFAULT '',
    upload_reason LowCardinality(String) DEFAULT '',
    upload_engine LowCardinality(String) DEFAULT '',
    security_rule LowCardinality(String) DEFAULT '',
    shadow_rule String DEFAULT '',
    challenge_stage LowCardinality(String) DEFAULT '',
    challenge_solve_ms UInt32 DEFAULT 0,
    client_key String DEFAULT '',
    snapshot_sequence UInt64 DEFAULT 0,
    request_rule LowCardinality(String) DEFAULT '',
    client_report String DEFAULT '',
    attack_score UInt8 DEFAULT 0,
    attack_score_sqli UInt8 DEFAULT 0,
    attack_score_xss UInt8 DEFAULT 0,
    attack_score_rce UInt8 DEFAULT 0,
    request_time_ms UInt32 DEFAULT 0,
    upstream_connect_ms Nullable(UInt32),
    upstream_header_ms Nullable(UInt32),
    edge_ttfb_ms Nullable(UInt32),
    server_protocol LowCardinality(String) DEFAULT '',
    ssl_protocol LowCardinality(String) DEFAULT '',
    ssl_cipher LowCardinality(String) DEFAULT '',
    ip_version LowCardinality(String) DEFAULT '',
    scheme LowCardinality(String) DEFAULT '',
    request_id String DEFAULT '',
    query_hash String DEFAULT '',
    bytes_sent UInt64 DEFAULT 0,
    asn UInt32 DEFAULT 0,
    pop LowCardinality(String) DEFAULT '',
    region LowCardinality(String) DEFAULT '',
    security_class LowCardinality(String) DEFAULT '',
    cell LowCardinality(String) DEFAULT '',
    requested_hostname String DEFAULT ''
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(occurred_at)
ORDER BY (domain_id, occurred_at, event_id)
TTL occurred_at + INTERVAL 7 DAY DELETE
SETTINGS index_granularity = 8192;

CREATE TABLE IF NOT EXISTS cdnf.dns_events
(
    occurred_at DateTime64(3, 'UTC'),
    event_id UUID DEFAULT generateUUIDv4(),
    domain_id UInt64 DEFAULT 0,
    zone String,
    qname String,
    qtype LowCardinality(String),
    rcode LowCardinality(String),
    client_ip String,
    dns_cluster LowCardinality(String),
    country LowCardinality(String),
    continent LowCardinality(String),
    outcome LowCardinality(String),
    asn UInt32 DEFAULT 0,
    pop LowCardinality(String) DEFAULT '',
    region LowCardinality(String) DEFAULT '',
    security_class LowCardinality(String) DEFAULT ''
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(occurred_at)
ORDER BY (domain_id, zone, occurred_at, event_id)
TTL occurred_at + INTERVAL 7 DAY DELETE
SETTINGS index_granularity = 8192;

-- sample_weight: how many requests this row stands for when the domain's raw rows are sampled (1 for every other row).
-- counted: 1 when the request is also in an edge_count_events record, so the rollup views do not count this row again.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS sample_weight UInt16 DEFAULT 1;
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS counted UInt8 DEFAULT 0;

CREATE TABLE IF NOT EXISTS cdnf.edge_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, hostname String,
    status UInt16, cache_status LowCardinality(String), country LowCardinality(String),
    continent LowCardinality(String), edge_id LowCardinality(String),
    requests UInt64, bytes_in UInt64, bytes_out UInt64,
    origin_latency_sum UInt64, origin_latency_samples UInt64,
    origin_errors UInt64, tls_failures UInt64, security_blocks UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, status, cache_status, country, continent, edge_id)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_hourly_mv TO cdnf.edge_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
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

CREATE TABLE IF NOT EXISTS cdnf.security_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, attack_band UInt8,
    action LowCardinality(String), reason LowCardinality(String),
    country LowCardinality(String), asn UInt32, requests UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, attack_band, action, reason, country, asn)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.security_hourly_mv TO cdnf.security_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id,
       multiIf(attack_score = 0, 0, attack_score < 20, 1, attack_score < 40, 2, attack_score < 60, 3, attack_score < 80, 4, 5) AS attack_band,
       multiIf(security_action = 'block', 'blocked', security_rule != '', 'logged', 'allowed') AS action,
       security_reason AS reason, country, asn, countIf(counted = 0) AS requests
FROM cdnf.edge_events
WHERE event_type = 'request'
GROUP BY interval_start, domain_id, attack_band, action, reason, country, asn;

-- Who was refused, by hour: the Investigate summary ranks the refused requests of a day without reading every stored event.
-- It holds client addresses, so it is kept as long as the raw events and no longer. A name no domain serves is whatever the
-- client sent, so it is not kept. A refused request always has its own raw row, also where the other rows are sampled.
CREATE TABLE IF NOT EXISTS cdnf.refused_hourly
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    reason LowCardinality(String),
    rule LowCardinality(String),
    asn UInt32,
    client_ip String,
    hostname String,
    requests UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMMDD(interval_start)
ORDER BY (domain_id, interval_start, reason, rule, asn, client_ip, hostname)
TTL interval_start + INTERVAL 7 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.refused_hourly_mv TO cdnf.refused_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, security_reason AS reason, security_rule AS rule, asn, client_ip,
       if(domain_id = 0, '', hostname) AS hostname, count() AS requests
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_action = 'block'
GROUP BY interval_start, domain_id, reason, rule, asn, client_ip, hostname;

-- One row per domain, hour, step, and solve time band. The band keeps the rollup small: no visitor, client, or path label.
CREATE TABLE IF NOT EXISTS cdnf.challenge_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, stage LowCardinality(String),
    solve_band LowCardinality(String), requests UInt64, solve_ms UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, stage, solve_band)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.challenge_hourly_mv TO cdnf.challenge_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, challenge_stage AS stage,
       multiIf(challenge_stage != 'solved', '', challenge_solve_ms < 2000, 'under 2 s', challenge_solve_ms < 5000, '2 to 5 s',
               challenge_solve_ms < 15000, '5 to 15 s', challenge_solve_ms < 60000, '15 to 60 s', 'over 60 s') AS solve_band,
       count() AS requests, sum(challenge_solve_ms) AS solve_ms
FROM cdnf.edge_events
WHERE event_type = 'request' AND challenge_stage != ''
GROUP BY interval_start, domain_id, stage, solve_band;

CREATE TABLE IF NOT EXISTS cdnf.rule_matches_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, rule_ref LowCardinality(String),
    mode LowCardinality(String), requests UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, rule_ref, mode)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.rule_matches_enforced_mv TO cdnf.rule_matches_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, security_rule AS rule_ref, 'enforce' AS mode, count() AS requests
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_rule != '' AND security_rule != 'waf'
GROUP BY interval_start, domain_id, rule_ref;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.rule_matches_shadow_mv TO cdnf.rule_matches_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, arrayJoin(splitByChar(',', shadow_rule)) AS rule_ref, 'shadow' AS mode, count() AS requests
FROM cdnf.edge_events
WHERE event_type = 'request' AND shadow_rule != ''
GROUP BY interval_start, domain_id, rule_ref;

CREATE TABLE IF NOT EXISTS cdnf.dns_hourly
(
    interval_start DateTime('UTC'), domain_id UInt64, zone String,
    qtype LowCardinality(String), rcode LowCardinality(String),
    country LowCardinality(String), continent LowCardinality(String),
    dns_cluster LowCardinality(String), queries UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, zone, interval_start, qtype, rcode, country, continent, dns_cluster)
TTL interval_start + INTERVAL 400 DAY DELETE;

-- The zones this platform serves, published by Laravel as complete snapshots (one generation each).
-- The dictionary below always reads the newest generation, so a zone that was removed stops
-- being matched once the next snapshot lands.
CREATE TABLE IF NOT EXISTS cdnf.served_zones
(
    generation UInt64, zone String, domain_id UInt64
)
ENGINE = MergeTree
ORDER BY (generation, zone)
TTL toDateTime(generation) + INTERVAL 2 DAY DELETE;

CREATE DICTIONARY IF NOT EXISTS cdnf.served_zone_dictionary
(
    zone String, domain_id UInt64
)
PRIMARY KEY zone
SOURCE(CLICKHOUSE(USER 'cdnf_dictionary' QUERY 'SELECT zone, domain_id FROM cdnf.served_zones WHERE generation = (SELECT max(generation) FROM cdnf.served_zones)'))
LAYOUT(COMPLEX_KEY_HASHED())
LIFETIME(MIN 30 MAX 90);

-- The domain of the longest served zone that contains the query name, from the same dictionary the DNS rollup uses, stored
-- with each event when it is inserted. DNSdist's events carry no domain id, so without it a domain's raw DNS events could only
-- be found by name. Parts stored before this column existed compute it when read, from today's dictionary.
ALTER TABLE cdnf.dns_events
    ADD COLUMN IF NOT EXISTS served_domain_id UInt64 MATERIALIZED dictGetOrDefault('cdnf.served_zone_dictionary', 'domain_id', tuple(arrayFirst(candidate -> dictHas('cdnf.served_zone_dictionary', tuple(candidate)), arrayMap(position -> arrayStringConcat(arraySlice(splitByChar('.', lower(trimRight(qname, '.'))), position), '.'), range(1, length(splitByChar('.', lower(trimRight(qname, '.')))) + 1)))), toUInt64(0));
ALTER TABLE cdnf.dns_events
    ADD INDEX IF NOT EXISTS served_domain served_domain_id TYPE set(256) GRANULARITY 4;

-- When each raw event became readable, set by ClickHouse as the row is inserted; Log Push reads late rows by it.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS ingested_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC');
ALTER TABLE cdnf.dns_events ADD COLUMN IF NOT EXISTS ingested_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC');

-- The rollup is keyed by the served zone and its domain, never by the queried name. A query name is
-- matched to the longest served zone that is a suffix of it; a name inside no served zone (for
-- example a REFUSED query for someone else's domain) falls into one bucket with an empty zone. A
-- random-subdomain flood therefore adds rows in proportion to the zones it hits, not to its names.
CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.dns_hourly_mv TO cdnf.dns_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start,
       dictGetOrDefault('cdnf.served_zone_dictionary', 'domain_id', tuple(served_zone), toUInt64(0)) AS domain_id,
       served_zone AS zone, qtype, rcode, country, continent, dns_cluster, count() AS queries
FROM
(
    SELECT *, arrayFirst(candidate -> dictHas('cdnf.served_zone_dictionary', tuple(candidate)),
        arrayMap(position -> arrayStringConcat(arraySlice(splitByChar('.', lower(trimRight(qname, '.'))), position), '.'),
                 range(1, length(splitByChar('.', lower(trimRight(qname, '.')))) + 1))) AS served_zone
    FROM cdnf.dns_events
)
GROUP BY interval_start, domain_id, zone, qtype, rcode, country, continent, dns_cluster;

-- The busiest query names per hour and served zone, kept in a bounded sketch (at most 20 per row), so
-- an operator can see what is being asked without keeping every name for years.
CREATE TABLE IF NOT EXISTS cdnf.dns_top_names
(
    interval_start DateTime('UTC'), domain_id UInt64, zone String,
    names AggregateFunction(topK(20), String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, zone, interval_start)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.dns_top_names_mv TO cdnf.dns_top_names DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start,
       dictGet('cdnf.served_zone_dictionary', 'domain_id', tuple(served_zone)) AS domain_id,
       served_zone AS zone, topKState(20)(lower(trimRight(qname, '.'))) AS names
FROM
(
    SELECT *, arrayFirst(candidate -> dictHas('cdnf.served_zone_dictionary', tuple(candidate)),
        arrayMap(position -> arrayStringConcat(arraySlice(splitByChar('.', lower(trimRight(qname, '.'))), position), '.'),
                 range(1, length(splitByChar('.', lower(trimRight(qname, '.')))) + 1))) AS served_zone
    FROM cdnf.dns_events
)
WHERE served_zone != ''
GROUP BY interval_start, domain_id, zone;

CREATE TABLE IF NOT EXISTS cdnf.edge_daily AS cdnf.edge_hourly
ENGINE = SummingMergeTree PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, status, cache_status, country, continent, edge_id)
TTL interval_start + INTERVAL 3 YEAR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_daily_mv TO cdnf.edge_daily DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfDay(interval_start) AS interval_start, domain_id, hostname, status, cache_status,
       country, continent, edge_id, sum(requests) AS requests, sum(bytes_in) AS bytes_in,
       sum(bytes_out) AS bytes_out, sum(origin_latency_sum) AS origin_latency_sum,
       sum(origin_latency_samples) AS origin_latency_samples, sum(origin_errors) AS origin_errors,
       sum(tls_failures) AS tls_failures, sum(security_blocks) AS security_blocks
FROM cdnf.edge_hourly GROUP BY interval_start, domain_id, hostname, status, cache_status, country, continent, edge_id;

CREATE TABLE IF NOT EXISTS cdnf.dns_daily AS cdnf.dns_hourly
ENGINE = SummingMergeTree PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, zone, interval_start, qtype, rcode, country, continent, dns_cluster)
TTL interval_start + INTERVAL 3 YEAR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.dns_daily_mv TO cdnf.dns_daily DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfDay(interval_start) AS interval_start, domain_id, zone, qtype, rcode,
       country, continent, dns_cluster, sum(queries) AS queries
FROM cdnf.dns_hourly GROUP BY interval_start, domain_id, zone, qtype, rcode, country, continent, dns_cluster;

-- Live and NOC panels read the 1-minute rollup, kept 48 hours. It has no hostname, TLS, or cipher key.
CREATE TABLE IF NOT EXISTS cdnf.edge_traffic_1m
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    pop LowCardinality(String),
    region LowCardinality(String),
    edge_id LowCardinality(String),
    method LowCardinality(String),
    protocol LowCardinality(String),
    ip_version LowCardinality(String),
    status UInt16,
    cache_status LowCardinality(String),
    origin_role LowCardinality(String),
    waf_action LowCardinality(String),
    security_class LowCardinality(String),
    country LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64),
    bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64),
    origin_latency_sum SimpleAggregateFunction(sum, UInt64),
    origin_latency_samples SimpleAggregateFunction(sum, UInt64),
    origin_errors SimpleAggregateFunction(sum, UInt64),
    security_blocks SimpleAggregateFunction(sum, UInt64),
    edge_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    origin_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    ttfb_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMMDD(interval_start)
ORDER BY (domain_id, interval_start, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country)
TTL interval_start + INTERVAL 48 HOUR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_traffic_1m_mv TO cdnf.edge_traffic_1m DEFINER = cdnf SQL SECURITY DEFINER AS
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

CREATE TABLE IF NOT EXISTS cdnf.edge_traffic_hourly
(
    interval_start DateTime('UTC'),
    hostname String,
    domain_id UInt64,
    pop LowCardinality(String),
    region LowCardinality(String),
    edge_id LowCardinality(String),
    method LowCardinality(String),
    protocol LowCardinality(String),
    ip_version LowCardinality(String),
    status UInt16,
    cache_status LowCardinality(String),
    origin_role LowCardinality(String),
    waf_action LowCardinality(String),
    security_class LowCardinality(String),
    country LowCardinality(String),
    ssl_protocol LowCardinality(String),
    ssl_cipher LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64),
    bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64),
    origin_latency_sum SimpleAggregateFunction(sum, UInt64),
    origin_latency_samples SimpleAggregateFunction(sum, UInt64),
    origin_errors SimpleAggregateFunction(sum, UInt64),
    security_blocks SimpleAggregateFunction(sum, UInt64),
    edge_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    origin_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    ttfb_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_traffic_hourly_mv TO cdnf.edge_traffic_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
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

CREATE TABLE IF NOT EXISTS cdnf.edge_traffic_daily
(
    interval_start DateTime('UTC'),
    hostname String,
    domain_id UInt64,
    pop LowCardinality(String),
    region LowCardinality(String),
    edge_id LowCardinality(String),
    method LowCardinality(String),
    protocol LowCardinality(String),
    ip_version LowCardinality(String),
    status UInt16,
    cache_status LowCardinality(String),
    origin_role LowCardinality(String),
    waf_action LowCardinality(String),
    security_class LowCardinality(String),
    country LowCardinality(String),
    ssl_protocol LowCardinality(String),
    ssl_cipher LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64),
    bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64),
    origin_latency_sum SimpleAggregateFunction(sum, UInt64),
    origin_latency_samples SimpleAggregateFunction(sum, UInt64),
    origin_errors SimpleAggregateFunction(sum, UInt64),
    security_blocks SimpleAggregateFunction(sum, UInt64),
    edge_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    origin_latency_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    ttfb_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher)
TTL interval_start + INTERVAL 3 YEAR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_traffic_daily_mv TO cdnf.edge_traffic_daily DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfDay(interval_start) AS interval_start, hostname, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher,
       sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_sent) AS bytes_sent,
       sum(origin_latency_sum) AS origin_latency_sum, sum(origin_latency_samples) AS origin_latency_samples,
       sum(origin_errors) AS origin_errors, sum(security_blocks) AS security_blocks,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(edge_latency_q) AS edge_latency_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(origin_latency_q) AS origin_latency_q,
       quantilesTDigestMergeState(0.5, 0.95, 0.99)(ttfb_q) AS ttfb_q
FROM cdnf.edge_traffic_hourly
GROUP BY interval_start, hostname, domain_id, pop, region, edge_id, method, protocol, ip_version, status, cache_status, origin_role, waf_action, security_class, country, ssl_protocol, ssl_cipher;

-- Response times by hour and day, keyed only by what the response time panel reads.
-- One histogram of all eight response time measures for each row, in place of one percentile state per measure: a slot is
-- measure * 256 + step, and its value is the number of requests in it. Step 0 is a time of zero; step n covers the times from
-- 2^((n - 1) / 4) up to 2^(n / 4), so four steps double the time and a step is about 19 percent wide. Measures: 0 total, 1 edge
-- first byte, 2 edge processing, 3 WAF (microseconds), 4 origin connect, 5 origin first byte, 6 origin response, 7 content transfer.
-- The state and sample columns are not written; they hold the history of a database that is older than `timings`.
CREATE TABLE IF NOT EXISTS cdnf.edge_latency_hourly
(
    interval_start DateTime('UTC') CODEC(ZSTD(6)),
    domain_id UInt64,
    hostname String CODEC(ZSTD(6)),
    country LowCardinality(String) CODEC(ZSTD(6)),
    edge_id LowCardinality(String) CODEC(ZSTD(6)),
    cache_status LowCardinality(String) CODEC(ZSTD(6)),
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
    waf_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    timings SimpleAggregateFunction(sumMap, Map(UInt16, UInt64)) CODEC(ZSTD(6))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, country, edge_id, cache_status)
TTL interval_start + INTERVAL 400 DAY DELETE;

-- Edge processing is the time to the first byte without the wait for the origin. A request that reached the origin but never
-- got its response headers has no split, so it has no processing sample.
CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_latency_hourly_mv TO cdnf.edge_latency_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT interval_start, domain_id, hostname, country, edge_id, cache_status,
       sumMap(mapFromArrays(slots, arrayMap(slot -> toUInt64(1), slots))) AS timings
FROM (
    SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, hostname, country, edge_id, cache_status,
           arrayMap(m -> toUInt16(m.1 * 256 + if(m.2 = 0, 0, 1 + floor(4 * log2(m.2)))), arrayFilter(m -> m.3, [
               (0, request_time_ms, server_protocol != ''),
               (1, ifNull(edge_ttfb_ms, 0), edge_ttfb_ms IS NOT NULL),
               (2, toUInt32(greatest(toInt64(ifNull(edge_ttfb_ms, 0)) - toInt64(ifNull(upstream_header_ms, 0)), 0)), edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)),
               (3, waf_processing_us, waf_processing_us > 0),
               (4, ifNull(upstream_connect_ms, 0), ifNull(upstream_connect_ms, 0) > 0),
               (5, ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL),
               (6, ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL),
               (7, toUInt32(greatest(toInt64(request_time_ms) - toInt64(ifNull(edge_ttfb_ms, 0)), 0)), edge_ttfb_ms IS NOT NULL)
           ])) AS slots
    FROM cdnf.edge_events
    WHERE event_type != 'tls'
)
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;

CREATE TABLE IF NOT EXISTS cdnf.edge_latency_daily
(
    interval_start DateTime('UTC') CODEC(ZSTD(6)),
    domain_id UInt64,
    hostname String CODEC(ZSTD(6)),
    country LowCardinality(String) CODEC(ZSTD(6)),
    edge_id LowCardinality(String) CODEC(ZSTD(6)),
    cache_status LowCardinality(String) CODEC(ZSTD(6)),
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
    waf_q AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), UInt32),
    timings SimpleAggregateFunction(sumMap, Map(UInt16, UInt64)) CODEC(ZSTD(6))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, hostname, country, edge_id, cache_status)
TTL interval_start + INTERVAL 3 YEAR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_latency_daily_mv TO cdnf.edge_latency_daily DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfDay(interval_start) AS interval_start, domain_id, hostname, country, edge_id, cache_status, sumMap(timings) AS timings
FROM cdnf.edge_latency_hourly
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;

-- Bytes per 5-minute interval, per domain and PoP, for 95th-percentile billing. bytes_sent includes headers.
CREATE TABLE IF NOT EXISTS cdnf.edge_usage_5m
(
    interval_start DateTime('UTC'), domain_id UInt64, pop LowCardinality(String), region LowCardinality(String),
    edge_id LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64), bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, pop, region, edge_id)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_usage_5m_mv TO cdnf.edge_usage_5m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfFiveMinutes(occurred_at) AS interval_start, domain_id, pop, region, edge_id,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id;

-- Usage counts what the cell counters count: allowed client requests, never a blocked request or any other event.
CREATE TABLE IF NOT EXISTS cdnf.edge_usage_hourly
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    requests UInt64,
    bytes_in UInt64,
    bytes_out UInt64,
    cache_hits UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start)
TTL interval_start + INTERVAL 400 DAY DELETE;

-- The first hour edge_usage_hourly holds in full; usage of an earlier hour is read from edge_hourly. A new database holds no
-- earlier events, so it starts with the current hour.
CREATE TABLE IF NOT EXISTS cdnf.edge_usage_hourly_start
(
    starts_at DateTime('UTC')
)
ENGINE = MergeTree
ORDER BY tuple();

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_usage_hourly_mv TO cdnf.edge_usage_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, count() AS requests, sum(bytes_in) AS bytes_in,
       sum(bytes_sent) AS bytes_out, countIf(cache_status = 'HIT') AS cache_hits
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_action = 'allow' AND counted = 0
GROUP BY interval_start, domain_id;

INSERT INTO cdnf.edge_usage_hourly_start
SELECT toStartOfHour(now('UTC'))
WHERE (SELECT count() FROM cdnf.edge_usage_hourly_start) = 0;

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
       countIf(counted = 0) AS requests, sumIf(bytes_out, counted = 0) AS compressed_bytes, sumIf(bytes_out * compression_ratio, counted = 0) AS uncompressed_bytes
FROM cdnf.edge_events
GROUP BY interval_start, domain_id, compression_encoding, compression_profile, compression_fallback;

-- Traffic volume with direction, kept small: download is bytes_sent (response including headers) and
-- upload is bytes_in (the request length from the client). The key carries exactly the four views an
-- operator asks for (edge, cell, domain, country) and nothing per-hostname, per-path, or per-client.
CREATE TABLE IF NOT EXISTS cdnf.edge_volume_1m
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    pop LowCardinality(String),
    region LowCardinality(String),
    edge_id LowCardinality(String),
    cell LowCardinality(String),
    country LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64),
    bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMMDD(interval_start)
ORDER BY (domain_id, interval_start, pop, region, edge_id, cell, country)
TTL interval_start + INTERVAL 48 HOUR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_volume_1m_mv TO cdnf.edge_volume_1m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfMinute(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

CREATE TABLE IF NOT EXISTS cdnf.edge_volume_hourly
(
    interval_start DateTime('UTC'),
    domain_id UInt64,
    pop LowCardinality(String),
    region LowCardinality(String),
    edge_id LowCardinality(String),
    cell LowCardinality(String),
    country LowCardinality(String),
    requests SimpleAggregateFunction(sum, UInt64),
    bytes_in SimpleAggregateFunction(sum, UInt64),
    bytes_sent SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (domain_id, interval_start, pop, region, edge_id, cell, country)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.edge_volume_hourly_mv TO cdnf.edge_volume_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, pop, region, edge_id, cell, country,
       countIf(counted = 0) AS requests, sumIf(bytes_in, counted = 0) AS bytes_in, sumIf(bytes_sent, counted = 0) AS bytes_sent
FROM cdnf.edge_events
WHERE event_type != 'tls'
GROUP BY interval_start, domain_id, pop, region, edge_id, cell, country;

-- Handshake failures by PoP, reason, and protocol. The SNI is attacker-chosen, so it stays in the raw table only.
CREATE TABLE IF NOT EXISTS cdnf.tls_failures_hourly
(
    interval_start DateTime('UTC'), pop LowCardinality(String), region LowCardinality(String), edge_id LowCardinality(String),
    reason LowCardinality(String), ssl_protocol LowCardinality(String), failures SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(interval_start)
ORDER BY (interval_start, pop, region, edge_id, reason, ssl_protocol)
TTL interval_start + INTERVAL 400 DAY DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.tls_failures_hourly_mv TO cdnf.tls_failures_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, pop, region, edge_id, tls_error AS reason, ssl_protocol, count() AS failures
FROM cdnf.edge_events
WHERE event_type = 'tls'
GROUP BY interval_start, pop, region, edge_id, reason, ssl_protocol;

-- Authoritative DNS by PoP for live panels and flood detection, kept 48 hours.
CREATE TABLE IF NOT EXISTS cdnf.dns_traffic_1m
(
    interval_start DateTime('UTC'), pop LowCardinality(String), region LowCardinality(String),
    qtype LowCardinality(String), rcode LowCardinality(String), outcome LowCardinality(String),
    queries SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMMDD(interval_start)
ORDER BY (interval_start, pop, region, qtype, rcode, outcome)
TTL interval_start + INTERVAL 48 HOUR DELETE;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.dns_traffic_1m_mv TO cdnf.dns_traffic_1m DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfMinute(occurred_at) AS interval_start, pop, region, qtype, rcode, outcome, count() AS queries
FROM cdnf.dns_events
GROUP BY interval_start, pop, region, qtype, rcode, outcome;

CREATE TABLE IF NOT EXISTS cdnf.origin_probe_observations
(
    observed_at DateTime64(3, 'UTC'),
    observation_version UInt64,
    probe_expires_at DateTime('UTC'),
    domain_id UInt64,
    record_id UInt64,
    probe_id UUID,
    edge_id UUID,
    origin_role LowCardinality(String),
    signal LowCardinality(String),
    probe_group LowCardinality(String),
    origin_checksum FixedString(64),
    address_family UInt8,
    status LowCardinality(String),
    failure_reason LowCardinality(String),
    latency_ms Nullable(UInt32),
    http_status Nullable(UInt16)
)
ENGINE = ReplacingMergeTree(observation_version)
PARTITION BY toYYYYMM(probe_expires_at)
ORDER BY (domain_id, probe_id)
TTL observed_at + INTERVAL 7 DAY DELETE;

-- One platform-wide snapshot per completed UTC day. FINAL selects the latest revision.
CREATE TABLE IF NOT EXISTS cdnf.assistant_usage_daily (
    day Date,
    observed_at DateTime64(6, 'UTC'),
    connection_tests UInt64,
    replies UInt64,
    tokens_reserved UInt64,
    succeeded UInt64,
    failed UInt64,
    cancelled UInt64
) ENGINE = ReplacingMergeTree(observed_at)
PARTITION BY toYYYYMM(day)
ORDER BY day
TTL day + INTERVAL 180 DAY DELETE;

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

-- Count records carry an id from the collector while telemetry goes through hubs or a cluster. Stored batches of a
-- replicated table are recognised by their content, and without an id two identical counts would pass for one retry.
ALTER TABLE cdnf.edge_count_events ADD COLUMN IF NOT EXISTS event_id UUID;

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
SELECT interval_start, domain_id, hostname, country, edge_id, cache_status,
       sumMap(mapFromArrays(slots, arrayMap(slot -> toUInt64(sample_weight - 1), slots))) AS timings
FROM (
    SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, hostname, country, edge_id, cache_status, sample_weight,
           arrayMap(m -> toUInt16(m.1 * 256 + if(m.2 = 0, 0, 1 + floor(4 * log2(m.2)))), arrayFilter(m -> m.3, [
               (0, request_time_ms, server_protocol != ''),
               (1, ifNull(edge_ttfb_ms, 0), edge_ttfb_ms IS NOT NULL),
               (2, toUInt32(greatest(toInt64(ifNull(edge_ttfb_ms, 0)) - toInt64(ifNull(upstream_header_ms, 0)), 0)), edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)),
               (3, waf_processing_us, waf_processing_us > 0),
               (4, ifNull(upstream_connect_ms, 0), ifNull(upstream_connect_ms, 0) > 0),
               (5, ifNull(upstream_header_ms, 0), upstream_header_ms IS NOT NULL),
               (6, ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL),
               (7, toUInt32(greatest(toInt64(request_time_ms) - toInt64(ifNull(edge_ttfb_ms, 0)), 0)), edge_ttfb_ms IS NOT NULL)
           ])) AS slots
    FROM cdnf.edge_events
    WHERE sample_weight > 1 AND event_type != 'tls'
)
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;

-- A search for one client address or one request ID reads only the blocks that can hold it, not every stored event of the
-- window. Parts stored before this migration have no index and are read in full until they age out with the raw retention.
ALTER TABLE cdnf.edge_events
    ADD INDEX IF NOT EXISTS client_address client_ip TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE cdnf.edge_events
    ADD INDEX IF NOT EXISTS request_identity request_id TYPE bloom_filter(0.01) GRANULARITY 1;

-- An administrator's search of every domain for a network or an AS number reads only its own rows, from a copy of the few
-- columns such a search adds up, sorted by client address and by AS number. ClickHouse keeps each copy inside the parts of
-- edge_events, so it leaves with them. Parts stored before this migration have none and are read in full until they age out
-- with the raw retention. Their blocks are small, because a network has a few rows in every part. To take a copy away again: ALTER TABLE cdnf.edge_events DROP PROJECTION by_client, or by_asn.
ALTER TABLE cdnf.edge_events
    ADD PROJECTION IF NOT EXISTS by_client
    (SELECT occurred_at, domain_id, client_ip, asn, country, path, status, security_action, security_reason, security_rule, shadow_rule, bytes_sent, sample_weight, event_type
     ORDER BY toIPv6OrDefault(client_ip)) WITH SETTINGS (index_granularity = 1024);
ALTER TABLE cdnf.edge_events
    ADD PROJECTION IF NOT EXISTS by_asn
    (SELECT occurred_at, domain_id, client_ip, asn, country, path, status, security_action, security_reason, security_rule, shadow_rule, bytes_sent, sample_weight, event_type
     ORDER BY (asn, occurred_at)) WITH SETTINGS (index_granularity = 1024);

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
