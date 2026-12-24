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
assert(lb.choose(steered, 0, at("DE", "EU"), health).host == "europe")
for _, down in ipairs({{2, "asia"}, {3, "europe"}}) do
    health:set("down:" .. lb.key({id = down[1]}, origin(down[2], 1)), true)
end
assert(lb.choose(steered, 0, at("SG", "AS"), health).host == "asia", "with everything down the picked pool serves as configured")
assert(lb.choose(steered, 0, at(nil, nil), health).host == "default-a")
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
