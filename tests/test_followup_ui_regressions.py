"""
Follow-up Regression Tests: Execute the actual production JS (app.js + save_transactions.js)
inside Node.js wired to the live HTTP backend (P5RWebHandler) against disposable fixture copies.
"""

import base64
import json
import subprocess
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path

from core.binary_oracle import find_byte_diff_ranges
from core.crypto import SaveContainer
from core.editor import SaveEditor
from core.session import SaveSession
import server as web_server


NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const http = require('http');

const BASE_URL = process.env.COH_BASE_URL;
const SAVE_PATH = process.env.COH_SAVE_PATH;
const ZERO_SAVE_PATH = process.env.COH_ZERO_SAVE_PATH;

function makeEl(id, initialValue = '') {
  return {
    id,
    value: initialValue,
    textContent: '',
    innerHTML: '',
    disabled: false,
    checked: false,
    style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    children: [],
    appendChild(c) { this.children.push(c); },
    remove() {},
    click() {},
  };
}

const elements = {};
const ids = [
  'inputFname', 'inputLname', 'inputGroupName', 'inputMoney',
  'memberLevel', 'memberHP', 'memberSP', 'partyMemberSelect',
  'personaSelect', 'personaLevel', 'personaTraitSelect',
  'stat_st', 'stat_ma', 'stat_en', 'stat_ag', 'stat_lu',
  'characterStageName', 'activeMemberBadge', 'partyMemberStandeeImg',
  'personaDeckHeader', 'stockChipsContainer', 'stockSlotBadge',
  'partyEvolutionContainer', 'partyEvolutionSelect', 'partyEvolutionTierBadge',
  'personaLockNote', 'velvetPersonaPortrait', 'phantomThiefRibbon',
  'topMoneyText', 'topPlaytimeText', 'topDateText', 'topProtagName',
  'stagedDirtyBadge', 'discardStagedBtn', 'integrityBadge',
  'backupSelectDropdown', 'statusBarText', 'sequenceBreakSafetyModal',
  'safetyWarningList', 'skillsGrid', 'elementalAffinitiesBox'
];
for (const id of ids) elements[id] = makeEl(id);
for (let i = 0; i < 8; i++) elements[`skillSlot_${i}`] = makeEl(`skillSlot_${i}`, '0');

let lastAlert = null;
let lastConfirm = true;
let lastDownloadedB64 = null;
let lastPendingReceipt = null;
let approvePendingModal = true;
let pendingModalPromise = null;

const context = {
  console,
  Math,
  JSON,
  Object,
  Array,
  String,
  Number,
  Boolean,
  Set,
  Map,
  Uint8Array,
  Blob: class Blob { constructor(parts) { this.parts = parts; } },
  URL: { createObjectURL: (b) => b },
  atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  setTimeout: (fn) => { try { fn(); } catch (_) {} },
  alert: (msg) => { lastAlert = String(msg); },
  confirm: () => lastConfirm,
  localStorage: { getItem: () => null, setItem: () => {} },
  window: {
    __INVENTORY_BASELINE: '{}',
    location: { origin: BASE_URL },
  },
  document: {
    body: { classList: { toggle() {}, contains() { return false; } }, appendChild() {} },
    getElementById(id) {
      if (!elements[id]) elements[id] = makeEl(id);
      return elements[id];
    },
    createElement(tag) {
      const el = makeEl(`_dyn_${tag}`);
      if (tag === 'a') {
        el.click = () => {
          if (el.href && el.href.parts && el.href.parts[0] instanceof Uint8Array && (!el.download || el.download.endsWith('.DAT'))) {
            lastDownloadedB64 = Buffer.from(el.href.parts[0]).toString('base64');
          }
        };
      }
      return el;
    },
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  fetch: async (url, opts = {}) => {
    const u = new URL(url, BASE_URL);
    const bodyStr = opts.body || null;
    const headers = Object.assign({ Origin: BASE_URL, Host: u.host }, opts.headers || {});
    if (bodyStr !== null) {
      headers['Content-Length'] = String(Buffer.byteLength(bodyStr, 'utf8'));
    }
    return new Promise((resolve, reject) => {
      const req = http.request({
        hostname: u.hostname,
        port: u.port,
        path: u.pathname + u.search,
        method: opts.method || 'GET',
        headers,
      }, (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          resolve({
            ok: res.statusCode >= 200 && res.statusCode < 300,
            status: res.statusCode,
            json: async () => JSON.parse(text),
            text: async () => text,
          });
        });
      });
      req.on('error', reject);
      if (bodyStr) req.write(bodyStr);
      req.end();
    });
  },
};
context.window.window = context.window;
vm.createContext(context);

