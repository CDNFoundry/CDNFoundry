-- Health checks of pool origins, made and kept by the cell itself, so they go on while the control plane is down.
--
-- A request through a pool registers its origins. One timer per cell, started by the first registration, checks what is
-- registered: a GET of the check path over the same network and with the same destination checks as real traffic. An
-- origin that fails often enough in a row is marked out; it returns after enough good checks in a row and the hold-down.
-- A mark expires when it is no longer refreshed, so stale data never keeps an origin out.
--
-- Bounds, per cell: at most TARGETS checks, at most PER_DESTINATION for one address and port however many domains use it,
-- at most CONCURRENT running at once, and nothing for a hostname without pools.
local cjson = require "cjson.safe"
local resolver = require "origin_resolver"
local balancing = require "load_balancing"

local M = {}

M.TARGETS = 256
M.PER_DESTINATION = 4
M.CONCURRENT = 8
M.TIMEOUT_MS = 3000
-- How long a target stays registered after the last request that used its pool.
M.KEEP_SECONDS = 600
local REGISTER_EVERY_SECONDS = 10
local LEASE_SECONDS = 15

local started, busy, due = false, false, {}

local function now() return ngx.now() end

-- Claims the first free numbered key under `prefix`.
local function claim(health, prefix, count, value)
    for index = 1, count do
        if health:add(prefix .. index, value, M.KEEP_SECONDS) then return prefix .. index end
    end
end

local function register(health, pool, origin)
    local key = balancing.check_key(pool, origin)
    if not key then return end
    local slot = health:get("slot:" .. key)
    if slot then
        local destination = health:get("destination:" .. key)
        health:expire("slot:" .. key, M.KEEP_SECONDS)
        health:expire(slot, M.KEEP_SECONDS)
        if destination then
            health:expire("destination:" .. key, M.KEEP_SECONDS)
            health:expire(destination, M.KEEP_SECONDS)
        end
        return
    end
    local destination = claim(health, "per:" .. tostring(origin.host) .. ":" .. tostring(origin.port) .. ":", M.PER_DESTINATION, key)
    if not destination then return end
    slot = claim(health, "target:", M.TARGETS, cjson.encode({key = key, origin = origin, check = pool.health_check}))
    if not slot then
        health:delete(destination)
        return
    end
    health:set("slot:" .. key, slot, M.KEEP_SECONDS)
    health:set("destination:" .. key, destination, M.KEEP_SECONDS)
end

-- One GET of the check path. Healthy is a 2xx or 3xx status line within the timeout.
function M.probe(target, destination)
    local origin, path = target.origin, target.check.path
    local port = tonumber(origin.port)
    if not destination.ports[port] or type(path) ~= "string" or not path:match("^/[!-~]*$") then return false end
    local address = resolver.resolve(origin.host, destination.blocked, origin.private_allowlist, origin.blocked_networks,
        origin.blocked_addresses, M.TIMEOUT_MS)
    if not address then return false end
    if address:find(":", 1, true) then address = "[" .. address .. "]" end
    local socket = ngx.socket.tcp()
    socket:settimeouts(M.TIMEOUT_MS, M.TIMEOUT_MS, M.TIMEOUT_MS)
    ngx.update_time()
    local begun = now()
    local ok = socket:connect(address, port)
    if ok and origin.scheme == "https" then
        local name = type(origin.sni) == "string" and origin.sni or origin.host_header
        ok = socket:sslhandshake(false, name, origin.verify_tls == true)
    end
    ok = ok and socket:send("GET " .. path .. " HTTP/1.1\r\nHost: " .. origin.host_header
        .. "\r\nUser-Agent: CDNFoundry-HealthCheck\r\nAccept: */*\r\nConnection: close\r\n\r\n")
    local line = ok and socket:receive("*l")
    ngx.update_time()
    socket:close()
    local status = tonumber(line and line:match("^HTTP/%d%.%d (%d%d%d)"))
    return status ~= nil and status >= 200 and status < 400, (now() - begun) * 1000
