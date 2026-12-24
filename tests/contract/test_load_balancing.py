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
