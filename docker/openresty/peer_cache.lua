-- One cache per PoP. A cell that misses asks the host of its PoP that owns the cache key instead of the origin;
-- that owner fetches and caches the object. Loaded only when EDGE_PEER_CACHE is true. docs/operations/peer-cache.md.
--
-- Three roles share this file. The receiving cell has already run security, limits, rules and the cache policy; it
-- names the key (prepare), sends its miss to the owner (forward, balance, response) and goes to the origin itself when
-- the owner cannot answer (fallback). The owner answers only hosts holding a certificate of this PoP (serve). One
-- worker asks every peer for its health (probe).
local cjson = require "cjson.safe"
local ring = require "peer_ring"

local M = {}
local SERVER_NAME = "peer.cdnfoundry.internal"
local CONNECT_TIMEOUT = 0.3
local PROBE_TIMEOUT_MS = 500
-- Requests no further apart than this are counted together.
local HOT_WINDOW_SECONDS = 1
-- A copy of an object the owner revalidated has no known age, so it is kept only this long.
local REVALIDATED_COPY_SECONDS = 10
local MAXIMUM_LIST_BYTES = 16384
local LAST_VALID = "/var/cache/nginx/peers.valid.json"

-- X-CDNF-Peer-Request of a request that came from a host of this PoP, and from another PoP (cache_tier.lua).
M.FROM_PEER, M.FROM_POP = "1", "2"

local runtime, list, loaded_raw, certificate, private_key, probing

local function directory() return os.getenv("EDGE_PEER_DIR") or "/run/peer-cache" end

local function hot_requests()
    return math.max(1, math.min(10000, tonumber(os.getenv("EDGE_PEER_HOT_REQUESTS")) or 5))
end

local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local data = file:read(MAXIMUM_LIST_BYTES + 1)
    file:close()
    return data
end

-- Runs in the master, which can read the key.
function M.init()
    local ssl = require "ngx.ssl"
    certificate = ssl.parse_pem_cert(read(directory() .. "/node.crt") or "")
    private_key = ssl.parse_pem_priv_key(read(directory() .. "/node.key") or "")
end

local function parse(raw)
    if not raw or #raw > MAXIMUM_LIST_BYTES then return nil, "peer list missing or too large" end
    return ring.validate(cjson.decode(raw))
end

local function load_list()
    local raw = read(directory() .. "/peers.json")
    if raw and raw == loaded_raw then return end
    local parsed, err = parse(raw)
    if parsed then
        list, loaded_raw = parsed, raw
        if ngx.worker.id() == 0 then
            local file = io.open(LAST_VALID, "wb")
            if file then file:write(raw); file:close() end
        end
        return
    end
    -- An invalid list keeps the one in use; a cell that just started uses the last valid one it saved.
    if not list then list = parse(read(LAST_VALID)) end
    if raw ~= loaded_raw then
        loaded_raw = raw
        ngx.log(ngx.ERR, "peer list refused: ", err)
    end
end

local function up_address(name) return ngx.shared.peer_state:get("up:" .. name) end

local function usable(name) return name == list.self or up_address(name) ~= nil end

local function owner_of(resource)
    if not list then return nil end
    local name = ring.owner(list.names, resource, ngx.md5_bin, usable)
    if name == list.self then return nil end
    return name
end

local function bracket(address)
    if address:find(":", 1, true) then return "[" .. address .. "]" end
    return address
end

-- Asks one address for its health over the same mutual TLS a request uses.
local function healthy(address, port)
    local sock = ngx.socket.tcp()
    sock:settimeout(PROBE_TIMEOUT_MS)
    if not sock:connect(bracket(address), port) then return false end
    local ok = sock:setclientcert(certificate, private_key)
    if ok then ok = sock:sslhandshake(false, SERVER_NAME, true) end
    if ok then ok = sock:send("GET /peer-health HTTP/1.1\r\nHost: " .. SERVER_NAME .. "\r\nConnection: close\r\n\r\n") end
    local line = ok and sock:receive("*l") or nil
    sock:close()
    return line ~= nil and line:find("^HTTP/1%.1 200") ~= nil
end

local function probe_one(name)
    local member = list.members[name]
    for _, address in ipairs(member.addresses) do
        if healthy(address, member.port) then
            ngx.shared.peer_state:set("up:" .. name, address, 10)
            return
        end
    end
    ngx.shared.peer_state:delete("up:" .. name)
