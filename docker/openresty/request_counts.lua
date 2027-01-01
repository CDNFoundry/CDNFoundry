-- Exact request counts for domains that keep only some raw rows. A cell writes a raw row only for errors, security events
-- and a sample of such a domain's requests, so it counts every one of its requests here: in a table of the worker, moved every
-- two seconds to a bounded queue in shared memory, and sent from there to Vector with an acknowledged HTTP request. The queue
-- outlives a reload and a stopped Vector. Nothing here runs while a request waits, and a failure never changes a response.
local cjson = require "cjson.safe"

local M = {}

local FLUSH_SECONDS = 2
-- One record of the queue holds at most this many combinations, and a worker holds at most this many before it flushes early.
local RECORDS_PER_BATCH = 100
local MAXIMUM_KEYS = 1000
local SENDS_PER_TICK = 20

local pending, size = {}, 0
-- Handshakes with origins, by version, group and result: a handful of combinations.
local handshakes = {}
local proof

-- The runtime sets the value that proves a record came from this cell.
function M.authenticate(value) proof = value end

local function queue() return ngx.shared.request_counts end

-- A queue that is full (Vector unreachable for a long time) refuses a batch; its requests are counted as dropped and logged.
local function drop(requests, reason)
    local total = queue():incr("dropped", requests, 0)
    if queue():add("dropped_logged", true, 60) then
        ngx.log(ngx.ERR, "request count queue refused a batch (", reason, "); requests not counted since start: ", total)
    end
end

local function enqueue(records, requests)
    local ok, err = queue():lpush("batches", cjson.encode(records))
    if not ok then drop(requests, err) end
end

-- Counts one handshake with an origin. It travels as a count record of zero requests, so a collector of an earlier release adds
-- nothing for it.
function M.handshake(version, group, result)
    local key = version .. "\31" .. group .. "\31" .. result
    local record = handshakes[key]
    if not record then
        record = {
            event_type = "request_count", domain_id = 0, hostname = "", status = 0, requests = 0, origin_tls_version = version,
            origin_tls_group = group, origin_tls_result = result, origin_handshakes = 0,
        }
        handshakes[key] = record
    end
    record.origin_handshakes = record.origin_handshakes + 1
    if ngx.worker.exiting() then M.flush() end
end

