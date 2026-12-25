-- A regional cache tier (origin shield). A PoP that misses asks the tier of its region, or the region the domain
-- pinned, instead of the origin; the tier host that owns the key fetches and caches the object once for all PoPs.
-- Loaded only when EDGE_CACHE_TIER is true. docs/operations/cache-tier.md.
--
-- The hop is the one of the shared PoP cache (peer_cache.lua) with another list, authority and listener: prepare names
-- the key, forward and balance send the miss, response stores the answer here, fallback goes to the origin directly.
-- A request that came from another PoP is never sent on, so there is no loop and at most one hop between PoPs.
local cjson = require "cjson.safe"
local peer = require "peer_cache"
local ring = require "peer_ring"

local M = {}
local SERVER_NAME = "peer.cdnfoundry.internal"
local CONNECT_TIMEOUT = 1
-- A tier host that cannot be reached, or lets this many misses time out in a row, is left out for this long. There is
-- no health probe: hundreds of PoPs asking every tier host each second would cost the tier more than it saves.
local DOWN_SECONDS = 10
local SLOW_ANSWERS = 3
-- A tier that closed the request is not ready, does not hold the hostname, or could not reach its origin either; the
-- hostname is then fetched from here for a while.
local REFUSED_SECONDS = 10
local MAXIMUM_LIST_BYTES = 131072
local MAXIMUM_REGIONS = 32
local LAST_VALID = "/var/cache/nginx/tier.valid.json"

local runtime, list, loaded_raw

local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local data = file:read(MAXIMUM_LIST_BYTES + 1)
    file:close()
    return data
end

-- {"schema_version":1,"self":"<name>","region":"<own region>","regions":{"<region>":[<members as in peers.json>]}}
function M.parse(raw)
    if not raw or #raw > MAXIMUM_LIST_BYTES then return nil, "tier list missing or too large" end
    local document = cjson.decode(raw)
    if type(document) ~= "table" or document.schema_version ~= 1 or type(document.self) ~= "string"
        or type(document.region) ~= "string" or type(document.regions) ~= "table" then return nil, "unsupported tier list" end
    local regions, count = {}, 0
    for region, members in pairs(document.regions) do
        count = count + 1
        if type(region) ~= "string" or count > MAXIMUM_REGIONS then return nil, "invalid regions" end
        local names, by_name = ring.members(members)
        if not names then return nil, by_name end
        regions[region] = {names = names, members = by_name}
    end
    return {self = document.self, region = document.region, regions = regions}
end

local function load_list()
    local raw = read((os.getenv("EDGE_TIER_LIST_DIR") or "/run/cache-tier-list") .. "/tier.json")
    if raw and raw == loaded_raw then return end
    local parsed, err = M.parse(raw)
    if parsed then
        list, loaded_raw = parsed, raw
        if ngx.worker.id() == 0 then
            local file = io.open(LAST_VALID, "wb")
            if file then file:write(raw); file:close() end
        end
        return
    end
    -- An invalid list keeps the one in use; a cell that just started uses the last valid one it saved.
    if not list then list = M.parse(read(LAST_VALID)) end
    if raw ~= loaded_raw then
        loaded_raw = raw
        ngx.log(ngx.ERR, "tier list refused: ", err)
    end
end

function M.start(loaded_runtime)
    runtime = loaded_runtime
    peer.attach(loaded_runtime)
    runtime.TIER = M
    load_list()
    local ok, err = ngx.timer.every(5, function(premature) if not premature then load_list() end end)
    if not ok then ngx.log(ngx.ERR, "tier list timer failed: ", err) end
end

local function down(address) return ngx.shared.tier_state:get("down:" .. address) ~= nil end

local function reachable(member)
    for _, address in ipairs(member.addresses) do
        if not down(address) then return address end
    end
end

-- The tier host a miss goes to: the owner of the key in the pinned region, or else in the region of this PoP. Nil
-- when this host is that owner, or no tier host can be asked.
local function target(host, cache, resource)
    if not list or ngx.shared.tier_state:get("refused:" .. host) then return nil end
    local pinned = type(cache.origin_shield) == "string" and list.regions[cache.origin_shield] or nil
    local tier = pinned or list.regions[list.region]
    if not tier then return nil end
    local name = ring.owner(tier.names, resource, ngx.md5_bin, function(candidate)
        return candidate == list.self or reachable(tier.members[candidate]) ~= nil
    end)
    if not name or name == list.self then return nil end
    return tier.members[name]
end

-- Names the key of a request the cache may serve, for a miss.
function M.prepare(host, cache, cache_key, resource)
    if ngx.var.http_upgrade or not target(host, cache, resource) then return end
    ngx.var.cdn_peer_key = cache_key
    ngx.var.cdn_peer_settings = peer.settings_digest(cache)
end

-- The origin hop of a host that owns the key in its PoP, or has no shared cache in the PoP.
function M.forward(host, config)
    local key = ngx.var.http_x_cdnf_peer_key
    if not key or ngx.var.http_x_cdnf_peer_request == peer.FROM_POP then return false end
    local resource = peer.resource_of(key)
    local member = resource and target(host, config.cache or {}, resource)
    if not member then return false end
    ngx.var.cdn_tier_address = reachable(member)
    ngx.var.cdn_tier_port = tostring(member.port)
    return true
end

function M.balance()
    local balancer = require "ngx.balancer"
    local address = ngx.var.cdn_tier_address
    local shown = address:find(":", 1, true) and "[" .. address .. "]" or address
    local ok, err = balancer.set_current_peer(shown, tonumber(ngx.var.cdn_tier_port), SERVER_NAME)
    if not ok then error("unable to select tier host: " .. tostring(err)) end
    local config = runtime.host_config(runtime.request_host())
    local wait = math.max(500, math.min(60000, tonumber(config and config.origin and config.origin.response_timeout_ms) or 5000)) / 1000
    balancer.set_timeouts(CONNECT_TIMEOUT, wait, wait)
    ok, err = balancer.enable_keepalive(60, 10000)
    if not ok then ngx.log(ngx.ERR, "tier keepalive: ", err) end
end

function M.response()
    local slow = "slow:" .. ngx.var.cdn_tier_address
    if ngx.shared.tier_state:get(slow) then ngx.shared.tier_state:delete(slow) end
    peer.keep_copy(true)
end

function M.fallback()
    local state, address = ngx.shared.tier_state, ngx.var.cdn_tier_address
    local connected = tostring(ngx.var.upstream_connect_time or ""):match("([^,%s]+)%s*$")
    if connected == "-" or connected == nil then
        state:set("down:" .. address, true, DOWN_SECONDS)
    elseif tostring(ngx.var.upstream_status or ""):match("(%d+)%s*$") == "504" then
        if (state:incr("slow:" .. address, 1, 0, DOWN_SECONDS) or 0) >= SLOW_ANSWERS then
            state:set("down:" .. address, true, DOWN_SECONDS)
            state:delete("slow:" .. address)
        end
    else
        state:set("refused:" .. runtime.request_host(), true, REFUSED_SECONDS)
    end
    ngx.shared.runtime_limits:incr("capacity:tier_fallbacks", 1, 0)
    peer.clear_internal_headers()
    return runtime.origin_access()
end

return M
