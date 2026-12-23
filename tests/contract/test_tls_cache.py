"""A parsed certificate is never used for a record it was not parsed from, and the parsed set stays inside its bound.

The cache module (docker/openresty/tls_cache.lua) runs against a stub of ngx.ssl that records what it parsed. Real
handshakes against a real cell, with renewal and removal, are qualified in tests/e2e/certificate_cache.py.
"""

import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]

PRELUDE = f"""
package.path = "{ROOT / "docker/openresty"}/?.lua;" .. package.path
parses, freed = 0, 0
package.preload["ffi"] = function() return {{gc = function(object) return object end, C = {{
  ngx_http_lua_ffi_free_cert = function() freed = freed + 1 end, ngx_http_lua_ffi_free_priv_key = function() freed = freed + 1 end,
}}}} end
package.preload["ngx.ssl"] = function() return {{
  parse_pem_cert = function(pem) parses = parses + 1; if pem:find("broken") then return nil, "bad certificate" end return {{chain = pem}} end,
  parse_pem_priv_key = function(pem) if pem == "" then return nil, "no key" end return {{key = pem}} end,
}} end
local tls_cache = require "tls_cache"
local function record(name, key)
  return {{certificate_pem = "-----BEGIN CERTIFICATE-----" .. name, chain_pem = "-----BEGIN CERTIFICATE-----issuer",
    private_key_pem = key or ("key-" .. name)}}
end
"""


def interpreter() -> str | None:
    return next((shutil.which(name) for name in ("luajit", "lua5.1", "lua", "lua5.4") if shutil.which(name)), None)


@unittest.skipIf(interpreter() is None, "no Lua interpreter available")
class TlsCache(unittest.TestCase):
    def lua(self, body: str) -> str:
        with tempfile.TemporaryDirectory() as directory:
            script = pathlib.Path(directory) / "run.lua"
            script.write_text(PRELUDE + body)
            result = subprocess.run([interpreter(), str(script)], capture_output=True, text=True, cwd=directory)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def test_one_record_is_parsed_once_and_a_changed_record_again(self):
        out = self.lua("""
local cache = tls_cache.new(1024 * 1024)
local first = cache:get("a", record("old"))
assert(cache:get("a", record("old")) == first and parses == 1)
-- Renewed under the same id: certificate, chain and key are each enough to parse again.
local renewed = cache:get("a", record("new"))
assert(renewed.certificate.chain:find("new") and renewed.key.key == "key-new" and parses == 2)
local rekeyed = cache:get("a", record("new", "other-key"))
assert(rekeyed.key.key == "other-key" and parses == 3)
local rechained = record("new", "other-key"); rechained.chain_pem = "-----BEGIN CERTIFICATE-----issuer2"
assert(cache:get("a", rechained).certificate.chain:find("issuer2") and parses == 4)
print(cache.count)
""")
        self.assertEqual(out, "1")

    def test_a_record_that_does_not_parse_leaves_nothing_behind(self):
        out = self.lua("""
local cache = tls_cache.new(1024 * 1024)
cache:get("a", record("good"))
local parsed, reason = cache:get("a", record("broken"))
assert(parsed == nil and reason == "bad certificate")
print(cache.count, cache.bytes)
""")
        self.assertEqual(out, "0\t0")

    def test_the_least_recently_used_entry_leaves_when_memory_is_full(self):
        out = self.lua("""
local probe = tls_cache.new(1024 * 1024); probe:get("a", record("a"))
local each = probe.bytes
local cache = tls_cache.new(3 * each + 64)
for _, name in ipairs({"a", "b", "c"}) do cache:get(name, record(name)) end
cache:get("a", record("a"))
cache:get("d", record("d"))
assert(cache.entries.a and not cache.entries.b and cache.entries.c and cache.entries.d)
for i = 1, 1000 do cache:get("n" .. (i % 40), record("n" .. (i % 40))); assert(cache.bytes <= 3 * each + 64) end
print(cache.count)
""")
        self.assertEqual(out, "3")

    def test_an_entry_larger_than_the_bound_is_served_and_not_kept(self):
        out = self.lua("""
local cache = tls_cache.new(100)
assert(cache:get("a", record("a")).key.key == "key-a")
print(cache.count, cache.bytes)
""")
        self.assertEqual(out, "0\t0")

    def test_forget_and_retain_drop_removed_certificates(self):
        out = self.lua("""
local cache = tls_cache.new(1024 * 1024)
for _, name in ipairs({"a", "b", "c"}) do cache:get(name, record(name)) end
cache:forget("a"); cache:forget("missing")
cache:retain({b = record("b")})
assert(freed == 4) -- chain and key of each entry that left, once
print(cache.count, cache.entries.b ~= nil, cache.entries.c)
""")
        self.assertEqual(out, "1\ttrue\tnil")


if __name__ == "__main__":
    unittest.main()
