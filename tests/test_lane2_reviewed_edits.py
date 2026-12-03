"""
Lane 2 Gate Tests: Explicit typed edits, omitted-field preservation, zero survival,
per-operation byte allowlists, Save a Copy default vs In-Place, and review binding.
"""

import base64
import json
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path

from core.atomic_writer import SaveValidationError, compute_sha256
from core.binary_oracle import find_byte_diff_ranges
from core.crypto import SaveContainer
from core.editor import SaveEditor
from core.session import SaveSession
import server as web_server


class TestLane2TypedEditsAndAllowlists(unittest.TestCase):
    def setUp(self):
        self.canonical_bytes = Path("tests/fixtures/canonical_save.dat").read_bytes()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.save_path = Path(self.temp_dir.name) / "DATA01" / "DATA.DAT"
        self.save_path.parent.mkdir(parents=True, exist_ok=True)
        self.save_path.write_bytes(self.canonical_bytes)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_one_money_edit_changes_only_money_offset(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        session.stage_field_change("header", "money", 777777, old_val=session.editor.get_money())
        prep = session.prepare_staged_transaction()
        self.assertEqual(len(prep["staged_changes"]), 1)
        self.assertEqual(prep["staged_changes"][0]["new_value"], 777777)

        session.confirm_staged_transaction(prep["stage_token"], patch_digest=prep["patch_digest"])
        res = session.commit_transaction(stage_token=prep["stage_token"], mode="in_place")
        self.assertEqual(res["status"], "success")

        c1, c2 = SaveContainer(), SaveContainer()
        c1.unpack_raw(self.canonical_bytes, strict_crc=True)
        c2.unpack_raw(self.save_path.read_bytes(), strict_crc=True)
        self.assertEqual(c1.header_bytes, c2.header_bytes)
        diffs = find_byte_diff_ranges(c1.data_bytes, c2.data_bytes)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["offset"], 0x035C0)
        self.assertLessEqual(diffs[0]["length"], 4)

    def test_zero_survives_money_and_hp_sp(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        session.stage_field_change("header", "money", 0)
        session.stage_field_change("party", "slot_0", {"slot": 0, "hp": 0, "sp": 0})
        prep = session.prepare_staged_transaction()
        session.confirm_staged_transaction(prep["stage_token"], patch_digest=prep["patch_digest"])
        session.commit_transaction(stage_token=prep["stage_token"], mode="in_place")

        reloaded = SaveEditor(self.save_path.read_bytes(), strict_crc=True)
        self.assertEqual(reloaded.get_money(), 0)
        joker = reloaded.get_party_stats()[0]
        self.assertEqual(joker["hp"], 0)
        self.assertEqual(joker["sp"], 0)

    def test_staging_knowledge_alone_preserves_other_four_stats(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        before_stats = session.editor.get_social_stats()
        session.stage_field_change("social_stats", "Knowledge", 5)
        prep = session.prepare_staged_transaction()
        session.confirm_staged_transaction(prep["stage_token"], patch_digest=prep["patch_digest"])
        session.commit_transaction(stage_token=prep["stage_token"], mode="in_place")

        after_stats = SaveEditor(self.save_path.read_bytes(), strict_crc=True).get_social_stats()
        self.assertEqual(after_stats["Knowledge"]["rank"], 5)
        for other in ("Charm", "Proficiency", "Kindness", "Guts"):
            self.assertEqual(after_stats[other], before_stats[other], f"{other} was clobbered!")

    def test_named_teammate_stat_and_omitted_skills_preserved(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        before_p = session.editor.get_equipped_persona(0)
        session.stage_field_change("party", "slot_0", {
            "slot": 0,
            "persona": {"stats": {"st": 88}},
        })
        prep = session.prepare_staged_transaction()
        session.confirm_staged_transaction(prep["stage_token"], patch_digest=prep["patch_digest"])
        session.commit_transaction(stage_token=prep["stage_token"], mode="in_place")

        after_p = SaveEditor(self.save_path.read_bytes(), strict_crc=True).get_equipped_persona(0)
        self.assertEqual(after_p["stats"]["st"], 88)
        for k in ("ma", "en", "ag", "lu"):
            self.assertEqual(after_p["stats"][k], before_p["stats"][k])
        self.assertEqual(after_p["skills"], before_p["skills"])
        self.assertEqual(after_p["persona_id"], before_p["persona_id"])
        self.assertEqual(after_p["trait_id"], before_p["trait_id"])

    def test_one_invalid_field_in_batch_aborts_whole_batch(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        orig_sha = compute_sha256(self.save_path.read_bytes())
        session.stage_field_change("header", "money", 500000)
        # Fool is not romanceable -> must abort whole batch
        session.stage_field_change("confidants", "Fool", {"rank": 10, "romance": True})
        with self.assertRaises(SaveValidationError):
            session.prepare_staged_transaction()
        self.assertEqual(compute_sha256(self.save_path.read_bytes()), orig_sha)
        self.assertEqual(session.revision, 1)

    def test_frozen_outfit_rejected_server_side(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        session.stage_field_change("inventory", "0xA002", True)
        with self.assertRaises(SaveValidationError):
            session.prepare_staged_transaction()


class TestLane2HTTPWorkflow(unittest.TestCase):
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

    def _post(self, path: str, payload: dict, token: str = None) -> tuple[int, dict]:
        headers = {
            "Content-Type": "application/json",
            "Origin": self.base_url,
            "Host": f"127.0.0.1:{self.port}",
        }
        if token:
            headers["X-Session-Token"] = token
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_http_save_a_copy_default_no_edits_and_reviewed_flow(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "DATA01" / "DATA.DAT"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(canonical)

            code, loaded = self._post("/api/load", {"path": str(p)})
            self.assertEqual(code, 200)
            tok = loaded["token"]

            # 1. Direct unreviewed snapshot save must be rejected
            c_direct, r_direct = self._post("/api/save", {"header": {"money": 999}}, token=tok)
            self.assertEqual(c_direct, 400, r_direct)

            # 2. Empty in-place save -> no_change, no revision bump, byte-identical
            c_noop, r_noop = self._post("/api/save", {"mode": "in_place"}, token=tok)
            self.assertEqual(c_noop, 200)
            self.assertEqual(r_noop["status"], "no_change")
            self.assertEqual(r_noop["revision"], 1)
            self.assertEqual(p.read_bytes(), canonical)

            # 3. Empty Save a Copy (default) -> returns exact original bytes
            c_copy_noop, r_copy_noop = self._post("/api/save", {}, token=tok)
            self.assertEqual(c_copy_noop, 200)
            self.assertEqual(base64.b64decode(r_copy_noop["download_data"]), canonical)

            # 4. Stage -> prepare -> edit again invalidates -> re-prepare -> confirm -> Save a Copy (default)
            self._post("/api/stage", {"action": "stage", "category": "header", "key": "money", "value": 12345}, token=tok)
            _, prep1 = self._post("/api/stage", {"action": "prepare"}, token=tok)
            self._post("/api/stage", {"action": "confirm", "stage_token": prep1["stage_token"], "patch_digest": prep1["patch_digest"]}, token=tok)
            # Editing again invalidates old review
            self._post("/api/stage", {"action": "stage", "category": "header", "key": "money", "value": 54321}, token=tok)
            c_stale, _ = self._post("/api/save", {"stage_token": prep1["stage_token"], "mode": "copy"}, token=tok)
            self.assertEqual(c_stale, 400)

            # Re-prepare and confirm
            _, prep2 = self._post("/api/stage", {"action": "prepare"}, token=tok)
            self._post("/api/stage", {"action": "confirm", "stage_token": prep2["stage_token"], "patch_digest": prep2["patch_digest"]}, token=tok)

            # Cross-session commit must fail
            _, loaded2 = self._post("/api/load", {"path": str(p)})
            c_cross, _ = self._post("/api/save", {"stage_token": prep2["stage_token"]}, token=loaded2["token"])
            self.assertEqual(c_cross, 400)

            # Save a Copy (default) leaves disk file untouched
            c_copy, r_copy = self._post("/api/save", {"stage_token": prep2["stage_token"]}, token=tok)
            self.assertEqual(c_copy, 200, r_copy)
            self.assertEqual(r_copy["mode"], "copy")
            self.assertEqual(p.read_bytes(), canonical)
            copied_ed = SaveEditor(base64.b64decode(r_copy["download_data"]), strict_crc=True)
            self.assertEqual(copied_ed.get_money(), 54321)

            # Replay same stage_token must fail
            c_replay, _ = self._post("/api/save", {"stage_token": prep2["stage_token"]}, token=tok)
            self.assertEqual(c_replay, 400)


if __name__ == "__main__":
    unittest.main()
