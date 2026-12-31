-- One histogram of all eight response time measures for each row, in place of one percentile state per measure: a slot is
-- measure * 256 + step, and its value is the number of requests in it. Step 0 is a time of zero; step n covers the times from
-- 2^((n - 1) / 4) up to 2^(n / 4), so four steps double the time and a step is about 19 percent wide. Measures: 0 total, 1 edge
-- first byte, 2 edge processing, 3 WAF (microseconds), 4 origin connect, 5 origin first byte, 6 origin response, 7 content transfer.
-- Adding up counts is many times faster than merging percentile states, and they take about a quarter of the space. The state and
-- sample columns keep the history from before this migration and are not written any more; AnalyticsStore reads them for
-- the days up to this migration.
ALTER TABLE cdnf.edge_latency_hourly ADD COLUMN IF NOT EXISTS timings SimpleAggregateFunction(sumMap, Map(UInt16, UInt64)) CODEC(ZSTD(6));
ALTER TABLE cdnf.edge_latency_daily ADD COLUMN IF NOT EXISTS timings SimpleAggregateFunction(sumMap, Map(UInt16, UInt64)) CODEC(ZSTD(6));

-- The keys of a row are now a visible part of its size. This changes no stored part; new parts and merges use the codec.
ALTER TABLE cdnf.edge_latency_hourly
    MODIFY COLUMN interval_start DateTime('UTC') CODEC(ZSTD(6)),
    MODIFY COLUMN hostname String CODEC(ZSTD(6)),
    MODIFY COLUMN country LowCardinality(String) CODEC(ZSTD(6)),
    MODIFY COLUMN edge_id LowCardinality(String) CODEC(ZSTD(6)),
    MODIFY COLUMN cache_status LowCardinality(String) CODEC(ZSTD(6));
ALTER TABLE cdnf.edge_latency_daily
    MODIFY COLUMN interval_start DateTime('UTC') CODEC(ZSTD(6)),
    MODIFY COLUMN hostname String CODEC(ZSTD(6)),
    MODIFY COLUMN country LowCardinality(String) CODEC(ZSTD(6)),
    MODIFY COLUMN edge_id LowCardinality(String) CODEC(ZSTD(6)),
    MODIFY COLUMN cache_status LowCardinality(String) CODEC(ZSTD(6));

-- The daily view first, so no hourly row is written that it cannot read.
ALTER TABLE cdnf.edge_latency_daily_mv MODIFY QUERY
SELECT toStartOfDay(interval_start) AS interval_start, domain_id, hostname, country, edge_id, cache_status, sumMap(timings) AS timings
FROM cdnf.edge_latency_hourly
GROUP BY interval_start, domain_id, hostname, country, edge_id, cache_status;

ALTER TABLE cdnf.edge_latency_hourly_mv MODIFY QUERY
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

-- A sampled raw row stands for sample_weight requests: this view adds the other copies.
ALTER TABLE cdnf.edge_latency_hourly_weighted_mv MODIFY QUERY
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