end

local function probe(premature)
    if premature or probing or not list then return end
    probing = true
    local threads = {}
    for _, name in ipairs(list.names) do
        if name ~= list.self then threads[#threads + 1] = ngx.thread.spawn(probe_one, name) end
    end
    for _, thread in ipairs(threads) do ngx.thread.wait(thread) end
    probing = false
end

-- The listener of the regional tier answers with serve() and health() too, with or without a cache shared in the PoP.
function M.attach(loaded_runtime) runtime = loaded_runtime end

function M.start(loaded_runtime)
    M.attach(loaded_runtime)
    if not certificate or not private_key then
        ngx.log(ngx.ERR, "peer cache: certificate or key unreadable; every miss goes to the origin")
        return
    end
    runtime.PEER = M
    load_list()
    local ok, err = ngx.timer.every(5, function(premature) if not premature then load_list() end end)
    if not ok then ngx.log(ngx.ERR, "peer list timer failed: ", err) end
    if ngx.worker.id() == 0 then
        ok, err = ngx.timer.every(1, probe)
        if not ok then ngx.log(ngx.ERR, "peer probe timer failed: ", err) end
    end
end

local SETTINGS = setmetatable({}, {__mode = "k"})

-- What two hosts must hold alike before one may answer for the other: the domain's cache settings.
function M.settings_digest(cache)
    local digest = SETTINGS[cache]
    if not digest then
        local query_policy = cache.query_policy or (cache.include_query_string == false and "ignore_all" or "include_all")
        digest = runtime.cache_policy(cache, nil, query_policy)[2]
        SETTINGS[cache] = digest
    end
    return digest
end

-- The receiving cell, in access, for a request the cache may serve: name the key for the miss, and count the
-- request so a repeatedly requested object of another host is also kept here.
function M.prepare(cache, cache_key, resource)
    if not list or ngx.var.http_upgrade or not owner_of(resource) then return end
    local hot, name = ngx.shared.peer_hot, ngx.md5_bin(resource)
    if hot:incr(name, 1, 0, HOT_WINDOW_SECONDS) then hot:expire(name, HOT_WINDOW_SECONDS) end
    ngx.var.cdn_peer_key = cache_key
    ngx.var.cdn_peer_settings = M.settings_digest(cache)
end

function M.resource_of(key)
    return key:match("^(.*)|e%d+|g%d+|p%x+$")
end

-- The origin hop of the receiving cell. A request a peer sent is never sent on: only the owner's own listener
-- sets that mark, and only the public listener names a key.
function M.forward()
    local key = ngx.var.http_x_cdnf_peer_key
    local resource = key and not ngx.var.http_x_cdnf_peer_request and M.resource_of(key)
    local name = resource and owner_of(resource)
    if not name then return false end
    ngx.var.cdn_peer_name = name
    return true
end

-- None of the headers between hosts is for an origin.
function M.clear_internal_headers()
    ngx.req.clear_header("X-CDNF-Peer-Key")
    ngx.req.clear_header("X-CDNF-Peer-Settings")
    ngx.req.clear_header("X-CDNF-Peer-Request")
end

function M.balance()
    local balancer = require "ngx.balancer"
    local name = ngx.var.cdn_peer_name
    local member, address = list and list.members[name], up_address(name)
    if not member or not address then return ngx.exit(502) end
    local ok, err = balancer.set_current_peer(bracket(address), member.port, SERVER_NAME)
    if not ok then error("unable to select peer: " .. tostring(err)) end
    local host = runtime.request_host()
    local config = runtime.host_config(host)
    local wait = math.max(500, math.min(60000, tonumber(config and config.origin and config.origin.response_timeout_ms) or 5000)) / 1000
    balancer.set_timeouts(CONNECT_TIMEOUT, wait, wait)
    ok, err = balancer.enable_keepalive(30, 10000)
    if not ok then ngx.log(ngx.ERR, "peer keepalive: ", err) end
end

-- The owner's answer, before the receiving cell's cache reads it: keep a copy only when the object is requested
-- repeatedly here, and never for longer than the owner will.
function M.response()
    local key = ngx.var.http_x_cdnf_peer_key
    local resource = key and M.resource_of(key)
    local count = resource and ngx.shared.peer_hot:get(ngx.md5_bin(resource)) or 0
    M.keep_copy(count >= hot_requests())
end

-- Whether the cache reading another host's answer may store it, and for how long.
function M.keep_copy(keep)
    local headers = ngx.header
    local status = ngx.var.upstream_http_x_cdnf_peer_cache
    local stored, ttl = tonumber(ngx.var.upstream_http_x_cdnf_stored_at), tonumber(ngx.var.upstream_http_x_cdnf_edge_ttl)
    if keep and stored and ttl and status ~= "STALE" and status ~= "UPDATING" then
        local remaining = math.min(ttl, stored + ttl - ngx.time())
        if remaining <= 0 and (status == "HIT" or status == "REVALIDATED") then
            remaining = math.min(ttl, REVALIDATED_COPY_SECONDS)
        end
        if remaining > 0 then headers["X-Accel-Expires"] = tostring(remaining) else keep = false end
    else
        keep = false
    end
    if not keep then headers["X-CDNF-Peer-Skip"] = "1" end
end

-- The owner did not answer. A host that could not be reached is left out until a probe reaches it again; the
-- request goes to the origin from here, with the same checks as without a peer.
function M.fallback()
    local connected = tostring(ngx.var.upstream_connect_time or ""):match("([^,%s]+)%s*$")
    if connected == "-" or connected == nil then ngx.shared.peer_state:delete("up:" .. tostring(ngx.var.cdn_peer_name)) end
    ngx.shared.runtime_limits:incr("capacity:peer_fallbacks", 1, 0)
    M.clear_internal_headers()
    return runtime.origin_access()
end

function M.health()
    if not runtime or not runtime.ready() then return ngx.exit(503) end
    ngx.say("ok")
end

-- The owner: a request from a host of this PoP, or from another PoP when this host is in a regional tier, already
-- authenticated by its certificate. Security decisions,
-- limits, usage and telemetry were made where the visitor arrived; this only looks up, fetches and caches. Anything
-- it cannot answer exactly as asked closes the connection, so the asking host goes to the origin itself.
function M.serve()
    local key = ngx.var.http_x_cdnf_peer_key
    local method = ngx.req.get_method()
    if (method ~= "GET" and method ~= "HEAD") or not key or #key > 8192 or not runtime or not runtime.ready() then
        return ngx.exit(444)
    end
    local host = runtime.request_host()
    local config = runtime.host_config(host)
    local cache = config and config.cache
    if not cache or cache.enabled ~= true or ngx.var.http_x_cdnf_peer_settings ~= M.settings_digest(cache) then return ngx.exit(444) end
    local resource, epoch, generation, policy = key:match("^(.*)|e(%d+)|g(%d+)|p(%x+)$")
    local prefix = tostring(ngx.var.http_x_cdn_original_scheme) .. "|" .. host .. "|"
    if not resource or resource:sub(1, #prefix) ~= prefix then return ngx.exit(444) end
    -- The newer of the two hosts' purge state names the object, so a host that has applied a purge is never given
    -- the object from before it, and a host that has not yet is not given an older one than this host would serve.
    local own_epoch, own_generation = runtime.purge_position(config.domain, resource, cache)
    if not own_epoch then return ngx.exit(444) end
    local mark = ngx.var.cdn_peer_hop
    local asked = resource .. "|e" .. math.max(tonumber(epoch), own_epoch) .. "|g" .. math.max(tonumber(generation), own_generation) .. "|p" .. policy
    local profile = cache.profile_name
    if profile ~= "small" and profile ~= "large" and profile ~= "streaming" then profile = "standard" end
    local limits = runtime.effective_limits(config, config.security or {})
    ngx.var.cdn_cache_zone = "cache_" .. profile
    ngx.var.cdn_cache_key = asked
    -- A miss of the PoP's owner may still go to the regional tier; a miss of the tier goes to the origin.
    if mark == M.FROM_PEER and runtime.TIER then runtime.TIER.prepare(host, cache, asked, resource) end
    local admitted, per_second = runtime.admission(cache, limits, asked, resource)
    ngx.var.cdn_cache_no_store = admitted and "0" or "1"
    ngx.var.cdn_cache_admission_limit = tostring(per_second)
    local maximum = tonumber(cache.maximum_object_bytes) or 104857600
    if maximum <= 1048576 then return ngx.exec("@peer_cache_1m") end
    if maximum <= 10485760 then return ngx.exec("@peer_cache_10m") end
    if maximum <= 104857600 then return ngx.exec("@peer_cache_100m") end
    return ngx.exec("@peer_cache_1g")
end

return M
