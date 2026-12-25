-- A request that a wildcard answered is stored with the wildcard as its hostname, so the rollups stay bounded however
-- many names visitors invent. The raw row also keeps the name that was asked for; it is empty on every other row.
ALTER TABLE cdnf.edge_events ADD COLUMN IF NOT EXISTS requested_hostname String DEFAULT '';
