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

-- The refused requests still stored, once. Rows are inserted as they are read and summed by the merges, so this needs little
-- memory. It runs before the view exists, so no request is counted twice.
INSERT INTO cdnf.refused_hourly
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, security_reason AS reason, security_rule AS rule, asn, client_ip,
       if(domain_id = 0, '', hostname) AS hostname, 1 AS requests
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_action = 'block'
  AND (SELECT count() FROM cdnf.refused_hourly) = 0;

CREATE MATERIALIZED VIEW IF NOT EXISTS cdnf.refused_hourly_mv TO cdnf.refused_hourly DEFINER = cdnf SQL SECURITY DEFINER AS
SELECT toStartOfHour(occurred_at) AS interval_start, domain_id, security_reason AS reason, security_rule AS rule, asn, client_ip,
       if(domain_id = 0, '', hostname) AS hostname, count() AS requests
FROM cdnf.edge_events
WHERE event_type = 'request' AND security_action = 'block'
GROUP BY interval_start, domain_id, reason, rule, asn, client_ip, hostname;
