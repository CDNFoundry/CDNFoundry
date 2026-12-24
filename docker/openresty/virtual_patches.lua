-- Virtual patches: narrow rules that stop requests exploiting one known vulnerability. The set is built by
-- scripts/waf/convert_virtual_patches.py from reviewed rules and ships inside the image; a cell never downloads rules.
-- Every condition reads the request the way the source rule's engine does, or reads less of it, never more.
local cjson = require "cjson.safe"

local M = {}

local MAXIMUM_BYTES = 262144
local MAXIMUM_PATCHES = 500
local MAXIMUM_VALUES = 1000
local MAXIMUM_DEPTH = 32
local ZONES = {METHOD = true, URI = true, URI_FULL = true, ARGS = true, ARGS_NAMES = true, HEADERS = true, HEADERS_NAMES = true,
    BODY_ARGS = true, BODY_ARGS_NAMES = true, RAW_BODY = true}
local MATCHES = {equals = true, contains = true, startsWith = true, endsWith = true, regex = true}
local TRANSFORMS = {lowercase = string.lower, uppercase = string.upper}

local function hex(value) return string.char(tonumber(value, 16)) end

-- The urlDecode transform: %XX and + are decoded, anything malformed is kept.
function TRANSFORMS.urldecode(value)
    if not value:find("[%%+]") then return value end
    return (value:gsub("%+", " "):gsub("%%(%x%x)", hex))
end

-- The path as a URL parser leaves it: decoded once, + unchanged, and left alone when any escape is malformed.
local function decode_path(path)
    if not path:find("%", 1, true) then return path end
    if path:gsub("%%%x%x", ""):find("%", 1, true) then return path end
    return (path:gsub("%%(%x%x)", hex))
end

local function anchor_of(group)
    for _, condition in ipairs(group) do
        if #condition.z == 1 and (condition.z[1] == "URI" or condition.z[1] == "URI_FULL") and condition.m ~= "regex" and #condition.p >= 4 then
            return condition.p:lower()
        end
    end
end

local function check_condition(condition)
    if type(condition) ~= "table" or type(condition.z) ~= "table" or #condition.z == 0 or type(condition.t) ~= "table"
        or not MATCHES[condition.m] or type(condition.p) ~= "string" or condition.p == "" or #condition.p > 512 then return false end
    for _, zone in ipairs(condition.z) do if not ZONES[zone] then return false end end
    for _, transform in ipairs(condition.t) do if not TRANSFORMS[transform] then return false end end
    if condition.v ~= nil then
        if type(condition.v) ~= "table" or #condition.v == 0 then return false end
        for index, name in ipairs(condition.v) do
            if type(name) ~= "string" then return false end
            condition.v[index] = name:lower()
        end
    end
    if condition.m == "regex" then
        local _, _, failure = ngx.re.find("", condition.p, "jos")
        if failure then return false end
    end
    return true
end

-- Every condition of a group must hold, so the order decides only the cost: the ones that need no header, query or body first.
local function cheapest_first(group)
    local first, rest = {}, {}
    for _, condition in ipairs(group) do
        local zone = #condition.z == 1 and condition.z[1]
        if zone == "URI" or zone == "URI_FULL" then
            condition.target = zone
            condition.form = zone .. ":" .. table.concat(condition.t, ",")
        end
        local list = (condition.target or zone == "METHOD") and first or rest
        list[#list + 1] = condition
    end
    for _, condition in ipairs(rest) do first[#first + 1] = condition end
    return first
end

-- A compiled set from the document's text, or nil and why. A set with one unusable rule is not used at all.
function M.compile(text)
    if type(text) ~= "string" or #text > MAXIMUM_BYTES then return nil, "too_large" end
    local document = cjson.decode(text)
    if type(document) ~= "table" or document.schema_version ~= 1 or type(document.patches) ~= "table" then return nil, "malformed" end
    if #document.patches == 0 or #document.patches > MAXIMUM_PATCHES then return nil, "size" end
    local anchors, seen, ids = {}, {}, {}
    for _, patch in ipairs(document.patches) do
        if type(patch) ~= "table" or type(patch.id) ~= "string" or not patch.id:match("^CVE%-%d%d%d%d%-%d+$") or #patch.id > 24
            or ids[patch.id] or type(patch.groups) ~= "table" or #patch.groups == 0 or #patch.groups > 8 then return nil, "patch" end
        ids[patch.id] = true
        for index, group in ipairs(patch.groups) do
            if type(group) ~= "table" or #group == 0 or #group > 12 then return nil, "patch" end
            for _, condition in ipairs(group) do
                if not check_condition(condition) then return nil, "condition" end
            end
            patch.groups[index] = cheapest_first(group)
            local anchor = anchor_of(group)
            if not anchor then return nil, "anchor" end
            if not seen[anchor] then
                seen[anchor] = true
                anchors[#anchors + 1] = (anchor:gsub("[%^%$%(%)%.%[%]%*%+%-%?%{%}|\\]", "\\%0"))
            end
        end
    end
    return {patches = document.patches, combined = table.concat(anchors, "|"), ids = ids}
end

function M.load(path)
    local file = io.open(path, "rb")
    if not file then return nil, "missing" end
    local text = file:read(MAXIMUM_BYTES + 1)
    file:close()
    return M.compile(text)
end

-- Whether any patch's fixed path text is in the request target, in any form a condition could read it. One search.
function M.might_match(set, uri)
    local text = uri
    if uri:find("[%%+]") then
        local once = uri:gsub("%%(%x%x)", hex)
        text = uri .. "\n" .. once .. "\n" .. TRANSFORMS.urldecode(once)
    end
    return ngx.re.find(text:lower(), set.combined, "jo") ~= nil
end

local function pairs_of(query, names, values)
    local count = 0
    for pair in (query or ""):gmatch("[^&]+") do
        count = count + 1
        if count > MAXIMUM_VALUES then return end
        local separator = pair:find("=", 1, true)
        names[#names + 1] = TRANSFORMS.urldecode(separator and pair:sub(1, separator - 1) or pair)
        values[#values + 1] = TRANSFORMS.urldecode(separator and pair:sub(separator + 1) or "")
    end
end

-- The leaves of a JSON document under the names the source engine gives them: json.a.b, json.list.0. Strings and booleans
-- are kept with their values. Numbers and nulls are kept by name only (bare), since their written form is lost.
local function flatten(value, name, depth, names, values, bare)
    if depth > MAXIMUM_DEPTH or #names + #bare >= MAXIMUM_VALUES then return end
    local kind = type(value)
    if kind == "table" then
        for key, child in pairs(value) do
            local part = type(key) == "number" and tostring(key - 1) or key
            flatten(child, name .. "." .. part, depth + 1, names, values, bare)
        end
    elseif kind == "string" or kind == "boolean" then
        names[#names + 1] = name
        values[#values + 1] = tostring(value)
    elseif kind == "number" or value == cjson.null then
        bare[#bare + 1] = name
    end
end

-- The fields of a form upload that are not files.
local function multipart_fields(body, content_type, names, values)
    local boundary = content_type:match('[Bb][Oo][Uu][Nn][Dd][Aa][Rr][Yy]="([^"]+)"') or content_type:match("[Bb][Oo][Uu][Nn][Dd][Aa][Rr][Yy]=([^%s;,]+)")
    if not boundary or #boundary > 200 then return end
    local delimiter = "--" .. boundary
    local start = body:find(delimiter, 1, true)
    while start and #names < MAXIMUM_VALUES do
        local from = start + #delimiter
        local finish = body:find("\r\n" .. delimiter, from, true)
        if not finish then return end
        local head_end = body:find("\r\n\r\n", from, true)
        if head_end and head_end < finish then
            local head = body:sub(from, head_end):lower()
            local name = body:sub(from, head_end):match('[;%s][Nn][Aa][Mm][Ee]="([^"]*)"')
            if name and not head:find("filename", 1, true) then
                names[#names + 1] = name
                values[#values + 1] = body:sub(head_end + 4, finish - 1)
            end
        end
        start = finish + 2
    end
end

local function body_fields(request)
    if request.body_names then return end
    local names, values, bare = {}, {}, {}
    request.body_names, request.body_values, request.body_bare_names = names, values, bare
    local body = request.read_body()
    if not body then return end
    local content_type = request.content_type or ""
    local kind = content_type:lower():match("^%s*(.*)$")
    if kind:sub(1, 33) == "application/x-www-form-urlencoded" then
        pairs_of(body, names, values)
    elseif kind:sub(1, 19) == "multipart/form-data" then
        multipart_fields(body, content_type, names, values)
    elseif kind:sub(1, 16) == "application/json" then
        flatten(cjson.decode(body), "json", 0, names, values, bare)
    end
end

-- The values one zone holds for a condition.
local function zone_values(zone, variables, request, out)
    if zone == "METHOD" then out[#out + 1] = request.method
    elseif zone == "URI" then out[#out + 1] = request.path
    elseif zone == "URI_FULL" then out[#out + 1] = request.uri
    elseif zone == "RAW_BODY" then
        local kind = (request.content_type or ""):lower()
        -- The source engine parses XML and keeps no raw text of it.
        if not (kind:find("^%s*application/xml") or kind:find("^%s*text/xml")) then out[#out + 1] = request.read_body() end
    elseif zone == "HEADERS" then
        for _, name in ipairs(variables) do
            local value = request.headers()[name]
            if type(value) == "table" then for _, item in ipairs(value) do out[#out + 1] = item end
            elseif value then out[#out + 1] = value end
        end
    elseif zone == "HEADERS_NAMES" then
        for name in pairs(request.headers()) do
            if name:sub(1, 5) ~= "x-cdn" then out[#out + 1] = name end
        end
    else
        local names, values
        if zone == "ARGS" or zone == "ARGS_NAMES" then
            if not request.arg_names then
                request.arg_names, request.arg_values = {}, {}
                pairs_of(request.query, request.arg_names, request.arg_values)
            end
            names, values = request.arg_names, request.arg_values
        else
            body_fields(request)
            names, values = request.body_names, request.body_values
        end
        if zone == "ARGS_NAMES" or zone == "BODY_ARGS_NAMES" then
            for _, name in ipairs(names) do out[#out + 1] = name end
            if zone == "BODY_ARGS_NAMES" then
                for _, name in ipairs(request.body_bare_names) do out[#out + 1] = name end
            end
        elseif not variables then
            for _, value in ipairs(values) do out[#out + 1] = value end
        else
            local lowered = request.lowered[names]
            if not lowered then
                lowered = {}
                for index, name in ipairs(names) do lowered[index] = name:lower() end
                request.lowered[names] = lowered
            end
            for index, lower in ipairs(lowered) do
                for _, wanted in ipairs(variables) do
                    if lower == wanted then out[#out + 1] = values[index]; break end
                end
            end
        end
    end
end

local function transformed(condition, value)
    for _, transform in ipairs(condition.t) do value = TRANSFORMS[transform](value) end
    return value
end

local function matches(condition, value)
    local kind, pattern = condition.m, condition.p
    if kind == "equals" then return value == pattern end
    if kind == "contains" then return value:find(pattern, 1, true) ~= nil end
    if kind == "startsWith" then return value:sub(1, #pattern) == pattern end
    if kind == "endsWith" then return value:sub(-#pattern) == pattern end
    return ngx.re.find(value, pattern, "joms") ~= nil
end

local function holds(condition, request)
    if condition.target then
        -- Most patches read the path in one of a few forms, so each form is made once for a request.
        local value = request.forms[condition.form]
        if not value then
            value = transformed(condition, condition.target == "URI" and request.path or request.uri)
            request.forms[condition.form] = value
        end
        return matches(condition, value)
    end
    local values = {}
    for _, zone in ipairs(condition.z) do zone_values(zone, condition.v, request, values) end
    for _, value in ipairs(values) do
        if matches(condition, transformed(condition, value)) then return true end
    end
    return false
end

-- The identifier of the first patch the request matches, or nil. `off` holds the patches a domain turned off.
-- request: method, uri (the raw target), query (raw), content_type, headers() and read_body().
function M.match(set, request, off)
    local uri = request.uri
    if not M.might_match(set, uri) then return nil end
    request.path = decode_path(uri:match("^[^?#]*"))
    request.forms, request.lowered = {}, {}
    for _, patch in ipairs(set.patches) do
        if not (off and off[patch.id]) then
            for _, group in ipairs(patch.groups) do
                local all = true
                for _, condition in ipairs(group) do
                    if not holds(condition, request) then all = false; break end
                end
                if all then return patch.id end
            end
        end
    end
end

return M
