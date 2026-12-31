-- Verified crawlers. The data set names each crawler, the text its user agent carries and the networks its operator publishes.
-- It reaches the cell beside the IP lists, and an address is looked up only when a user agent names one of the crawlers.
local ip_list = require "ip_list"

local M = {}

local MAXIMUM_CRAWLERS = 16
local MAXIMUM_AGENT_BYTES = 512
-- A list is checked once per decoded table, not once per request.
local checked = setmetatable({}, {__mode = "k"})

local function usable(crawler)
    local result = checked[crawler]
    if result == nil then
        result = type(crawler.agent) == "string" and crawler.agent ~= "" and (crawler.group == "search" or crawler.group == "ai")
            and ip_list.valid(crawler)
        checked[crawler] = result
    end
    return result
end

-- Whether the operator's file names networks of the visitor's address family. A list that calls itself full but holds IPv4
-- networks only says nothing about the crawler's IPv6 addresses.
local function covers(crawler, packed)
    local ranges = packed and (#packed == 4 and crawler.v4 or #packed == 16 and crawler.v6)
    return type(ranges) == "table" and #ranges > 0
end

-- What the request claims to be: nil when its user agent names no crawler. Otherwise {verdict, group}:
--   "verified"   the address is on a named crawler's list,
--   "false"      it is on none, and every named crawler has a complete list that is still current and covers the address family,
--   "unverified" it is on none, but that cannot be held against the visitor.
function M.judge(data, user_agent, packed, now)
    local crawlers = type(data) == "table" and data.crawlers
    if type(crawlers) ~= "table" or type(user_agent) ~= "string" or user_agent == "" then return nil end
    local agent = user_agent:sub(1, MAXIMUM_AGENT_BYTES):lower()
    local named, group, certain = false, nil, true
    for index = 1, math.min(#crawlers, MAXIMUM_CRAWLERS) do
        local crawler = crawlers[index]
        if type(crawler) == "table" and usable(crawler) and agent:find(crawler.agent, 1, true) then
            if packed and ip_list.contains(crawler, packed) then return {verdict = "verified", group = crawler.group} end
            named, group = true, crawler.group
            certain = certain and crawler.complete == true and covers(crawler, packed) and type(crawler.current_until) == "number" and now < crawler.current_until
        end
    end
    if not named then return nil end
    return {verdict = certain and "false" or "unverified", group = group}
end

return M
