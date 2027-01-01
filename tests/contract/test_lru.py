"""The cache sizes of the cell runtime (docker/openresty/lru.lua).

A full cache whose entries fill a power of two of table slots rebuilds its tables on nearly every insert. The sizing rule runs
in plain Lua; the cost of an insert is measured with the real cache library in tests/e2e/lru_insert_cost.py.
"""

import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULES = ROOT / "docker/openresty"


def interpreter() -> str | None:
    return next((shutil.which(name) for name in ("luajit", "lua5.1", "lua", "lua5.4") if shutil.which(name)), None)


class LruTest(unittest.TestCase):
    @unittest.skipUnless(interpreter(), "a Lua interpreter is required")
    def test_no_size_comes_close_to_filling_a_power_of_two(self):
        sizes = [1, 2, 100, 512, 1000, 1024, 4096, 6144, 6145, 8000, 8191, 8192, 8193, 16384, 65536]
        script = f'package.path = "{MODULES}/?.lua;" .. package.path\nlocal lru = require "lru"\nfor _, n in ipairs({{{",".join(map(str, sizes))}}}) do print(lru.capacity(n)) end'
        result = subprocess.run([interpreter(), "-"], input=script, capture_output=True, text=True, check=True)
        for wanted, got in zip(sizes, (int(float(line)) for line in result.stdout.split()), strict=True):
            slots = 1
            while slots < got:
                slots *= 2
            self.assertGreaterEqual(got, wanted, "a cache never holds less than was asked for")
            self.assertLessEqual(got, slots * 3 / 4, f"{wanted} became {got}, which fills its table of {slots} slots")

    def test_every_cache_of_the_runtime_is_sized_by_the_module(self):
        direct = [str(path.relative_to(ROOT)) for path in MODULES.glob("*.lua")
                  if path.name != "lru.lua" and re.search(r'require\s*\(?\s*"resty\.lrucache"\s*\)?\s*\.new|lrucache\.new', path.read_text())]
        self.assertEqual(direct, [])


if __name__ == "__main__":
    unittest.main()
