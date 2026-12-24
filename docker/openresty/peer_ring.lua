-- Which host of a PoP owns a cache key, and whether a peer list may be used. Pure functions: the hash and the
-- health test are passed in, so the same code runs in a cell and in the unit tests.
local M = {}

M.MAXIMUM_MEMBERS = 16
M.MAXIMUM_ADDRESSES = 2

-- Rendezvous hashing: the usable member with the highest hash of its name and the key. A member that stops being
-- usable gives up only its own keys, and a member that returns takes only those back.
function M.owner(names, resource, hash, usable)
    local best, best_score
    for _, name in ipairs(names) do
        if usable(name) then
            local score = hash(name .. "\0" .. resource)
            if not best_score or score > best_score or (score == best_score and name > best) then
                best, best_score = name, score
            end
        end
    end
    return best
end

local function ipv4(address)
    local a, b, c, d = address:match("^(%d%d?%d?)%.(%d%d?%d?)%.(%d%d?%d?)%.(%d%d?%d?)$")
    if not a then return false end
    a, b, c, d = tonumber(a), tonumber(b), tonumber(c), tonumber(d)
    if a > 255 or b > 255 or c > 255 or d > 255 then return false end
    -- Unspecified, loopback, link-local (which holds the metadata address) and multicast are never a peer.
    return a ~= 0 and a ~= 127 and not (a == 169 and b == 254) and a < 224
end

local function ipv6(address)
    if not address:find(":", 1, true) or not address:match("^[%x:%.]+$") or #address > 45 then return false end
    local lower = address:lower()
    return lower ~= "::" and lower ~= "::1" and not lower:match("^fe[89ab]") and not lower:match("^ff") and not lower:match("^::ffff:")
end

function M.address(value)
    return type(value) == "string" and (ipv4(value) or ipv6(value))
end

-- {"schema_version":1,"self":"<name>","members":[{"name","addresses":[..],"port"}]}. Returns the list in the form
-- the cell uses, or nil and the reason; a refused list leaves the one in use.
function M.validate(document)
    if type(document) ~= "table" or document.schema_version ~= 1 then return nil, "unsupported peer list" end
    local names, by_name = M.members(document.members)
    if not names then return nil, by_name end
    if type(document.self) ~= "string" or not by_name[document.self] then return nil, "this host is not in the list" end
    return {self = document.self, names = names, members = by_name}
end

-- The sorted names and the hosts by name of a member list, or nil and the reason.
function M.members(members)
    if type(members) ~= "table" or #members < 1 or #members > M.MAXIMUM_MEMBERS then return nil, "member count out of bounds" end
    local names, by_name = {}, {}
    for _, member in ipairs(members) do
        if type(member) ~= "table" or type(member.name) ~= "string" or #member.name > 64 or not member.name:match("^[%w%._%-]+$")
            or by_name[member.name] then return nil, "invalid member name" end
        local port = member.port
        if type(port) ~= "number" or port % 1 ~= 0 or port < 1 or port > 65535 then return nil, "invalid member port" end
        local addresses = member.addresses
        if type(addresses) ~= "table" or #addresses < 1 or #addresses > M.MAXIMUM_ADDRESSES then return nil, "invalid member addresses" end
        for _, address in ipairs(addresses) do
            if not M.address(address) then return nil, "invalid member address" end
        end
        names[#names + 1] = member.name
        by_name[member.name] = {port = port, addresses = addresses}
    end
    table.sort(names)
    return names, by_name
end

return M
