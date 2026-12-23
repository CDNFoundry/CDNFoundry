"""A batch of request counts the cell cannot keep must be counted as dropped, never lost in silence.

The module (docker/openresty/request_counts.lua) runs in plain Lua with a full shared queue and an unreachable Vector
standing in for the runtime. Delivery through a real cell is qualified in tests/e2e/sampled_rows_parity.py.
"""

import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = ROOT / "docker/openresty"

SCRIPT = f"""
package.path = "{MODULE}/?.lua;" .. package.path
package.preload["cjson.safe"] = function()
  return {{encode = function(value) return value end, decode = function(value) return value end}}
end
local values, logs, batch = {{}}, {{}}, {{{{requests = 3}}, {{requests = 4}}}}
local waiting = {{batch}}
local shared = {{
  add = function(_, key, value) if values[key] ~= nil then return false end values[key] = value return true end,
  delete = function(_, key) values[key] = nil end,
  incr = function(_, key, by, initial) values[key] = (values[key] or initial) + by return values[key] end,
  rpop = function() return table.remove(waiting) end,
  rpush = function() return nil, "no memory" end,
}}
ngx = {{
  shared = {{request_counts = shared}}, ERR = "error", WARN = "warn",
  log = function(level, ...) logs[#logs + 1] = level .. " " .. table.concat({{...}}) end,
  socket = {{tcp = function()
    return {{settimeouts = function() end, connect = function() return nil, "connection refused" end}}
  end}},
}}
require("request_counts").send()
print(values.dropped)
for _, line in ipairs(logs) do print(line) end
"""


def interpreter() -> str | None:
    return next((shutil.which(name) for name in ("luajit", "lua5.1", "lua", "lua5.4") if shutil.which(name)), None)


@unittest.skipIf(interpreter() is None, "no Lua interpreter available")
class RequestCounts(unittest.TestCase):
    def test_a_batch_that_cannot_go_back_into_the_queue_is_counted_and_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            script = pathlib.Path(directory) / "run.lua"
            script.write_text(SCRIPT)
            result = subprocess.run([interpreter(), str(script)], capture_output=True, text=True, cwd=directory)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "7")
        self.assertIn("error request count queue refused a batch (no memory); requests not counted since start: 7", lines)


if __name__ == "__main__":
    unittest.main()
