-- Which key exchange the cell offers an HTTPS origin: the hybrid one beside the classic ones, or only the classic ones.
--
-- The hybrid one makes the first TLS message larger than one packet, and some old servers and devices drop that. When a connection
-- ends before the origin sent its certificate, the next attempt the request is allowed anyway uses the classic location. That an
-- origin needs it is then checked once, outside the request, and remembered for a while. An origin that answers today gets no extra
-- connection, a request is never sent twice, and a wrong certificate never leads here.
local M = {}

M.KEEP_SECONDS = 3600
-- An origin still in use is checked again before its entry ends, so it never fails a request to be found out again.
M.CHECK_SECONDS = 1800
M.CHECK_EVERY = 30
M.MAXIMUM_CHECKS = 64
M.LOCATIONS = {verified = "@proxy_verified", unverified = "@proxy_unverified_https"}

local ONLY_CLASSIC = os.getenv("EDGE_TLS_ORIGINS") == "classic"

local function key(var) return var.origin_address .. ":" .. var.origin_port .. " " .. var.origin_sni end

-- The location for an HTTPS origin whose address, port and name are already in the request's variables.
function M.location(origin)
    local var, known = ngx.var, ngx.shared.origin_key_exchange
    local classic = ONLY_CLASSIC or origin.key_exchange == "classic"
    if not classic then
        local check_at = known:get(key(var))
        classic = check_at ~= nil
        if check_at and ngx.now() >= check_at then var.cdn_origin_check = "1" end
    end
    var.cdn_origin_key_exchange = classic and "classic" or "hybrid"
    var.cdn_origin_verified = origin.verify_tls == true and "1" or ""
    return (origin.verify_tls == true and M.LOCATIONS.verified or M.LOCATIONS.unverified) .. (classic and "_classic" or "")
end

-- Whether every attempt so far with this location ended without a usable connection. Nginx writes "-" for those. Between two
-- attempts it has already begun the next one, which has no peer yet and shows as an empty part after " : ".
local function never_connected(var)
    local attempts = (var.upstream_connect_time or ""):gsub("%s*:%s*%-?%s*$", ""):match("([^:]*)$")
    return attempts:match("^[%s,%-]*$") ~= nil and attempts:find("-", 1, true) ~= nil
end

-- Asked before each further attempt with the same location. True stops it: the request then goes on in M.fall_back.
function M.stop_attempts()
    local var = ngx.var
    if var.cdn_origin_key_exchange == "" or not never_connected(var) then return false end
    -- The origin answered and its certificate was refused. Another attempt gets the same certificate.
    if var.cdn_origin_certificate == "1" then return true end
    if var.cdn_origin_key_exchange ~= "hybrid" then return false end
    var.cdn_origin_fall_back = "1"
    return true
end

-- The location for the attempts that are left, or nothing.
function M.fall_back()
    local var = ngx.var
    if var.cdn_origin_fall_back ~= "1" then return end
    var.cdn_origin_fall_back = ""
    var.cdn_origin_key_exchange = "classic"
    var.cdn_origin_check = "1"
    var.origin_retry_count = tostring(math.max(0, (tonumber(var.origin_retry_count) or 0) - 1))
    return (var.cdn_origin_verified == "1" and M.LOCATIONS.verified or M.LOCATIONS.unverified) .. "_classic"
end

-- One handshake that offers the hybrid key exchange. The locations that start this timer set the groups of their own sockets.
local function check(premature, entry, address, port, name, timeout)
    if premature then return end
    local known = ngx.shared.origin_key_exchange
    local socket = ngx.socket.tcp()
    socket:settimeouts(timeout, timeout, timeout)
    -- An origin that is down says nothing about its TLS.
    if not socket:connect(address, port) then return end
    local ok = socket:sslhandshake(false, name ~= "" and name or nil, false)
    socket:close()
    if ok then known:delete(entry) else known:set(entry, ngx.now() + M.CHECK_SECONDS, M.KEEP_SECONDS) end
end

-- Runs once the request is over.
function M.finished()
    local var = ngx.var
    local unanswered = var.cdn_origin_key_exchange == "hybrid" and var.cdn_origin_certificate ~= "1" and never_connected(var)
    if var.cdn_origin_check ~= "1" and not unanswered then return end
    local entry = key(var)
    if ngx.timer.running_count() >= M.MAXIMUM_CHECKS or not ngx.shared.origin_key_exchange:add("check:" .. entry, true, M.CHECK_EVERY) then return end
    ngx.timer.at(0, check, entry, var.origin_address, tonumber(var.origin_port), var.origin_sni, tonumber(var.origin_connect_timeout) or 1000)
end

return M
