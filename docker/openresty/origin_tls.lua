-- What TLS negotiates with origins. Nginx has no variable for the connection to an origin, so this reads it from the connection
-- itself, once for each new one: a connection that is kept open and used again is not a new handshake.
local ffi = require "ffi"
local ssl = require "ngx.ssl"
local request_counts = require "request_counts"

local C = ffi.C
ffi.cdef[[
    const char *SSL_get_version(const void *ssl);
    const char *SSL_get0_group_name(void *ssl);
    int CRYPTO_get_ex_new_index(int class_index, long argl, void *argp, void *new_func, void *dup_func, void *free_func);
    int SSL_set_ex_data(void *ssl, int idx, void *data);
    void *SSL_get_ex_data(const void *ssl, int idx);
]]

local M = {}

-- OpenSSL stores this mark with the connection, so it goes away with it (class 0 is CRYPTO_EX_INDEX_SSL).
local MARK = C.CRYPTO_get_ex_new_index(0, 0, nil, nil, nil, nil)
local COUNTED = ffi.cast("void *", 1)

local GROUPS = {
    x25519mlkem768 = "X25519MLKEM768", x25519 = "X25519", x448 = "X448", secp256r1 = "P-256", prime256v1 = "P-256", secp384r1 = "P-384", secp521r1 = "P-521",
}

function M.group_name(name)
    if not name or name == "" then return "none" end
    return GROUPS[name:lower()] or "other"
end

-- Runs when the first response header of an HTTPS origin has arrived, while its connection is still attached to the request.
function M.established()
    if MARK < 0 then return end
    local connection = ssl.get_upstream_ssl_pointer()
    if not connection or C.SSL_get_ex_data(connection, MARK) ~= nil then return end
    C.SSL_set_ex_data(connection, MARK, COUNTED)
    local group = C.SSL_get0_group_name(connection)
    request_counts.handshake(ffi.string(C.SSL_get_version(connection)), M.group_name(group ~= nil and ffi.string(group) or nil), "ok")
end

-- Nginx writes "-" as the connect time of an attempt that never had a usable connection: nothing answered, or TLS failed.
-- Attempts before the last " : " went to another edge host or to a cache tier, not to an origin.
function M.finished()
    local origins = (ngx.var.upstream_connect_time or ""):match("([^:]*)$")
    for attempt in origins:gmatch("[^,%s]+") do
        if attempt == "-" then request_counts.handshake("none", "none", "failed") end
    end
end

return M
