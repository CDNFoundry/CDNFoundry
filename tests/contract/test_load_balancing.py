"""Which origin of a hostname's pools serves a request (docker/openresty/load_balancing.lua)."""

import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = ROOT / "docker/openresty"

SCRIPT = r"""
package.path = arg[1] .. "/?.lua;" .. package.path
local lb = require "load_balancing"
local function origin(host, weight) return {host = host, weight = weight} end
local config = {load_balancing = {pools = {{id = 7, origins = {origin("a", 3), origin("b", 1)}}}}}
local counts = {a = 0, b = 0}
for i = 0, 9999 do
    local chosen, reference = lb.choose(config, i / 10000)
    counts[chosen.host] = counts[chosen.host] + 1
    assert(lb.origin(config, reference) == chosen, "a later phase must find the same origin")
end
assert(counts.a == 7500 and counts.b == 2500, "weights " .. counts.a .. " " .. counts.b)
assert(lb.choose(config, 0.999999).host == "b")

local function memory()
    local values = {}
    return {values = values,
        get = function(_, key) return values[key] end,
        set = function(_, key, value) values[key] = value end,
        add = function(_, key, value) if values[key] ~= nil then return false end values[key] = value return true end,
        delete = function(_, key) values[key] = nil end,
        incr = function(_, key, by, init) values[key] = (values[key] or init) + by return values[key] end}
end
local function pool(id, ...) return {id = id, origins = {...}} end
local steered = {load_balancing = {
    pools = {pool(1, origin("default-a", 1), origin("default-b", 1)), pool(2, origin("asia", 1)), pool(3, origin("europe", 1))},
    countries = {SG = 2}, continents = {EU = 3, AS = 1},
}}
local function at(country, continent) return function() return country, continent end end
assert(lb.choose(steered, 0, at("SG", "AS")).host == "asia", "a country wins over its continent")
assert(lb.choose(steered, 0, at("DE", "EU")).host == "europe")
assert(lb.choose(steered, 0, at("JP", "AS")).host == "default-a")
assert(lb.choose(steered, 0, at(nil, nil)).host == "default-a", "an unknown location uses the default pool")
assert(lb.choose(config, 0, function() error("a hostname that does not steer never looks a location up") end).host == "a")

local health = memory()
local function fail(cfg, host, times)
    for i = 1, times do
        for point = 0, 0.99, 0.5 do
            local chosen, reference = lb.choose(cfg, point, at(nil, nil), health)
            if chosen.host == host then lb.outcome(cfg, reference, true, health) break end
        end
    end
end
fail(steered, "default-a", lb.FAILURES - 1)
assert(lb.choose(steered, 0, at(nil, nil), health).host == "default-a", "below the threshold nothing changes")
local _, reference = lb.choose(steered, 0, at(nil, nil), health)
lb.outcome(steered, reference, false, health)
fail(steered, "default-a", lb.FAILURES - 1)
assert(lb.choose(steered, 0, at(nil, nil), health).host == "default-a", "a success starts the count again")
fail(steered, "default-a", 1)
assert(lb.choose(steered, 0, at(nil, nil), health).host == "default-b", "a failed origin is left out")
fail(steered, "default-b", lb.FAILURES)
assert(lb.choose(steered, 0, at(nil, nil), health).host == "asia", "a pool that is down gives way to the next in order")
assert(select(3, lb.choose(steered, 0, at(nil, nil), health)) == "pool_fallback")
assert(select(3, lb.choose(steered, 0, at("DE", "EU"), health)) == nil, "the picked pool itself raises no transition")
assert(lb.choose(steered, 0, at("DE", "EU"), health).host == "europe")
for _, down in ipairs({{2, "asia"}, {3, "europe"}}) do
    health:set("down:" .. lb.key({id = down[1]}, origin(down[2], 1)), true)
end
assert(lb.choose(steered, 0, at("SG", "AS"), health).host == "asia", "with everything down the picked pool serves as configured")
assert(lb.choose(steered, 0, at(nil, nil), health).host == "default-a")
assert(select(3, lb.choose(steered, 0, at(nil, nil), health)) == "pool_down")

-- Health checks: thresholds, hold-down, and marks that only the check of that origin can set.
package.loaded["cjson.safe"] = {encode = function(value) return value end, decode = function(value) if value == "" then return nil end return value end}
package.loaded["origin_resolver"] = {}
local clock = 1000
ngx = {now = function() return clock end}
local checks = require "origin_health"
local check = {path = "/", interval_seconds = 10, failure_threshold = 3, recovery_threshold = 2, hold_down_seconds = 30}
local checked = {load_balancing = {pools = {{id = 5, health_check = check, origins = {origin("a", 1), origin("b", 1)}}}}}
local store = memory()
local rawget_ = store.get
store.get = function(self, key) local value = rawget_(self, key) if value == nil and key:match("^state:") then return "" end return value end
local first = checked.load_balancing.pools[1]
local target = {key = lb.check_key(first, first.origins[1]), check = check}
local function result(ok) checks.record(store, target, ok, 5) end
local function host() return lb.choose(checked, 0, at(nil, nil), store).host end
result(false) result(false)
assert(host() == "a", "two failures are below the threshold")
result(true) result(false) result(false)
assert(host() == "a", "a success starts the count again")
result(false)
assert(host() == "b", "three failures in a row take the origin out")
result(true) result(true)
assert(host() == "b", "the hold-down keeps it out although it answers again")
clock = clock + 31
result(true)
assert(host() == "a", "it returns after the hold-down")
assert(lb.check_key({}, origin("a", 1)) == nil)

-- Latency steering: the fastest healthy origin, moving only for a clearly faster one and not before the hold-down.
lb.now = function() return clock end
first.steering = "latency"
local function latency(index, value) store:set("latency:" .. lb.check_key(first, first.origins[index]), value) end
latency(1, 100)
assert(lb.choose(checked, 0.9, at(nil, nil), store).host == "b", "an unknown latency falls back to the weights")
latency(2, 50)
assert(host() == "b", "the faster origin is preferred")
latency(1, 45)
clock = clock + 100
assert(host() == "b", "a slightly faster origin does not move traffic")
latency(1, 30)
assert(host() == "a")
latency(2, 1)
assert(host() == "a" or clock < 0, "not before the hold-down")
clock = clock + 31
assert(host() == "b")
store:set("out:" .. lb.check_key(first, first.origins[2]), true)
assert(host() == "a", "an unhealthy origin is left at once")
first.steering = nil

-- Affinity: one visitor, one origin, while it is healthy.
lb.hash = function(value)
    local h = 5381
    for i = 1, #value do h = (h * 33 + value:byte(i)) % 4294967296 end
    return (h % 100003 + 1) / 100005
end
local sticky = {load_balancing = {affinity = true, pools = {pool(9, origin("x", 1), origin("y", 1), origin("z", 1))}}}
local seen, kept = {}, memory()
for n = 1, 300 do
    local function who() return "192.0.2." .. n end
    local chosen = lb.choose(sticky, 0, at(nil, nil), kept, who).host
    assert(lb.choose(sticky, 0.99, at(nil, nil), kept, who).host == chosen, "a visitor keeps the origin")
    seen[chosen] = (seen[chosen] or 0) + 1
    kept:set("down:" .. lb.key(sticky.load_balancing.pools[1], origin("x", 1)), true)
    local after = lb.choose(sticky, 0, at(nil, nil), kept, who).host
    assert(after ~= "x" and (chosen == "x" or after == chosen), "only the visitors of a failed origin move")
    kept:delete("down:" .. lb.key(sticky.load_balancing.pools[1], origin("x", 1)))
end
assert(seen.x and seen.y and seen.z, "visitors are spread")
-- A hostname without pools is left to its own origin.
for _, other in ipairs({{}, {load_balancing = {}}, {load_balancing = {pools = {}}}, {load_balancing = {pools = {{id = 1, origins = {}}}}}, {load_balancing = "x"}}) do
    assert(lb.choose(other, 0.5) == nil)
end
assert(lb.origin(config, "8:1") == nil and lb.origin(config, "") == nil and lb.origin(config, "7:9") == nil)
"""


class LoadBalancing(unittest.TestCase):
    def test_selection(self):
        interpreter = next((shutil.which(name) for name in ("lua5.4", "lua5.3", "lua") if shutil.which(name)), None)
        if interpreter is None:
            self.skipTest("no Lua 5.3 or 5.4 interpreter available")
        with tempfile.TemporaryDirectory() as directory:
            script = pathlib.Path(directory) / "run.lua"
            script.write_text(SCRIPT)
            result = subprocess.run([interpreter, str(script), str(MODULE)], capture_output=True, text=True, cwd=directory)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
