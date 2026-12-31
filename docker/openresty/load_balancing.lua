-- Which origin of a hostname's pools serves a request. A hostname without pools is not this module's business: its own
-- origin and backup stay with the runtime. The cell decides from data it already holds, and the destination checks of the
-- chosen origin run in the runtime exactly as for a single origin.
--
-- The visitor's country, then continent, picks a pool; otherwise the first pool, the default. When no origin of that pool
-- is usable, the other pools follow in the order they are listed. When nothing is usable, the picked pool serves as
-- configured, so health data can never leave a hostname without an origin. All health state is this cell's own memory,
-- and missing state means usable.
local M = {}

-- After this many failed requests in a row an origin is left out for the hold-down.
M.FAILURES = 3
M.HOLD_DOWN_SECONDS = 30
local FAILURE_WINDOW_SECONDS = 60
-- A pool that steers by latency moves to another origin only when it is faster by this share and by this much, and not
-- before its hold-down, so two similar origins do not take turns.
M.FASTER_BY = 0.2
M.FASTER_BY_MS = 10
local CHOICE_SECONDS = 600

function M.now() return ngx.now() end

-- A number in (0, 1) that is the same for the same text on every cell.
function M.hash(value) return (tonumber(ngx.md5(value):sub(1, 8), 16) + 0.5) / 4294967296 end