local function flush_handshakes()
    if not proof or next(handshakes) == nil then return end
    local records = {}
    for _, record in pairs(handshakes) do
        record.telemetry_proof, record.occurred_at = proof, os.date("!%Y-%m-%dT%H:%M:%SZ", ngx.time())
        records[#records + 1] = record
    end
    handshakes = {}
    enqueue(records, 0)
end

function M.flush()
    flush_handshakes()
    if size == 0 then return end
    local taken = pending
    pending, size = {}, 0
    local records, requests = {}, 0
    for _, record in pairs(taken) do
        records[#records + 1] = record
        requests = requests + record.requests
        if #records == RECORDS_PER_BATCH then
            enqueue(records, requests)
            records, requests = {}, 0
        end
    end
    if #records > 0 then enqueue(records, requests) end
end

-- The same reading of a list of upstream values ("0.004, 0.120") as the telemetry pipeline: the last attempt counts.
local function origin_milliseconds(value)
    local last = value and value:match("([0-9]+%.[0-9]+)$")
    local seconds = tonumber(last)
    if not seconds or seconds > 3600 then return nil end
    return math.floor(seconds * 1000)
end

-- Scores are kept as the middle of the band the security rollup reads, so they add five values and not ninety-nine.
local function attack_band(score)
    if score < 1 then return 0 end
    if score < 20 then return 10 end
    if score < 40 then return 30 end
    if score < 60 then return 50 end
    if score < 80 then return 70 end
    return 90
end

-- Counts one finished request. Called from the log phase, for a request whose raw row (if any) is marked as counted.
function M.count(telemetry_proof)
    local var = ngx.var
    local now = ngx.time()
    local minute = now - now % 60
    local upstream = var.upstream_status or ""
    local ip = var.cdn_client_ip or ""
    local dimensions = {
        var.cdn_domain_id, (var.cdn_served_name or "") ~= "" and var.cdn_served_name or var.host or "", var.request_method or "GET", tostring(ngx.status), var.cdn_cache_outcome or var.upstream_cache_status or "",
        var.cdn_country or "ZZ", var.cdn_continent or "ZZ", var.cdn_asn or "0", var.cdn_edge_id or "unknown", var.server_protocol or "",
        var.ssl_protocol or "", var.ssl_cipher or "", ip:find(":", 1, true) and "6" or (ip ~= "" and "4" or ""),
        var.upstream_http_x_cdnf_origin == "backup" and "backup" or "primary", upstream:find("5%d%d") and "502" or "",
        var.sent_http_content_encoding or "", var.cdn_compression_profile or "off", var.cdn_compression_fallback or "none",
        var.cdn_security_action_logged or "allow", var.cdn_security_reason_logged or "", var.cdn_waf_action or "off",
        var.cdn_waf_body_limit or "none", attack_band(tonumber(var.cdn_attack_score) or 0),
        var.cdn_tls_group or "",
    }
    local key = minute .. "\31" .. table.concat(dimensions, "\31")
    local record = pending[key]
    if not record then
        if size >= MAXIMUM_KEYS then M.flush() end
        proof = telemetry_proof
        record = {
            event_type = "request_count", telemetry_proof = proof, occurred_at = os.date("!%Y-%m-%dT%H:%M:%SZ", minute),
            domain_id = tonumber(dimensions[1]) or 0, hostname = dimensions[2], method = dimensions[3], status = ngx.status,
            cache_status = dimensions[5], country = dimensions[6], continent = dimensions[7], asn = tonumber(dimensions[8]) or 0,
            edge_id = dimensions[9], server_protocol = dimensions[10], ssl_protocol = dimensions[11], ssl_cipher = dimensions[12], tls_group = dimensions[24],
            -- Only the address family is kept: the pipeline reads it from an address, so this is a placeholder, not a client.
            client_ip = dimensions[13] == "6" and "::" or (dimensions[13] == "4" and "0.0.0.0" or ""),
            origin_role = dimensions[14], origin_error = dimensions[15], compression_encoding = dimensions[16],
            compression_profile = dimensions[17], compression_fallback = dimensions[18], security_action = dimensions[19],
            security_reason = dimensions[20], waf_action = dimensions[21], waf_body_limit = dimensions[22], attack_score = dimensions[23],
            requests = 0, bytes_in = 0, bytes_out = 0, bytes_sent = 0, uncompressed_bytes = 0, origin_latency_sum = 0, origin_latency_samples = 0,
        }
        pending[key] = record
        size = size + 1
    end
    local body = tonumber(var.body_bytes_sent) or 0
    record.requests = record.requests + 1
    record.bytes_in = record.bytes_in + (tonumber(var.request_length) or 0)
    record.bytes_out = record.bytes_out + body
    record.bytes_sent = record.bytes_sent + (tonumber(var.bytes_sent) or 0)
    record.uncompressed_bytes = record.uncompressed_bytes + body * (tonumber(var.cdn_compression_ratio) or 1)
    local latency = origin_milliseconds(var.cdn_origin_time or var.upstream_response_time)
    if latency then
        record.origin_latency_sum = record.origin_latency_sum + latency
        record.origin_latency_samples = record.origin_latency_samples + 1
    end
    -- A request that finishes after its worker started to exit has no later flush.
    if ngx.worker.exiting() then M.flush() end
end

local function post(body)
    local socket = ngx.socket.tcp()
    socket:settimeouts(1000, 2000, 2000)
    local connected, err = socket:connect(os.getenv("EDGE_TELEMETRY_HOST") or "vector", 8686)
    if not connected then return nil, err end
    local sent, send_error = socket:send({
        "POST / HTTP/1.1\r\nHost: vector\r\nConnection: close\r\nContent-Type: application/json\r\nAuthorization: Basic ",
        ngx.encode_base64("cdnf:" .. (os.getenv("EDGE_STATUS_TOKEN") or "")), "\r\nContent-Length: ", tostring(#body), "\r\n\r\n", body,
    })
    local line, read_error = nil, send_error
    if sent then line, read_error = socket:receive("*l") end
    socket:close()
    if line and line:match("^HTTP/1%.%d 2%d%d") then return true end
    return nil, line or read_error
end

-- Sends the oldest batches first. A batch Vector did not acknowledge goes back to the front of the line and ends the round.
function M.send()
    local shared = queue()
    -- One worker sends at a time; the claim expires so a worker that died holding it cannot stop delivery.
    if not shared:add("sending", true, 15) then return end
    for _ = 1, SENDS_PER_TICK do
        local batch = shared:rpop("batches")
        if not batch then break end
        local ok, err = post(batch)
        if not ok then
            -- Another worker may have filled the queue since this batch was taken out of it.
            local kept, full = shared:rpush("batches", batch)
            if not kept then
                local requests = 0
                for _, record in ipairs(cjson.decode(batch) or {}) do requests = requests + record.requests end
                drop(requests, full)
            end
            if shared:add("send_logged", true, 60) then ngx.log(ngx.WARN, "request counts wait for Vector: ", err) end
            break
        end
    end
    shared:delete("sending")
end

function M.start()
    if not queue() then return end
    local ok, err = ngx.timer.every(FLUSH_SECONDS, function(premature)
        M.flush()
        -- A worker that is exiting hands over what it holds; the new workers would send it anyway.
        if premature then M.send() end
    end)
    if not ok then ngx.log(ngx.ERR, "request count flush timer failed: ", err) end
    ok, err = ngx.timer.every(1, function(premature) if not premature then M.send() end end)
    if not ok then ngx.log(ngx.ERR, "request count send timer failed: ", err) end
end

return M
