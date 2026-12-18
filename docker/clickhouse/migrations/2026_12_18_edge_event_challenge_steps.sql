-- The challenge step a request was (page: the check page was served; solved: an accepted answer) and how long the answer
-- took from its page being issued. Pages without a matching answer are checks the visitor abandoned.
ALTER TABLE cdnf.edge_events
    ADD COLUMN IF NOT EXISTS challenge_stage LowCardinality(String) DEFAULT '' AFTER shadow_rule;

ALTER TABLE cdnf.edge_events
    ADD COLUMN IF NOT EXISTS challenge_solve_ms UInt32 DEFAULT 0 AFTER challenge_stage;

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