end

-- Applies one result. Going out needs failures in a row; coming back needs successes in a row and the hold-down, so an
-- origin that alternates does not move traffic back and forth.
function M.record(health, target, ok, latency)
    local key, check = target.key, target.check
    local interval = tonumber(check.interval_seconds) or 30
    local lifetime = interval * 3 + M.TIMEOUT_MS / 1000 + 5
    local state = cjson.decode(health:get("state:" .. key) or "") or {fails = 0, oks = 0, out = false, changed = 0}
    if ok then
        state.fails, state.oks = 0, state.oks + 1
        if state.out and state.oks >= (tonumber(check.recovery_threshold) or 2)
            and now() - state.changed >= (tonumber(check.hold_down_seconds) or 30) then
            state.out, state.changed = false, now()
        end
    else
        state.oks, state.fails = 0, state.fails + 1
        if not state.out and state.fails >= (tonumber(check.failure_threshold) or 3) then
            state.out, state.changed = true, now()
        end
    end
    health:set("state:" .. key, cjson.encode(state), lifetime)
    -- A smoothed latency, so one slow or fast answer does not move traffic.
    if ok and latency then
        local previous = tonumber(health:get("latency:" .. key))
        health:set("latency:" .. key, previous and previous * 0.7 + latency * 0.3 or latency, lifetime)
    end
    if state.out then health:set("out:" .. key, true, lifetime) else health:delete("out:" .. key) end
end

-- Runs every check that is due, a few at a time.
function M.tick(health, destination)
    local targets, seen = {}, {}
    for index = 1, M.TARGETS do
        local target = cjson.decode(health:get("target:" .. index) or "")
        if target then
            seen[target.key] = due[target.key] or 0
            if seen[target.key] <= now() then targets[#targets + 1] = target end
        end
    end
    due = seen
    for first = 1, #targets, M.CONCURRENT do
        local threads = {}
        for index = first, math.min(first + M.CONCURRENT - 1, #targets) do
            local target = targets[index]
            -- A little jitter spreads the checks of one origin made by several cells.
            due[target.key] = now() + (tonumber(target.check.interval_seconds) or 30) * (0.9 + math.random() * 0.2)
            threads[#threads + 1] = ngx.thread.spawn(function()
                local ran, ok, latency = pcall(M.probe, target, destination)
                M.record(health, target, ran and ok == true, latency)
            end)
        end
        for _, thread in ipairs(threads) do ngx.thread.wait(thread) end
        -- A long round keeps its lease, so no second worker starts checking.
        health:set("runner", ngx.worker.pid(), LEASE_SECONDS)
    end
end

local function run(premature, health, destination)
    if premature or busy then return end
    local pid = ngx.worker.pid()
    health:add("runner", pid, LEASE_SECONDS)
    if health:get("runner") ~= pid then return end
    health:set("runner", pid, LEASE_SECONDS)
    busy = true
    local ok, err = pcall(M.tick, health, destination)
    busy = false
    if not ok then ngx.log(ngx.ERR, "origin health checks failed: ", err) end
end

-- Registers the checked origins of a hostname's pools and starts the checker. `destination` carries the runtime's
-- destination check and allowed ports.
function M.watch(config, host, health, destination)
    if not health or not health:add("seen:" .. host .. ":" .. tostring(config.revision), true, REGISTER_EVERY_SECONDS) then return end
    local checked = false
    for _, pool in ipairs(config.load_balancing.pools) do
        if type(pool.health_check) == "table" then
            for _, origin in ipairs(pool.origins) do
                register(health, pool, origin)
                checked = true
            end
        end
    end
    if not checked or started or not health:add("runner", ngx.worker.pid(), LEASE_SECONDS) then return end
    local ok, err = ngx.timer.every(1, run, health, destination)
    if ok then started = true else ngx.log(ngx.ERR, "origin health timer failed: ", err) end
end

return M
