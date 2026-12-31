-- Networks on a public list, for the domains that chose to act on their visitors. The data set reaches the cell beside the IP
-- lists, already validated by the agent, and an address is looked up only for those domains.
local ip_list = require "ip_list"

local M = {}

local MAXIMUM_LISTS = 4
-- A list is checked once per decoded table, not once per request.
local checked = setmetatable({}, {__mode = "k"})

local function usable(list)
    local result = checked[list]
    if result == nil then
        result = type(list.name) == "string" and list.name ~= "" and type(list.expires_at) == "number" and ip_list.valid(list)
        checked[list] = result
    end
    return result
end

-- The name of the first current list that holds the packed address, or nil.
function M.find(data, packed, now)
    local lists = type(data) == "table" and data.lists
    if type(lists) ~= "table" or not packed then return nil end
    for index = 1, math.min(#lists, MAXIMUM_LISTS) do
        local list = lists[index]
        if type(list) == "table" and usable(list) and now < list.expires_at and ip_list.contains(list, packed) then return list.name end
    end
    return nil
end

return M
