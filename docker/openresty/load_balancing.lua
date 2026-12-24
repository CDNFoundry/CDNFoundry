-- Which origin of a hostname's pools serves a request. A hostname without pools is not this module's business: its own
-- origin and backup stay with the runtime. The cell decides from data it already holds, and the destination checks of the
-- chosen origin run in the runtime exactly as for a single origin.
local M = {}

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

-- The chosen origin and the reference that finds it again in a later phase, or nil when the hostname uses no pool.
function M.choose(config, point)
    local pools = pools_of(config)
    local pool = pools and pools[1]
    if not pool or type(pool.origins) ~= "table" or not pool.origins[1] then return nil end
    local indexes = {}
    for index = 1, #pool.origins do indexes[index] = index end
    local index = weighted(pool.origins, indexes, point)
    return pool.origins[index], tostring(pool.id) .. ":" .. index
end

function M.origin(config, reference)
    local id, index = tostring(reference or ""):match("^(%d+):(%d+)$")
    for _, pool in ipairs(pools_of(config) or {}) do
        if tostring(pool.id) == id then return pool.origins[tonumber(index)], pool end
    end
end

return M
