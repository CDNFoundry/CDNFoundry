-- Reads the runtime store the edge agent writes (edge-agent/store_plan.go describes the layout): an LMDB environment
-- mapped read-only into every worker. A lookup opens a short read transaction, copies one record out, and closes it
-- again, so a reader never blocks the agent's write transaction and always sees one consistent snapshot.
--
-- The system liblmdb is called through FFI. The OpenResty image is not rebuilt around a native module: the same
-- library version that ModSecurity already needs in the image reads what the agent wrote with it.
local ffi = require "ffi"
local cjson = require "cjson.safe"
local resty_sha256 = require "resty.sha256"

ffi.cdef[[
typedef struct MDB_env MDB_env;
typedef struct MDB_txn MDB_txn;
typedef struct MDB_cursor MDB_cursor;
typedef unsigned int MDB_dbi;
typedef struct { size_t mv_size; void *mv_data; } MDB_val;
int mdb_env_create(MDB_env **env);
int mdb_env_set_maxdbs(MDB_env *env, MDB_dbi dbs);
int mdb_env_set_mapsize(MDB_env *env, size_t size);
int mdb_env_open(MDB_env *env, const char *path, unsigned int flags, unsigned int mode);
void mdb_env_close(MDB_env *env);
int mdb_txn_begin(MDB_env *env, MDB_txn *parent, unsigned int flags, MDB_txn **txn);
int mdb_txn_commit(MDB_txn *txn);
void mdb_txn_abort(MDB_txn *txn);
int mdb_dbi_open(MDB_txn *txn, const char *name, unsigned int flags, MDB_dbi *dbi);
int mdb_get(MDB_txn *txn, MDB_dbi dbi, MDB_val *key, MDB_val *data);
int mdb_cursor_open(MDB_txn *txn, MDB_dbi dbi, MDB_cursor **cursor);
void mdb_cursor_close(MDB_cursor *cursor);
int mdb_cursor_get(MDB_cursor *cursor, MDB_val *key, MDB_val *data, int op);
char *mdb_strerror(int err);
]]

local MDB_RDONLY, MDB_NORDAHEAD = 0x20000, 0x800000
local MDB_NOTFOUND, MDB_MAP_RESIZED = -30798, -30785
local CURSOR_FIRST, CURSOR_NEXT = 0, 8
local DIGEST_BYTES = 16
local MAXIMUM_DATABASES = 40

local lib
for _, name in ipairs({"lmdb", "liblmdb.so.0"}) do
    local ok, loaded = pcall(ffi.load, name)
    if ok then lib = loaded; break end
end

local M = {available = lib ~= nil}
local Store = {}
Store.__index = Store

-- Workers run one request at a time between yields, and a read never yields, so one pair of values serves every call.
local key_value, data_value = ffi.new("MDB_val[1]"), ffi.new("MDB_val[1]")

local function failure(operation, code)
    return operation .. ": " .. ffi.string(lib.mdb_strerror(code))
end

local function sha_digest(text)
    local hash = resty_sha256:new()
    hash:update(text)
    return hash:final():sub(1, DIGEST_BYTES)
end

-- Opens the environment read-only. A worker opens it after it starts, never in the master, because an
-- environment must not be inherited across fork.
function M.open(directory)
    if not lib then return nil, "liblmdb is not available" end
    local env_out = ffi.new("MDB_env *[1]")
    local code = lib.mdb_env_create(env_out)
    if code ~= 0 then return nil, failure("create", code) end
    local env = env_out[0]
    code = lib.mdb_env_set_maxdbs(env, MAXIMUM_DATABASES)
    if code == 0 then code = lib.mdb_env_open(env, directory, MDB_RDONLY + MDB_NORDAHEAD, 0) end
    if code ~= 0 then
        lib.mdb_env_close(env)
        return nil, failure("open", code)
    end
    return setmetatable({env = env, dbi = {}, directory = directory}, Store)
end

function Store:close()
    if self.env then lib.mdb_env_close(self.env); self.env = nil end
end

local function begin(self)
    local txn_out = ffi.new("MDB_txn *[1]")
    local code = lib.mdb_txn_begin(self.env, nil, MDB_RDONLY, txn_out)
    if code == MDB_MAP_RESIZED then
        lib.mdb_env_set_mapsize(self.env, 0)
        code = lib.mdb_txn_begin(self.env, nil, MDB_RDONLY, txn_out)
    end
    if code ~= 0 then return nil, failure("begin", code) end
    return txn_out[0]
end

-- Database handles are opened inside a read transaction and kept once that transaction is committed.
local function database(self, txn, name)
    local handle = self.dbi[name]
    if handle then return handle end
    local dbi_out = ffi.new("MDB_dbi[1]")
    local code = lib.mdb_dbi_open(txn, name, 0, dbi_out)
    if code == MDB_NOTFOUND then return nil end
    if code ~= 0 then return nil, failure("open database " .. name, code) end
    self.dbi[name] = dbi_out[0]
    return dbi_out[0]
end

-- Returns the value as a Lua string, nil when the key or the database is absent, or nil and an error.
local function read(self, txn, name, key)
    local handle, err = database(self, txn, name)
    if not handle then return nil, err end
    key_value[0].mv_size = #key
    key_value[0].mv_data = ffi.cast("void *", key)
    local code = lib.mdb_get(txn, handle, key_value, data_value)
    if code == MDB_NOTFOUND then return nil end
    if code ~= 0 then return nil, failure("get", code) end
    return ffi.string(data_value[0].mv_data, data_value[0].mv_size)
