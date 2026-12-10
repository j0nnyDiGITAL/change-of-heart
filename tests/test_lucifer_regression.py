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
                               source.indexOf('function populatePersonaDropdown('));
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


    @unittest.skipUnless(shutil.which("node"), "Node is required for the browser-JS probe")
    def test_persona_skill_slots_require_explicit_edits(self):
        js = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync('web-app/static/app.js', 'utf8');
const functions = source.slice(source.indexOf('function saveCurrentDeckToActiveTarget('),
                               source.indexOf('function populatePersonaDropdown('));

for (const [memberSlot, stockSlot] of [[0,0], [0,1], [1,0]]) {
  const original = [9991, {id: '12'}, 9992, 0, 73, 0, 0, 0];
  const ids = [9991, 12, 9992, 0, 73, 0, 0, 0];
  const entry = {slot: stockSlot, persona_id: 1, level: 18, trait_id: 3,
                 flags: 3, exp: 100, stats: [10,10,10,10,10], skills: original};
  const joker_stock = [{persona_id: 2, skills: [21]}, {persona_id: 2, skills: [22]}];
  if (memberSlot === 0) joker_stock[stockSlot] = entry;
  const member = {slot: memberSlot, persona: memberSlot === 0 ? joker_stock[0] : entry};
  const save = {party: [member], joker_stock};
  const current = () => memberSlot === 0 ? save.joker_stock[stockSlot] : member.persona;
  const values = {personaSelect: '1', personaLevel: '18', personaTraitSelect: '3',
                  stat_st: '10', stat_ma: '10', stat_en: '10', stat_ag: '10', stat_lu: '10',
                  memberLevel: '18'};
  const elements = Object.fromEntries(Object.entries(values).map(([k,v]) => [k,{value:v}]));
  elements.skillsGrid = {appendChild(el) {
    const choices = [...el.innerHTML.matchAll(/<option value="([^"]+)"([^>]*)>/g)];
    el.value = (choices.find(c => c[2].includes('selected')) || choices[0])[1];
    elements[el.id] = el;
  }};
  const context = vm.createContext({
    CURRENT_SAVE: save, ACTIVE_MEMBER_INDEX: 0, ACTIVE_STOCK_SLOT: stockSlot,
    DB: {personas: [{id: 1, name: 'Arsene'}], skills: [{id:12,name:'Listed'},{id:'73',name:'Other'}]},
    document: {getElementById: id => elements[id] ?? null, createElement: () => ({style:{}})},
    renderStockChips() {}, renderElementalAffinities() {}
  });
  vm.runInContext(functions, context);
  const transactions = fs.readFileSync('web-app/static/save_transactions.js', 'utf8');
  context.window = {__LOAD_BASELINE: JSON.parse(JSON.stringify(save))};
  context.buildInventoryPayload = () => ({});
  context.UNLOCK_COMPENDIUM_PENDING = false;
  context.COMPENDIUM_DATA = null;
  vm.runInContext(transactions.slice(transactions.indexOf('function _readIntInput('),
                                    transactions.indexOf('async function saveActiveSaveFile(')), context);
  context.renderSkillsGrid(original);
  assert.equal(elements.skillSlot_0.value, '9991');
  assert.equal(elements.skillSlot_1.value, '12');
  assert.equal(elements.skillSlot_4.value, '73');
  // Even stale/missing controls cannot wipe saved skills on unrelated edits.
  elements.skillSlot_0.value = '0';
  delete elements.skillSlot_2;
  context.maxPersonaStats();
  assert.deepEqual(Array.from(current().stats), [99,99,99,99,99]);
  assert.deepEqual(Array.from(current().skills), ids);
  context.maxLevelActiveMember();
  assert.equal(current().level, 99);
  const edits = context.collectTypedEdits();
  const patch = edits.find(e => e.category === (memberSlot === 0 ? 'joker_stock' : 'party'));
  assert.ok(patch);
  assert.equal(Object.hasOwn(memberSlot === 0 ? patch.value : patch.value.persona, 'skills'), false);
  assert.deepEqual(Array.from(current().skills), ids);
  // Clear the requested slot, not the other stale/unknown slots.
  elements.skillSlot_1.value = '0';
  elements.skillSlot_1.onchange();
  assert.deepEqual(Array.from(current().skills), [9991,0,9992,0,73,0,0,0]);
  elements.skillSlot_1.value = '73';
  elements.skillSlot_1.onchange();
  assert.deepEqual(Array.from(current().skills), [9991,73,9992,0,73,0,0,0]);
  elements.skillSlot_1.value = '';
  elements.skillSlot_1.onchange();
  assert.deepEqual(Array.from(current().skills), [9991,73,9992,0,73,0,0,0]);
  if (memberSlot === 0) assert.equal(save.joker_stock[1-stockSlot].persona_id, 2);
}
"""
        proc = subprocess.run(["node", "-"], input=js, text=True, capture_output=True,
                              cwd=PROJECT, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
