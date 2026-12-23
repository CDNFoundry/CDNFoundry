-- Parsed certificate chains and private keys, ready to hand to OpenSSL, least recently used and bounded by memory.
-- Parsing PEM is the expensive part of choosing a certificate, so a worker keeps the parsed objects of the
-- certificates it is using. An entry is tied to the exact text it was parsed from: a renewed or replaced certificate
-- is parsed again on its next handshake. The caller looks the record up before every use, so a removed or revoked
-- certificate is refused whether or not it is still held here.
local ffi = require "ffi"
local ssl = require "ngx.ssl" -- also declares the two functions that free what it parses

local M = {}
local Cache = {}
Cache.__index = Cache

-- A conservative estimate of what one entry holds: the parsed key, each parsed certificate, and the text it came from.
-- Measured parsed objects are 10 to 16 KiB for a chain of two or three certificates.
local ENTRY_BYTES, CERTIFICATE_BYTES = 4096, 5120

local function weight(record)
    local certificate_pem, chain_pem = record.certificate_pem or "", record.chain_pem or ""
    local certificates = 0
    for _, pem in ipairs({certificate_pem, chain_pem}) do
        local _, found = pem:gsub("%-%-%-%-%-BEGIN CERTIFICATE", "")
        certificates = certificates + found
    end
    return ENTRY_BYTES + CERTIFICATE_BYTES * certificates + #certificate_pem + #chain_pem + #(record.private_key_pem or "")
end

-- The entries form a ring around a sentinel: the newest follows it, the oldest precedes it.
local function unlink(entry)
    entry.previous.following, entry.following.previous = entry.following, entry.previous
end

local function link_newest(self, entry)
    local ring = self.ring
    entry.previous, entry.following = ring, ring.following
    ring.following.previous = entry
    ring.following = entry
end

function M.new(maximum_bytes)
    local ring = {}
    ring.previous, ring.following = ring, ring
    return setmetatable({entries = {}, ring = ring, bytes = 0, maximum = maximum_bytes, count = 0}, Cache)
end

-- Frees the parsed objects at once. LuaJIT sees only a pointer, not the kilobytes OpenSSL holds behind it, so left to
-- the collector they would pile up while certificates are being replaced in the cache. A handshake that was given
-- these objects holds its own references to them.
local function release(entry)
    ffi.C.ngx_http_lua_ffi_free_cert(ffi.gc(entry.certificate, nil))
    ffi.C.ngx_http_lua_ffi_free_priv_key(ffi.gc(entry.key, nil))
end

function Cache:forget(id)
    local entry = self.entries[id]
    if not entry then return end
    release(entry)
    unlink(entry)
    self.entries[id] = nil
    self.bytes, self.count = self.bytes - entry.weight, self.count - 1
end

-- Drops the entries whose certificate is no longer in this set.
function Cache:retain(certificates)
    for id in pairs(self.entries) do
        if certificates[id] == nil then self:forget(id) end
    end
end

-- The parsed chain and key of one certificate record, or nil and why it cannot be parsed. Lua strings are
-- interned, so comparing the text an entry was built from costs the same as comparing three pointers.
function Cache:get(id, record)
    local entry = self.entries[id]
    if entry and entry.certificate_pem == record.certificate_pem and entry.chain_pem == record.chain_pem
        and entry.key_pem == record.private_key_pem then
        if self.ring.following ~= entry then
            unlink(entry)
            link_newest(self, entry)
        end
        return entry
    end
    self:forget(id)
    local certificate, certificate_error = ssl.parse_pem_cert((record.certificate_pem or "") .. (record.chain_pem or ""))
    local key, key_error = ssl.parse_pem_priv_key(record.private_key_pem or "")
    if not certificate or not key then return nil, certificate_error or key_error or "unknown" end
    entry = {
        id = id, certificate = certificate, key = key, weight = weight(record),
        certificate_pem = record.certificate_pem, chain_pem = record.chain_pem, key_pem = record.private_key_pem,
    }
    -- An entry larger than the whole budget is used for this handshake, not kept, and left to the collector.
    if entry.weight > self.maximum then return entry end
    while self.bytes + entry.weight > self.maximum do self:forget(self.ring.previous.id) end
    self.entries[id] = entry
    self.bytes, self.count = self.bytes + entry.weight, self.count + 1
    link_newest(self, entry)
    return entry
end

return M