end

local function finish(txn) lib.mdb_txn_commit(txn) end

local function verified_body(kind, key, record)
    if #record < DIGEST_BYTES then return nil, "record too short" end
    local body = record:sub(DIGEST_BYTES + 1)
    if sha_digest(kind .. "\0" .. key .. "\0" .. body) ~= record:sub(1, DIGEST_BYTES) then
        return nil, "record digest mismatch"
    end
    return body
end

local function decoded_record(kind, key, record)
    local body, err = verified_body(kind, key, record)
    if not body then return nil, kind .. " " .. key .. ": " .. err end
    local decoded = cjson.decode(body)
    if type(decoded) ~= "table" then return nil, kind .. " " .. key .. ": record does not decode" end
    return decoded
end

-- What the agent says a cell should serve, and which store this is.
function Store:cell_meta(cell)
    local txn, err = begin(self)
    if not txn then return nil, err end
    local meta_raw, meta_err = read(self, txn, "meta", "cell:" .. cell)
    local store_raw, store_err = read(self, txn, "meta", "store")
    finish(txn)
    if meta_err or store_err then return nil, meta_err or store_err end
    local meta, store = meta_raw and cjson.decode(meta_raw), store_raw and cjson.decode(store_raw)
    if type(meta) ~= "table" or type(store) ~= "table" then return nil, "cell meta is missing" end
    meta.store_id = store.store_id
    return meta
end

-- Every record read returns the value, an error, the record's digest and whether it is still the known one. A caller
-- that kept the value of a record passes its digest: when the store still holds the same, nothing is read or decoded.

-- The host record of one cell. nil without an error means the cell does not serve the name; an error means a
-- record exists but cannot be trusted, and the caller keeps what it has.
function Store:host(cell, hostname, known)
    local txn, err = begin(self)
    if not txn then return nil, err end
    local expected, index_err = read(self, txn, "index:" .. cell, hostname)
    local unchanged = expected ~= nil and expected == known
    local record, record_err
    if expected and not unchanged then record, record_err = read(self, txn, "hosts", hostname) end
    finish(txn)
    if index_err or record_err then return nil, index_err or record_err end
    if not expected then return nil end
    if unchanged then return nil, nil, expected, true end
    if not record then return nil, "host " .. hostname .. ": index names a record that is missing" end
    if record:sub(1, DIGEST_BYTES) ~= expected then return nil, "host " .. hostname .. ": record differs from the cell index" end
    local value, decode_err = decoded_record("hosts", hostname, record)
    return value, decode_err, expected
end

local function shared_record(self, name, id, known)
    local txn, err = begin(self)
    if not txn then return nil, err end
    local record, read_err = read(self, txn, name, id)
    finish(txn)
    if read_err then return nil, read_err end
    if not record then return nil end
    local digest = record:sub(1, DIGEST_BYTES)
    if digest == known then return nil, nil, digest, true end
    local value, decode_err = decoded_record(name, id, record)
    return value, decode_err, digest
end

function Store:certificate(id, known)
    return shared_record(self, "certs", id, known)
end

function Store:ip_list(id, known)
    return shared_record(self, "lists", id, known)
end

-- Big-endian unsigned integer of 8 bytes. Purge sequences and cache epochs stay far below 2^53.
local function number_at(value, offset)
    local result = 0
    for index = offset, offset + 7 do result = result * 256 + value:byte(index) end
    return result
end

-- The purge markers of one cache key (by its md5) and one domain, read in one transaction. Returns nil without an
-- error when the store has no purge state: the agent does not follow the purge log, and there is nothing to apply.
function Store:purge(url_hash, domain)
    local txn, err = begin(self)
    if not txn then return nil, err end
    local state, state_err = read(self, txn, "meta", "purge_state")
    local url, url_err, epoch, epoch_err
    if state then
        url, url_err = read(self, txn, "purge_urls", url_hash)
        epoch, epoch_err = read(self, txn, "purge_epochs", domain)
    end
    finish(txn)
    if state_err or url_err or epoch_err then return nil, state_err or url_err or epoch_err end
    if not state then return nil end
    if #state ~= 17 or (url and #url ~= 16) or (epoch and #epoch ~= 16) then return nil, "purge record has an unexpected size" end
    local floor = number_at(state, 10)
    return {
        ready = state:byte(1) == 1,
        generation = math.max(floor, url and number_at(url, 1) or 0),
        epoch = epoch and number_at(epoch, 1) or 0,
    }
end

-- Calls visit(hostname) for the names a cell serves, at most limit of them.
function Store:each_host(cell, limit, visit)
    local txn, err = begin(self)
    if not txn then return nil, err end
    local handle = database(self, txn, "index:" .. cell)
    local count = 0
    if handle then
        local cursor_out = ffi.new("MDB_cursor *[1]")
        if lib.mdb_cursor_open(txn, handle, cursor_out) == 0 then
            local code = lib.mdb_cursor_get(cursor_out[0], key_value, data_value, CURSOR_FIRST)
            while code == 0 and count < limit do
                count = count + 1
                visit(ffi.string(key_value[0].mv_data, key_value[0].mv_size))
                code = lib.mdb_cursor_get(cursor_out[0], key_value, data_value, CURSOR_NEXT)
            end
            lib.mdb_cursor_close(cursor_out[0])
        end
    end
    finish(txn)
    return count
end

return M
