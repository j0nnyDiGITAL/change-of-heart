"""Regression tests for the Lucifer dropdown and safe stock edits."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from core.editor import SaveEditor
from core.session import SaveSession
from server import build_reference_db


PROJECT = Path(__file__).resolve().parents[1]


class LuciferRegressionTests(unittest.TestCase):
    def setUp(self):
        self.editor = SaveEditor(
            (PROJECT / "tests/fixtures/canonical_save.dat").read_bytes(),
            strict_crc=True,
        )

    def test_dropdown_and_writers_use_playable_lucifer(self):
        db = build_reference_db()
        shown = [p["id"] for p in db["personas"] if p["name"] == "Lucifer"]
        self.assertEqual(shown, [0x00FD])
        before = self.editor.parser.data_payload
        banned = self.editor.set_persona_stock_slot(0, 1, persona_id=0x00E6)
        self.assertEqual(banned["status"], "invalid")
        equipped = self.editor.set_equipped_persona(0, persona_id=0x00E6)
        self.assertEqual(equipped["status"], "invalid")
        self.assertEqual(self.editor.parser.data_payload, before)

    def test_stat_only_edit_preserves_every_other_byte_and_reopens(self):
        self.assertEqual(self.editor.set_persona_stock_slot(
            0, 1, persona_id=0x00FD, level=90,
            skills=[10], stats=[50] * 5
        )["status"], "success")
        before = self.editor.parser.data_payload
        session = SaveSession.__new__(SaveSession)
        session.apply_modifications_to_editor(
            self.editor, {"joker_stock": [{"slot": 1, "stats": {"st": 51}}]}
        )
        start = (self.editor.PC31_OFFSET_PARTY_BASE
                 + self.editor.PC31_STOCK_BASE_REL
                 + self.editor.PC31_STOCK_STRIDE)
        after = self.editor.parser.data_payload
        self.assertEqual([i for i, (a, b) in enumerate(zip(before, after))
                          if a != b], [start + 0x1C])
        reopened = SaveEditor(self.editor.save_to_bytes(), strict_crc=True)
        slot = reopened.get_persona_stock(0)[1]
        self.assertEqual(slot["persona_id"], 0x00FD)
        self.assertEqual(slot["skills"], [10] + [0] * 7)
        self.assertEqual(slot["stats"], [51, 50, 50, 50, 50])

    @unittest.skipUnless(shutil.which("node"), "Node is required for the browser-JS probe")
    def test_production_js_only_clears_on_explicit_empty_selection(self):
        js = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync('web-app/static/app.js', 'utf8');
const functions = source.slice(source.indexOf('function onPersonaSelectChange()'),
                               source.indexOf('function maxPersonaStats()'));
const elements = { personaSelect: {value: ''}, personaLevel: {value: '90'},
                   personaTraitSelect: {value: '0'}, stat_st: {value: '51'} };
const save = {party: [{slot: 0}], joker_stock: [
  {slot: 0, persona_id: 253, persona: 'Lucifer', flags: 1, stats: [50,50,50,50,50]}
]};
const context = {
  CURRENT_SAVE: save, ACTIVE_MEMBER_INDEX: 0, ACTIVE_STOCK_SLOT: 0,
  DB: {personas: [{id: 253, name: 'Lucifer'}]},
  document: {getElementById: id => elements[id] || (id === 'velvetPersonaPortrait' ? null : {value: '50'})},
  renderStockChips() {}, renderElementalAffinities() {}
};
vm.createContext(context);
vm.runInContext(functions, context);
context.saveCurrentDeckToActiveTarget();
assert.equal(save.joker_stock[0].persona_id, 253);
assert.equal(save.joker_stock[0].stats[0], 50);
elements.personaSelect.value = '253';
context.saveCurrentDeckToActiveTarget();
assert.equal(save.joker_stock[0].persona_id, 253);
assert.equal(save.joker_stock[0].stats[0], 51);
elements.personaSelect.value = '0';
context.saveCurrentDeckToActiveTarget();
assert.equal(save.joker_stock[0].persona_id, 253);
context.onPersonaSelectChange();
assert.equal(save.joker_stock[0].persona_id, 0);
assert.equal(save.joker_stock[0].empty, true);
process.stdout.write(JSON.stringify({passed: true}));
"""
        proc = subprocess.run(["node", "-"], input=js, text=True, capture_output=True,
                              cwd=PROJECT, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["passed"])
