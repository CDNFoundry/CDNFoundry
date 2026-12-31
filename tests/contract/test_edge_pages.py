"""The words of the pages the edge writes: every language is complete, plain text, and chosen by country."""

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = r'''
package.path = arg[1] .. "/docker/openresty/?.lua;" .. package.path
local pages = require "edge_pages"
for language, texts in pairs(pages.TEXTS) do
    for key in pairs(pages.TEXTS.de) do assert(texts[key], language .. " has no " .. tostring(key)) end
    for key, value in pairs(texts) do
        assert(pages.TEXTS.en[key], language .. " has an unknown key " .. tostring(key))
        for _, text in ipairs(type(value) == "table" and value or {value}) do
            assert(text ~= "" and not text:find('[<>&"]'), language .. " " .. tostring(key) .. " is not plain text")
        end
    end
end
for country, languages in pairs(pages.COUNTRIES) do
    assert(country:find("^%u%u$"), country)
    for _, language in ipairs(languages) do assert(pages.TEXTS[language], country .. " names " .. language) end
end
local seen = {}
for country in arg[2]:gmatch("%u%u") do assert(pages.COUNTRIES[country], "no language for " .. country) seen[country] = true end
-- Country data uses XK for Kosovo, which has no code in the platform's own list.
seen.XK = true
for country in pairs(pages.COUNTRIES) do assert(seen[country], country .. " is not a country of the platform") end
for language in pairs(pages.TEXTS) do
    local used = false
    for _, languages in pairs(pages.COUNTRIES) do for _, name in ipairs(languages) do used = used or name == language end end
    assert(used, "no country reads " .. language)
end
local short = require "edge_pages_short"
for language, words in pairs(short.TEXTS) do assert(#words == #short.ORDER, language .. " has " .. #words .. " texts") end
for _, case in ipairs({
    {"IR", nil, "fa"}, {"IR", "en", "fa"}, {"SE", nil, "sv"}, {"NO", "nn-NO", "nb"}, {"IL", "ar", "ar"}, {"IN", "bn-IN", "bn"}, {"PH", "tl", "fil"}, {"KZ", "ru", "ru"},
    {"DE", "en", "de"}, {"US", "de", "en"}, {"ZZ", nil, "en"}, {nil, nil, "en"},
    {"CH", nil, "de"}, {"CH", "en", "de"}, {"CH", "it;q=0.3,fr-CH;q=0.8", "fr"}, {"CH", "fr;q=0,it", "it"}, {"CH", string.rep("x,", 5000) .. "fr", "de"},
    {"SG", "zh-CN", "zh-Hans"}, {"HK", "zh-HK,en;q=0.5", "zh-Hant"}, {"BE", ";;;,,=q", "nl"},
}) do
    local got = pages.language(case[1], case[2])
    assert(got == case[3], tostring(case[1]) .. " " .. tostring(case[2]) .. " gave " .. got)
end
for _, language in ipairs({"ar", "fa", "he", "ur"}) do assert(pages.direction(language) == "rtl") end
assert( pages.direction("de") == "ltr")
print("ok")
'''


def test_every_language_is_complete_and_chosen_by_country(tmp_path: pathlib.Path) -> None:
    lua = shutil.which("luajit") or shutil.which("lua") or shutil.which("lua5.1")
    if lua is None:
        pytest.skip("no Lua interpreter")
    script = tmp_path / "pages.lua"
    script.write_text(SCRIPT)
    vocabulary = (ROOT / "core/app/Support/GeoVocabulary.php").read_text()
    countries = re.search(r"COUNTRIES = '([A-Z,]+)'", vocabulary).group(1)
    result = subprocess.run([lua, str(script), str(ROOT), countries], text=True, capture_output=True, check=False)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr
