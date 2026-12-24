-- Request tracing for the domains that turned it on (docs/guides/log-push.md). Nothing is sent during a request: the decision,
-- made once, travels in $cdn_trace to the access log as "trace id:parent span id:start in milliseconds", and to the origin as
-- the W3C traceparent header. The span ids are derived from the request id, so the control plane can compute them again.
local tracing = {}

local function visitor_context()
    local header = ngx.var.http_traceparent
    if not header or #header ~= 55 then return end
    local matched = ngx.re.match(header, "^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$", "jo")
    if not matched or matched[1] == string.rep("0", 32) or matched[2] == string.rep("0", 16) then return end
    return matched[1], matched[2]
end

-- The value of $cdn_trace, empty for a request that is not traced. `weight` is how many requests a raw row of this domain
-- stands for when only some rows are kept: "0" means this request writes no row, so it cannot be traced, and a traced share
-- is drawn from the kept rows so that tracing adds no row.
function tracing.begin(settings, weight)
    local percent = tonumber(settings.sample_percent)
    if not percent or percent <= 0 then return "" end
    local rows = 1
    if weight then
        rows = tonumber(weight) or 0
        if rows < 1 then return "" end
    end
    if math.random() >= percent * rows / 100 then return "" end
    local id, parent
    if settings.trust_visitor == true then id, parent = visitor_context() end
    return (id or ngx.var.request_id) .. ":" .. (parent or "") .. ":" .. string.format("%.0f", ngx.req.start_time() * 1000)
end

-- What the origin receives. A visitor's own trace context passes only when the domain trusts it.
function tracing.forward(settings)
    local trace = ngx.var.cdn_trace
    if settings.trust_visitor ~= true then
        ngx.req.clear_header("traceparent")
        ngx.req.clear_header("tracestate")
    end
    if not trace or trace == "" then return end
    ngx.req.set_header("traceparent", "00-" .. trace:sub(1, 32) .. "-" .. ngx.md5(ngx.var.request_id):sub(17) .. "-01")
    ngx.req.set_header("X-CDN-Trace", "1")
end

return tracing
