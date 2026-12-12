"""Nori's Lua bindings with the Omarchy helper and a fixture compositor."""

import shutil
import subprocess
import unittest
from pathlib import Path


OMARCHY = Path("/usr/share/omarchy")
TEMPLATE = Path(__file__).resolve().parents[1] / "desktop/bindings.lua.in"


@unittest.skipUnless(shutil.which("lua") and (OMARCHY / "default/hypr/helpers.lua").is_file(),
                     "requires Lua and Omarchy's binding helper")
class KeybindingTest(unittest.TestCase):
    def test_emergency_chord_routes_only_to_emergency_even_if_modifiers_release_first(self):
        script = r'''
local omarchy, template = ...
package.path = omarchy .. "/?.lua;" .. package.path
local binds, commands = {}, {}
hl = {
    dsp = {exec_cmd = function(command) return function() hl.exec_cmd(command) end end},
    exec_cmd = function(command) commands[#commands + 1] = command:match("[^/]+$") end,
    bind = function(keys, action, options)
        binds[#binds + 1] = {keys = keys, action = action, options = options}
    end,
}
require("default.hypr.helpers")
dofile(template)

local function edge(keys, release)
    for _, bind in ipairs(binds) do
        if not not bind.options.release == release
                and (bind.keys == keys or (bind.options.ignore_mods and bind.keys == "F9"
                    and keys == "CTRL + SHIFT + F9")) then
            bind.action()
        end
    end
end

edge("CTRL + SHIFT + F8", false)
edge("CTRL + SHIFT + F9", false)
edge("CTRL + SHIFT + F9", true)
edge("CTRL + SHIFT + F9", false)
edge("F9", true)
assert(table.concat(commands, ",") == "nori-emergency,nori-emergency", table.concat(commands, ","))

edge("F9", false)
edge("CTRL + SHIFT + F9", true)
assert(table.concat(commands, ",") == "nori-emergency,nori-emergency,nori-press,nori-release")
'''
        result = subprocess.run(["lua", "-", str(OMARCHY), str(TEMPLATE)], input=script,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
