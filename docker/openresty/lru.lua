-- Least-recently-used caches with a safe size. resty.lrucache keeps its entries in Lua tables that evict one key and insert
-- another once the cache is full. A Lua table holds a power of two of slots: when the entries fill (almost) all of them, LuaJIT
-- finds no free slot for the new key and rebuilds the whole table on nearly every insert. A cache of 8,192 entries then spends
-- hundreds of microseconds on each new key, and one of 8,200 less than one. So a size just below or at a power of two is raised
-- to just above it, where half of the slots stay free.
local M = {}

function M.capacity(entries)
    local slots = 1
    while slots < entries do slots = slots * 2 end
    if entries > slots * 3 / 4 then return slots + 8 end
    return entries
end

function M.new(entries)
    return require("resty.lrucache").new(M.capacity(entries))
end

return M