-- The origin at `point`, a number in [0, 1), of the weighted line of `indexes`.
local function weighted(origins, indexes, point)
    local total = 0
    for _, index in ipairs(indexes) do total = total + (tonumber(origins[index].weight) or 1) end
    local target = point * total
    for _, index in ipairs(indexes) do
        target = target - (tonumber(origins[index].weight) or 1)
        if target < 0 then return index end
    end
    return indexes[#indexes]
end

local function pools_of(config)
    local balancing = config and config.load_balancing
    local pools = type(balancing) == "table" and balancing.pools
    return type(pools) == "table" and pools or nil
end

local function usable_pool(pool)
    return type(pool) == "table" and type(pool.origins) == "table" and pool.origins[1] ~= nil
end

-- The identity of an origin's health inside its pool, stable across edits that do not touch the origin.
function M.key(pool, origin)
    return table.concat({tostring(pool.id), tostring(origin.scheme), tostring(origin.host), tostring(origin.port), tostring(origin.host_header)}, "|")
end

-- What one health check is: the same destination, request and thresholds share one, whichever domain asks. Nil for a pool
-- without a check.
function M.check_key(pool, origin)
    local check = pool.health_check
    if type(check) ~= "table" then return nil end
    return table.concat({tostring(origin.scheme), tostring(origin.host), tostring(origin.port), tostring(origin.host_header),
        tostring(origin.sni), tostring(origin.verify_tls), tostring(check.path), tostring(check.interval_seconds),
        tostring(check.failure_threshold), tostring(check.recovery_threshold), tostring(check.hold_down_seconds)}, "|")
end

local function left_out(health, pool, origin)
    if not health then return false end
    if health:get("down:" .. M.key(pool, origin)) then return true end
    local check = M.check_key(pool, origin)
    return check ~= nil and health:get("out:" .. check) == true
end

-- The pool a visitor's location picks. `locate` answers the country and continent, and is asked only when the hostname
-- steers by either.
local function picked(balancing, pools, locate)
    local countries, continents = balancing.countries, balancing.continents
    if type(countries) ~= "table" and type(continents) ~= "table" then return pools[1] end
    local country, continent = locate()
    local id = type(countries) == "table" and country and countries[country]
        or type(continents) == "table" and continent and continents[continent]
    for _, pool in ipairs(pools) do
        if pool.id == id then return pool end
    end
    return pools[1]
end

local function healthy(pool, health)
    local indexes = {}
    for index, origin in ipairs(pool.origins) do
        if not left_out(health, pool, origin) then indexes[#indexes + 1] = index end
    end
    return indexes
end

-- Weighted rendezvous: a visitor keeps one origin, and when origins come or go only the visitors of those move.
local function sticky(pool, indexes, visitor)
    local best, chosen
    for _, index in ipairs(indexes) do
        local origin = pool.origins[index]
        local score = -(tonumber(origin.weight) or 1) / math.log(M.hash(visitor .. "|" .. M.key(pool, origin)))
        if not best or score > best then best, chosen = score, index end
    end
    return chosen
end

-- The origin a latency pool currently prefers, or nil while the latency of any candidate is unknown.
local function fastest(pool, indexes, health)
    if not health or type(pool.health_check) ~= "table" then return nil end
    local choice = "fastest:" .. tostring(pool.id)
    local held, since = tostring(health:get(choice) or ""):match("^(.*)\n([%d.]+)$")
    local quickest, quickest_latency, current, current_latency
    for _, index in ipairs(indexes) do
        local key = M.check_key(pool, pool.origins[index])
        local latency = tonumber(health:get("latency:" .. key))
        if not latency then return nil end
        if not quickest_latency or latency < quickest_latency then quickest, quickest_latency = index, latency end
        if key == held then current, current_latency = index, latency end
    end
    local now = M.now()
    if current and not (quickest_latency <= current_latency * (1 - M.FASTER_BY)
        and current_latency - quickest_latency >= M.FASTER_BY_MS
        and now - tonumber(since) >= (tonumber(pool.health_check.hold_down_seconds) or M.HOLD_DOWN_SECONDS)) then
        return current
    end
    health:set(choice, M.check_key(pool, pool.origins[quickest]) .. "\n" .. now, CHOICE_SECONDS)
    return quickest
end

local function within(pool, indexes, point, health, visitor)
    if pool.steering == "latency" then
        local index = fastest(pool, indexes, health)
        if index then return index end
    elseif visitor then
        return sticky(pool, indexes, visitor)
    end
    return weighted(pool.origins, indexes, point)
end

-- The chosen origin and the reference that finds it again in a later phase, or nil when the hostname uses no pool. A third
-- value says that the picked pool could not serve: "pool_fallback" for another pool, "pool_down" when none could.
-- `visitor` answers the key a visitor is kept on one origin by, and is asked only when the hostname asks for that.
function M.choose(config, point, locate, health, visitor)
    local pools = pools_of(config)
    if not pools or not usable_pool(pools[1]) then return nil end
    local first = picked(config.load_balancing, pools, locate)
    if not usable_pool(first) then first = pools[1] end
    local order = {first}
    for _, pool in ipairs(pools) do
        if pool ~= first and usable_pool(pool) then order[#order + 1] = pool end
    end
    local key = config.load_balancing.affinity == true and visitor and visitor() or nil
    for _, pool in ipairs(order) do
        local indexes = healthy(pool, health)
        if indexes[1] then
            local index = within(pool, indexes, point, health, key)
            return pool.origins[index], tostring(pool.id) .. ":" .. index, pool ~= first and "pool_fallback" or nil
        end
    end
    local all = {}
    for index = 1, #first.origins do all[index] = index end
    local index = key and sticky(first, all, key) or weighted(first.origins, all, point)
    return first.origins[index], tostring(first.id) .. ":" .. index, "pool_down"
end

function M.origin(config, reference)
    local id, index = tostring(reference or ""):match("^(%d+):(%d+)$")
    for _, pool in ipairs(pools_of(config) or {}) do
        if tostring(pool.id) == id then return pool.origins[tonumber(index)], pool end
    end
end

-- What a finished request says about the origin it used. A success clears the count, so only failures in a row count.
function M.outcome(config, reference, failed, health)
    local origin, pool = M.origin(config, reference)
    if not origin or not health then return end
    local key = M.key(pool, origin)
    if not failed then
        health:delete("failures:" .. key)
        return
    end
    local failures = health:incr("failures:" .. key, 1, 0, FAILURE_WINDOW_SECONDS)
    -- A pool with a health check counts failed requests against the same threshold and hold-down as failed checks.
    local check = type(pool.health_check) == "table" and pool.health_check or {}
    if failures and failures >= (tonumber(check.failure_threshold) or M.FAILURES) then
        health:set("down:" .. key, true, tonumber(check.hold_down_seconds) or M.HOLD_DOWN_SECONDS)
        health:delete("failures:" .. key)
    end
end

return M