// Load production scripts
vm.runInContext(fs.readFileSync('web-app/static/app.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('web-app/static/save_transactions.js', 'utf8'), context);

// Override UI render stubs that touch complex tables not needed for these checks,
// and hook showPendingChangesModal to capture actual receipt items
context.renderPartySelector = () => {};
context.renderSkillsGrid = (skills) => {
  (skills || []).forEach((s, i) => { elements[`skillSlot_${i}`].value = String(typeof s === 'object' ? (s.id || 0) : (s || 0)); });
};
context.renderElementalAffinities = () => {};
context.renderSocialStats = () => {};
context.renderConfidants = () => {};
context.renderUnifiedItemList = () => {};
context.renderCompendium = () => {};
context.collectAllSequenceBreakRisks = () => [];
context.buildInventoryPayload = () => ({ stacks: {}, owned_gear: {} });
context.showPendingChangesModal = (items, onConfirm) => {
  lastPendingReceipt = items;
  if (approvePendingModal) {
    pendingModalPromise = Promise.resolve(onConfirm());
  }
};

async function loadPath(p) {
  const res = await context.fetch('/api/load', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: p }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error('Load failed: ' + JSON.stringify(data));
  // Call the production renderer without stubbing its status helper.
  context._applyLoadedSaveData(data, p);
  if (!elements["status-text"].textContent.includes("Save loaded:")) {
    throw new Error("The real shared UI status did not reach the sidebar.");
  }
  context._lastToken = data.token;
  return data;
}

(async () => {
  const out = {};

  // --- TEST 1A: Zero HP/SP untouched across member switch + no-op save ---
  await loadPath(ZERO_SAVE_PATH);
  out.zero_rendered_hp = elements.memberHP.value;
  out.zero_rendered_sp = elements.memberSP.value;
  context.selectPartyMemberByIndex(1);
  context.selectPartyMemberByIndex(0);
  out.zero_after_switch_hp = elements.memberHP.value;
  out.zero_after_switch_sp = elements.memberSP.value;
  out.zero_edits_after_switch = context.collectTypedEdits();
  lastConfirm = true;
  await context.saveActiveSaveFile('in_place');
  const st1 = await (await context.fetch('/api/state', { headers: { 'X-Session-Token': context._lastToken } })).json();
  const bk1 = await (await context.fetch('/api/backups', { headers: { 'X-Session-Token': context._lastToken } })).json();
  out.zero_noop_revision = st1.revision;
  out.zero_noop_backups = bk1.backups.length;

  // --- TEST 1B: Yen-only change on zero-HP/SP fixture ---
  elements.inputMoney.value = '123456';
  out.yen_only_edits = context.collectTypedEdits();
  pendingModalPromise = null;
  await context.saveActiveSaveFile('in_place');
  if (pendingModalPromise) await pendingModalPromise;

  // --- TEST 1C: Explicit nonzero -> zero HP/SP persists ---
  await loadPath(SAVE_PATH);
  elements.memberHP.value = '0';
  elements.memberSP.value = '0';
  approvePendingModal = true;
  pendingModalPromise = null;
  await context.saveActiveSaveFile('in_place');
  if (pendingModalPromise) await pendingModalPromise;
  const reloadedZero = await loadPath(SAVE_PATH);
  out.explicit_zero_persisted_hp = reloadedZero.party[0].hp;
  out.explicit_zero_persisted_sp = reloadedZero.party[0].sp;

  // --- TEST 2A: Joker stock slot 1 edit without switching slots -> Save a Copy ---
  await loadPath(SAVE_PATH);
  context.selectStockSlot(1);
  const origSlot1Lvl = Number(elements.personaLevel.value);
  const newSlot1Lvl = origSlot1Lvl === 77 ? 78 : 77;
  elements.personaLevel.value = String(newSlot1Lvl);
  lastDownloadedB64 = null;
  lastPendingReceipt = null;
  approvePendingModal = true;
  pendingModalPromise = null;
  await context.saveActiveSaveFile('copy');
  if (pendingModalPromise) await pendingModalPromise;
  out.stock_receipt_no_switch = lastPendingReceipt;
  out.stock_copy_b64_no_switch = lastDownloadedB64;
  out.expected_slot1_lvl = newSlot1Lvl;

  // --- TEST 2B: Joker stock slot 1 edit, switch away to slot 0 and back -> Save a Copy ---
  await loadPath(SAVE_PATH);
  context.selectStockSlot(1);
  elements.personaLevel.value = '88';
  context.selectStockSlot(0);
  context.selectStockSlot(1);
  out.stock_slot1_after_switch = elements.personaLevel.value;
  lastDownloadedB64 = null;
  lastPendingReceipt = null;
  pendingModalPromise = null;
  await context.saveActiveSaveFile('copy');
  if (pendingModalPromise) await pendingModalPromise;
  out.stock_copy_b64_after_switch = lastDownloadedB64;

  // --- TEST 2C: Cancel review produces no write ---
  await loadPath(SAVE_PATH);
  context.selectStockSlot(1);
  elements.personaLevel.value = '66';
  lastDownloadedB64 = null;
  approvePendingModal = false;
  await context.saveActiveSaveFile('copy');
  out.canceled_download = lastDownloadedB64;

  console.log('HARNESS_RESULT=' + JSON.stringify(out));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


class TestFollowupUIRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), web_server.P5RWebHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_production_js_zero_hp_sp_and_joker_stock_end_to_end(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            save_path = Path(td) / "SLOT1" / "DATA.DAT"
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(canonical)

            zero_ed = SaveEditor(canonical, strict_crc=True)
            zero_ed.set_party_stat(0, hp=0, sp=0)
            zero_bytes = zero_ed.save_to_bytes()
            zero_path = Path(td) / "ZERO" / "DATA.DAT"
            zero_path.parent.mkdir(parents=True, exist_ok=True)
            zero_path.write_bytes(zero_bytes)

            harness_file = Path(td) / "run_harness.js"
            harness_file.write_text(NODE_HARNESS, encoding="utf-8")

            env = {
                **__import__("os").environ,
                "COH_BASE_URL": self.base_url,
                "COH_SAVE_PATH": str(save_path),
                "COH_ZERO_SAVE_PATH": str(zero_path),
            }
            proc = subprocess.run(
                ["node", str(harness_file)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stderr}\n{proc.stdout}")
            line = next(l for l in proc.stdout.splitlines() if l.startswith("HARNESS_RESULT="))
            res = json.loads(line[len("HARNESS_RESULT="):])

            # 1A: Zero HP/SP stays 0 across render & member switch; no-op save leaves file/rev/backups untouched
            self.assertEqual(str(res["zero_rendered_hp"]), "0")
            self.assertEqual(str(res["zero_rendered_sp"]), "0")
            self.assertEqual(str(res["zero_after_switch_hp"]), "0")
            self.assertEqual(str(res["zero_after_switch_sp"]), "0")
            self.assertEqual(res["zero_edits_after_switch"], [])
            self.assertEqual(res["zero_noop_revision"], 1)
            self.assertEqual(res["zero_noop_backups"], 0)

            # 1B: Yen-only change on zero-HP/SP fixture changes ONLY money (0x035C0..0x035C4)
            self.assertEqual(len(res["yen_only_edits"]), 1)
            self.assertEqual(res["yen_only_edits"][0]["category"], "header")
            self.assertEqual(res["yen_only_edits"][0]["key"], "money")
            c_z1, c_z2 = SaveContainer(), SaveContainer()
            c_z1.unpack_raw(zero_bytes, strict_crc=True)
            c_z2.unpack_raw(zero_path.read_bytes(), strict_crc=True)
            z_diffs = find_byte_diff_ranges(c_z1.data_bytes, c_z2.data_bytes)
            self.assertEqual(len(z_diffs), 1)
            self.assertEqual(z_diffs[0]["offset"], 0x035C0)

            # 1C: Explicit nonzero -> zero HP/SP persists
            self.assertEqual(res["explicit_zero_persisted_hp"], 0)
            self.assertEqual(res["explicit_zero_persisted_sp"], 0)

            # Reset save_path to canonical before checking Save a Copy invariance for 2A/2B
            # (Note: 1C modified save_path in place, so 2A/2B loaded the 1C-updated save_path)
            save_after_1c = save_path.read_bytes()

            # 2A: Joker stock slot 1 edit without switching slots -> review shows slot_1, copy persists, source untouched
            self.assertTrue(any(r["category"] == "joker_stock" and r["name"] == "slot_1" for r in res["stock_receipt_no_switch"]))
            self.assertIsNotNone(res["stock_copy_b64_no_switch"])
            copied_bytes = base64.b64decode(res["stock_copy_b64_no_switch"])
            copied_ed = SaveEditor(copied_bytes, strict_crc=True)
            self.assertEqual(copied_ed.get_persona_stock(0)[1]["level"], res["expected_slot1_lvl"])
            self.assertEqual(copied_ed.get_equipped_persona(0), SaveEditor(save_after_1c, strict_crc=True).get_equipped_persona(0))

            # Decoded export changes ONLY bytes inside joker_stock slot 1 (0x002C + 0x38 + 1*0x30 .. +0x30)
            c_base, c_exp = SaveContainer(), SaveContainer()
            c_base.unpack_raw(save_after_1c, strict_crc=True)
            c_exp.unpack_raw(copied_bytes, strict_crc=True)
            self.assertEqual(c_base.header_bytes, c_exp.header_bytes)
            s1_start = 0x002C + 0x38 + 1 * 0x30
            s1_end = s1_start + 0x30
            exp_diffs = find_byte_diff_ranges(c_base.data_bytes, c_exp.data_bytes)
            self.assertTrue(exp_diffs)
            for d in exp_diffs:
                self.assertGreaterEqual(d["offset"], s1_start)
                self.assertLessEqual(d["offset"] + d["length"], s1_end)

            # 2B: Switch away and back preserves slot 1 edit
            self.assertEqual(str(res["stock_slot1_after_switch"]), "88")
            copied_bytes_2b = base64.b64decode(res["stock_copy_b64_after_switch"])
            self.assertEqual(SaveEditor(copied_bytes_2b, strict_crc=True).get_persona_stock(0)[1]["level"], 88)

            # 2C: Canceling review produces no write
            self.assertIsNone(res["canceled_download"])


if __name__ == "__main__":
    unittest.main()
