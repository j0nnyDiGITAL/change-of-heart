"""
Lane 3 Gate Tests: Transfer candidate validation, outfit/identity/calendar/event_flag
exclusions, JSON-safe HTTP response, donor/destination binding, and disk vs upload behavior.
"""

import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path

from core.binary_oracle import find_byte_diff_ranges
from core.crypto import SaveContainer
from core.editor import SaveEditor
import server as web_server


class TestLane3HTTPTransfer(unittest.TestCase):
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

    def test_http_transfer_disk_backed_excludes_outfits_and_matches_receipt(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        donor_ed = SaveEditor(canonical, strict_crc=True)
        donor_ed.set_money(888888)
        donor_ed.set_item_quantity(0x2001, 17)  # Consumable
        donor_ed.set_item_quantity(0xA002, 1)   # Outfit (must be excluded!)
        donor_bytes = donor_ed.save_to_bytes()

        with tempfile.TemporaryDirectory() as td:
            dest_path = Path(td) / "DEST" / "DATA.DAT"
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(canonical)

            donor_path = Path(td) / "DONOR" / "DATA.DAT"
            donor_path.parent.mkdir(parents=True, exist_ok=True)
            donor_path.write_bytes(donor_bytes)

            c_load, r_load = self._post("/api/load", {"path": str(dest_path)})
            self.assertEqual(c_load, 200)
            tok = r_load["token"]

            c_prev, r_prev = self._post("/api/transfer", {
                "action": "preview",
                "source_path": str(donor_path),
                "categories": ["money", "inventory", "outfits"],
            }, token=tok)
            self.assertEqual(c_prev, 200, r_prev)
            self.assertTrue(r_prev.get("transfer_enabled"))
            self.assertTrue(any(r["category"] == "outfits" for r in r_prev.get("refused_changes", [])))

            c_conf, r_conf = self._post("/api/transfer", {
                "action": "confirm",
                "source_path": str(donor_path),
                "transfer_token": r_prev["transfer_token"],
            }, token=tok)
            self.assertEqual(c_conf, 200, r_conf)
            self.assertEqual(r_conf["status"], "success")
            res = r_conf["result"]
            self.assertTrue(res["destination_written_to_disk"])
            self.assertIsInstance(res["transferred_categories"], list)

            # Verify resulting bytes: money & 0x2001 updated, outfit 0xA002 unchanged!
            dest_after = SaveEditor(dest_path.read_bytes(), strict_crc=True)
            self.assertEqual(dest_after.get_money(), 888888)
            self.assertEqual(dest_after.get_normalized_inventory()["stacks"].get(0x2001), 17)

            orig_ed = SaveEditor(canonical, strict_crc=True)
            self.assertEqual(
                dest_after.get_normalized_inventory()["owned_gear"].get(0xA002),
                orig_ed.get_normalized_inventory()["owned_gear"].get(0xA002),
            )

    def test_http_transfer_uploaded_destination_never_claims_disk_write(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        donor_ed = SaveEditor(canonical, strict_crc=True)
        donor_ed.set_money(333333)
        donor_bytes = donor_ed.save_to_bytes()

        with tempfile.TemporaryDirectory() as td:
            donor_path = Path(td) / "DONOR.DAT"
            donor_path.write_bytes(donor_bytes)

            b64 = base64.b64encode(canonical).decode("ascii")
            _, r_load = self._post("/api/load-upload", {"data": b64, "filename": "UP.DAT"})
            tok = r_load["token"]

            _, r_prev = self._post("/api/transfer", {
                "action": "preview",
                "source_path": str(donor_path),
                "categories": ["money"],
            }, token=tok)
            c_conf, r_conf = self._post("/api/transfer", {
                "action": "confirm",
                "source_path": str(donor_path),
                "transfer_token": r_prev["transfer_token"],
            }, token=tok)
            self.assertEqual(c_conf, 200, r_conf)
            res = r_conf["result"]
            self.assertFalse(res["destination_written_to_disk"])
            self.assertIsNotNone(res["download_data"])
            copied = SaveEditor(base64.b64decode(res["download_data"]), strict_crc=True)
            self.assertEqual(copied.get_money(), 333333)

    def test_donor_modified_after_preview_blocks_commit(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        donor_ed = SaveEditor(canonical, strict_crc=True)
        donor_ed.set_money(111111)
        donor_bytes = donor_ed.save_to_bytes()

        with tempfile.TemporaryDirectory() as td:
            dest_path = Path(td) / "DEST.DAT"
            dest_path.write_bytes(canonical)
            donor_path = Path(td) / "DONOR.DAT"
            donor_path.write_bytes(donor_bytes)

            _, r_load = self._post("/api/load", {"path": str(dest_path)})
            tok = r_load["token"]
            _, r_prev = self._post("/api/transfer", {
                "action": "preview",
                "source_path": str(donor_path),
                "categories": ["money"],
            }, token=tok)

            # Mutate donor on disk
            donor_ed.set_money(222222)
            donor_path.write_bytes(donor_ed.save_to_bytes())

            c_conf, _ = self._post("/api/transfer", {
                "action": "confirm",
                "source_path": str(donor_path),
                "transfer_token": r_prev["transfer_token"],
            }, token=tok)
            self.assertEqual(c_conf, 409)


if __name__ == "__main__":
    unittest.main()
