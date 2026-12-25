"""Static guard for the cached-request path of the cell.

LuaJIT cannot record the creation of a closure, and it rewrites every return of a function that contains one so it closes
upvalues, which it cannot record either. One inline callback in such a function leaves it in the interpreter.
"""

import pathlib
import re
import unittest

OPENRESTY = pathlib.Path(__file__).resolve().parents[2] / "docker/openresty"
HOT = {
    "runtime.lua": [
        "function M.access()", "function M.client_limit_key(address)", "client_limit_key = function(address)",
        "function M.receive_body_within_limit(limits)", "local function request_header_rules(rules, request)",
        "function M.response_header_rules()", "function M.virtual_patch(config, security)", "function M.finish()",
        "function M.public_headers()", "local function request_cache_key(domain, host, cache, cache_rule)",
    ],
    "cache_key.lua": ["local function encode_component(value)", "function M.target(raw_target, policy, parameters)"],
}


def body(source: str, header: str) -> str:
    lines = source.split("\n")
    start = lines.index(header)
    end = next(index for index in range(start + 1, len(lines)) if lines[index] == "end")
    return "\n".join(line for line in lines[start + 1:end] if not line.lstrip().startswith("--"))


class EdgeJitHotPathTest(unittest.TestCase):
    def test_no_closure_is_created_on_the_request_path(self) -> None:
        for name, headers in HOT.items():
            source = (OPENRESTY / name).read_text()
            for header in headers:
                with self.subTest(file=name, function=header):
                    self.assertIsNone(re.search(r"\bfunction\b\s*[\w.:]*\s*\(", body(source, header)))

    def test_workers_raise_the_compiler_limits(self) -> None:
        source = (OPENRESTY / "runtime.lua").read_text()
        self.assertIn('require("jit.opt").start(unpack(M.JIT_LIMITS))', body(source, "function M.start()"))


if __name__ == "__main__":
    unittest.main()
