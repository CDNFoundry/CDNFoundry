#!/usr/bin/env python3
"""The cost of a new key in a full cache, measured with the real cache library inside the edge image.

Every visitor address that a cell has not seen lately inserts into full caches. The sizes the runtime asks for must all stay
cheap, and the library's own size of 8192 is measured next to them as the control: if that one were cheap too, this test would
prove nothing.
"""

import pathlib
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from managed_waf import IMAGE, ROOT  # noqa: E402

MAXIMUM_MICROSECONDS = 10.0
SCRIPT = """
local function cost(cache, entries)
  for i = 1, entries * 2 do cache:set("10." .. i, {}) end
  local started = os.clock()
  for i = 1, 5000 do cache:set("11." .. i, {}) end
  return (os.clock() - started) / 5000 * 1e6
end
for _, entries in ipairs({512, 1024, 4096, 8192}) do
  io.stdout:write("sized ", entries, " ", cost(require("lru").new(entries), entries), "\\n")
end
io.stdout:write("control 8192 ", cost(require("resty.lrucache").new(8192), 8192), "\\n")
os.exit(0)
"""


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-lru-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        (temporary / "cost.lua").write_text(SCRIPT)
        (temporary / "nginx.conf").write_text(
            'events {}\nhttp {\n lua_package_path "/etc/cdnfoundry/?.lua;/usr/local/openresty/lualib/?.lua;;";\n init_by_lua_file /work/cost.lua;\n}\n')
        for file in temporary.iterdir():
            file.chmod(0o644)
        result = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "-v", f"{temporary}:/work:ro", "-v", f"{ROOT / 'docker/openresty/lru.lua'}:/etc/cdnfoundry/lru.lua:ro",
             "--entrypoint", "openresty", IMAGE, "-c", "/work/nginx.conf"], capture_output=True, text=True, timeout=120)
    found = {(kind, int(size)): float(cost) for kind, size, cost in re.findall(r"^(sized|control) (\d+) ([\d.e+-]+)$", result.stdout, re.M)}
    assert len(found) == 5, result.stdout + result.stderr
    for (kind, size), cost in found.items():
        print(f"{kind} {size}: {cost:.2f} us for each new key")
    assert all(cost < MAXIMUM_MICROSECONDS for (kind, _), cost in found.items() if kind == "sized"), found
    assert found[("control", 8192)] > MAXIMUM_MICROSECONDS, "the unsized cache is cheap here, so this run proves nothing"
    print("lru_insert_cost=passed")


if __name__ == "__main__":
    main()
