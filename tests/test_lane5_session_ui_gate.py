"""
Lane 5 Gate Tests: Session-scoped inspector/backups, revocation & expiry, /game removal,
and full end-to-end HTTP workflow (load both ways -> no edits -> narrow edit -> review ->
Save a Copy -> reopen -> Save in Place -> restore -> compare -> transfer).
"""

import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path

from core.editor import SaveEditor
from core.session import SessionManager
import server as web_server


class TestLane5SessionAndE2E(unittest.TestCase):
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

    def _req(self, method: str, path: str, payload: dict = None, token: str = None) -> tuple[int, bytes]:
        headers = {
            "Origin": self.base_url,
            "Host": f"127.0.0.1:{self.port}",
        }
        if token:
            headers["X-Session-Token"] = token
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_game_prototype_not_served_but_files_intact(self):
        c1, _ = self._req("GET", "/game")
        c2, _ = self._req("GET", "/game/")
        self.assertEqual(c1, 404)
        self.assertEqual(c2, 404)
        self.assertTrue(Path("p5r-game-client/index.html").is_file())

    def test_inspect_and_backups_scoped_to_authenticated_session(self):
        c_insp, _ = self._req("GET", "/api/inspect")
        c_bk, _ = self._req("GET", "/api/backups")
        self.assertEqual(c_insp, 401)
        self.assertEqual(c_bk, 401)

        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "SLOT1" / "DATA.DAT"
            p2 = Path(td) / "SLOT2" / "DATA.DAT"
            p1.parent.mkdir(parents=True, exist_ok=True)
            p2.parent.mkdir(parents=True, exist_ok=True)
            p1.write_bytes(canonical)
            p2.write_bytes(canonical)

            _, b1 = self._req("POST", "/api/load", {"path": str(p1)})
            tok1 = json.loads(b1)["token"]

            # Tab 1 does an in-place edit so SLOT1 gets a backup
            self._req("POST", "/api/stage", {"action": "stage", "category": "header", "key": "money", "value": 111}, token=tok1)
            _, pr = self._req("POST", "/api/stage", {"action": "prepare"}, token=tok1)
            pr_d = json.loads(pr)
            self._req("POST", "/api/stage", {"action": "confirm", "stage_token": pr_d["stage_token"], "patch_digest": pr_d["patch_digest"]}, token=tok1)
            self._req("POST", "/api/save", {"stage_token": pr_d["stage_token"], "mode": "in_place"}, token=tok1)

            # Tab 2 loads SLOT2 (has 0 backups)
            _, b2 = self._req("POST", "/api/load", {"path": str(p2)})
            tok2 = json.loads(b2)["token"]

            # Tab 1 still sees SLOT1's backup and SLOT1's path in inspect
            _, bk1_raw = self._req("GET", "/api/backups", token=tok1)
            _, bk2_raw = self._req("GET", "/api/backups", token=tok2)
            self.assertGreaterEqual(len(json.loads(bk1_raw)["backups"]), 1)
            self.assertEqual(len(json.loads(bk2_raw)["backups"]), 0)

            _, i1_raw = self._req("GET", "/api/inspect", token=tok1)
            self.assertIn("SLOT1", json.loads(i1_raw)["file_path"])

            # Revoke tok1 -> subsequent calls fail with 401
            c_rev, _ = self._req("POST", "/api/session/revoke", {}, token=tok1)
            self.assertEqual(c_rev, 200)
            c_after, _ = self._req("GET", "/api/backups", token=tok1)
            self.assertEqual(c_after, 401)

    def test_session_ttl_expiry(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        sm = SessionManager(ttl_seconds=0.05)
        s = sm.create_session(canonical)
        self.assertIsNotNone(sm.get_session_by_token(s.capability_token))
        time.sleep(0.08)
        self.assertIsNone(sm.get_session_by_token(s.capability_token))

    def test_end_to_end_http_workflow_on_temp_fixture(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "SLOT1" / "DATA.DAT"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(canonical)

            donor_ed = SaveEditor(canonical, strict_crc=True)
            donor_ed.set_money(777777)
            donor_p = Path(td) / "DONOR" / "DATA.DAT"
            donor_p.parent.mkdir(parents=True, exist_ok=True)
            donor_p.write_bytes(donor_ed.save_to_bytes())

            # Load both ways
            c_path, r_path = self._req("POST", "/api/load", {"path": str(p)})
            self.assertEqual(c_path, 200)
            tok = json.loads(r_path)["token"]

            c_up, r_up = self._req("POST", "/api/load-upload", {"data": base64.b64encode(canonical).decode("ascii"), "filename": "UP.DAT"})
            self.assertEqual(c_up, 200)
            self.assertNotEqual(json.loads(r_up)["session_id"], json.loads(r_path)["session_id"])

            # No edits -> Save in place returns no_change
            c_noop, r_noop = self._req("POST", "/api/save", {"mode": "in_place"}, token=tok)
            self.assertEqual(c_noop, 200)
            self.assertEqual(json.loads(r_noop)["status"], "no_change")
            self.assertEqual(p.read_bytes(), canonical)

            # One narrow edit -> review -> Save a Copy (default)
            self._req("POST", "/api/stage", {"action": "stage", "category": "header", "key": "money", "value": 424242}, token=tok)
            _, pr = self._req("POST", "/api/stage", {"action": "prepare"}, token=tok)
            prd = json.loads(pr)
            self._req("POST", "/api/stage", {"action": "confirm", "stage_token": prd["stage_token"], "patch_digest": prd["patch_digest"]}, token=tok)
            c_cp, r_cp = self._req("POST", "/api/save", {"stage_token": prd["stage_token"]}, token=tok)
            self.assertEqual(c_cp, 200)
            cpd = json.loads(r_cp)
            self.assertEqual(cpd["mode"], "copy")
            self.assertEqual(p.read_bytes(), canonical)
            self.assertEqual(SaveEditor(base64.b64decode(cpd["download_data"]), strict_crc=True).get_money(), 424242)

            # Reopen -> narrow edit -> explicitly Save in Place -> restore
            _, r_re = self._req("POST", "/api/load", {"path": str(p)})
            tok2 = json.loads(r_re)["token"]
            self._req("POST", "/api/stage", {"action": "stage", "category": "header", "key": "money", "value": 987654}, token=tok2)
            _, pr2 = self._req("POST", "/api/stage", {"action": "prepare"}, token=tok2)
            pr2d = json.loads(pr2)
            self._req("POST", "/api/stage", {"action": "confirm", "stage_token": pr2d["stage_token"], "patch_digest": pr2d["patch_digest"]}, token=tok2)
            c_inp, r_inp = self._req("POST", "/api/save", {"stage_token": pr2d["stage_token"], "mode": "in_place"}, token=tok2)
            self.assertEqual(c_inp, 200)
            inpd = json.loads(r_inp)
            self.assertEqual(inpd["mode"], "in_place")
            self.assertEqual(SaveEditor(p.read_bytes(), strict_crc=True).get_money(), 987654)

            # Restore
            _, bks = self._req("GET", "/api/backups", token=tok2)
            bname = json.loads(bks)["backups"][0]
            c_res, r_res = self._req("POST", "/api/restore", {"backup_name": bname}, token=tok2)
            self.assertEqual(c_res, 200, r_res)
            self.assertEqual(p.read_bytes(), canonical)

            # Compare & Transfer
            c_cmp, r_cmp = self._req("POST", "/api/compare", {"target_path": str(donor_p)}, token=tok2)
            self.assertEqual(c_cmp, 200)
            self.assertEqual(json.loads(r_cmp)["metadata_diff"]["money"]["b"], 777777)

            _, t_prev = self._req("POST", "/api/transfer", {"action": "preview", "source_path": str(donor_p), "categories": ["money"]}, token=tok2)
            tpd = json.loads(t_prev)
            c_tc, r_tc = self._req("POST", "/api/transfer", {"action": "confirm", "source_path": str(donor_p), "transfer_token": tpd["transfer_token"]}, token=tok2)
            self.assertEqual(c_tc, 200, r_tc)
            self.assertEqual(SaveEditor(p.read_bytes(), strict_crc=True).get_money(), 777777)


if __name__ == "__main__":
    unittest.main()
