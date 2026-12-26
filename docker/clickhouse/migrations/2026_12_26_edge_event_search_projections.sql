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
