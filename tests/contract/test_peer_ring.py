"""Which host of a PoP owns a cache key, and which peer lists a cell accepts (docker/openresty/peer_ring.lua)."""

import hashlib
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = ROOT / "docker/openresty"

# A stand-in for ngx.md5_bin: well spread and the same everywhere. The cell's own hash is exercised by the e2e.
SCRIPT = r"""
package.path = arg[1] .. "/?.lua;" .. package.path
local ring = require "peer_ring"
local function hash(value)
    local a, b = 2166136261, 5381
    for i = 1, #value do
        a = ((a ~ value:byte(i)) * 16777619) % 4294967296
        b = (b * 33 + value:byte(i)) % 4294967296
    end
    a = ((a ~ (a >> 15)) * 2246822519) % 4294967296
    return string.format("%08x%08x", a ~ (a >> 13), b)
end
local names = {"a", "b", "c"}
local function owners(list, down)
    local result = {}
    for i = 1, 30000 do
        result[i] = ring.owner(list, "http|example.test|/object/" .. i, hash, function(n) return n ~= down end)
    end
    return result
end
local all, without, four = owners(names), owners(names, "b"), owners({"a", "b", "c", "d"})
local counts, moved, stolen, gained = {a = 0, b = 0, c = 0}, 0, 0, 0
for i = 1, #all do
    counts[all[i]] = counts[all[i]] + 1
    if all[i] ~= "b" and without[i] ~= all[i] then moved = moved + 1 end
    if four[i] ~= all[i] then
        if four[i] == "d" then gained = gained + 1 else stolen = stolen + 1 end
    end
end
for _, n in ipairs(names) do assert(counts[n] > 9500 and counts[n] < 10500, "unbalanced " .. n .. " " .. counts[n]) end
assert(moved == 0, "losing a host moved keys of another: " .. moved)
assert(stolen == 0, "adding a host moved keys between the others: " .. stolen)
assert(gained > 7000 and gained < 8000, "a fourth host takes about a quarter: " .. gained)
assert(ring.owner(names, "x", hash, function() return false end) == nil)

local function list(members, self) return {schema_version = 1, self = self or "a", members = members} end
local function member(name, address, port) return {name = name, addresses = {address}, port = port or 18601} end
local good = assert(ring.validate(list({member("b", "10.0.0.2"), member("a", "fd00::1")})))
assert(good.self == "a" and good.names[1] == "a" and good.names[2] == "b")
local many = {}
for i = 1, 17 do many[i] = member("h" .. i, "10.0.0." .. i) end
for label, document in pairs({
    empty = list({}), many = list(many, "h1"), schema = {schema_version = 2, self = "a", members = {member("a", "10.0.0.1")}},
    stranger = list({member("b", "10.0.0.2")}), twice = list({member("a", "10.0.0.1"), member("a", "10.0.0.2")}),
    loopback = list({member("a", "127.0.0.1")}), metadata = list({member("a", "169.254.169.254")}),
    unspecified = list({member("a", "0.0.0.0")}), multicast = list({member("a", "224.0.0.1")}),
    loopback6 = list({member("a", "::1")}), linklocal6 = list({member("a", "fe80::1")}), mapped = list({member("a", "::ffff:127.0.0.1")}),
    name = list({member("a b", "10.0.0.1")}, "a b"), hostname = list({member("a", "peer.example.test")}),
    port = list({member("a", "10.0.0.1", 70000)}), addresses = list({{name = "a", addresses = {}, port = 1}}),
}) do
    local value, reason = ring.validate(document)
    assert(value == nil and type(reason) == "string", "accepted " .. label)
end
assert(ring.validate("text") == nil and ring.validate(nil) == nil)
"""


class PeerRing(unittest.TestCase):
    def test_balance_minimal_movement_and_list_validation(self):
        interpreter = next((shutil.which(name) for name in ("lua5.4", "lua5.3") if shutil.which(name)), None)
        if interpreter is None:
            self.skipTest("no Lua 5.3 or 5.4 interpreter available")
        with tempfile.TemporaryDirectory() as directory:
            script = pathlib.Path(directory) / "run.lua"
            script.write_text(SCRIPT)
            result = subprocess.run([interpreter, str(script), str(MODULE)], capture_output=True, text=True, cwd=directory)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
