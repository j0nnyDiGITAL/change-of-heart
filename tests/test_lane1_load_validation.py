"""
Lane 1 Gate Tests: Valid load restoration, format validation, bounded decoding/decompression,
and HTTP handler error differentiation.
"""

import base64
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

from core.atomic_writer import (
    SaveValidationError,
    UnsupportedFormatError,
    verify_save_bytes,
)
from core.crypto import (
    MAX_DATA_DECOMPRESSED_BYTES,
    MAX_SAVE_FILE_BYTES,
    SaveContainer,
    calc_crc,
    decode_bounded_base64,
    read_bounded_file,
)
from core.session import SaveSession
import server as web_server


def _make_valid_container(header_bytes: bytes, data_bytes: bytes, compress: bool = True) -> bytes:
    c = SaveContainer()
    c.header_bytes = header_bytes
    c.data_bytes = data_bytes
    return c.pack_raw(compress=compress, encrypt=True)


class TestLane1FormatAndBounds(unittest.TestCase):
    def setUp(self):
        self.canonical_bytes = Path("tests/fixtures/canonical_save.dat").read_bytes()

    def test_checksum_valid_unknown_version_cannot_write(self):
        """A checksum-valid container with an unsupported version (e.g. 0x07 or 0x99) is rejected."""
        for bad_ver in (0x07, 0x99, 0x2D000000):
            payload = bytearray(0x30720)
            struct.pack_into("<I", payload, 0, bad_ver)
            raw = _make_valid_container(b"\x00" * 0x190, bytes(payload))

            with self.assertRaises(UnsupportedFormatError):
                verify_save_bytes(raw, strict_crc=True, require_writable_pc=True)
            with self.assertRaises(UnsupportedFormatError):
                SaveSession(raw)

    def test_checksum_valid_truncated_pc_payload_cannot_write(self):
        """A checksum-valid 0x31 payload smaller than 0x30720 cannot enter a writable session."""
        payload = bytearray(0x1000)
        struct.pack_into("<I", payload, 0, 0x31)
        raw = _make_valid_container(b"\x00" * 0x190, bytes(payload))

        with self.assertRaises(UnsupportedFormatError):
            verify_save_bytes(raw, strict_crc=True, require_writable_pc=True)
        with self.assertRaises(UnsupportedFormatError):
            SaveSession(raw)

    def test_checksum_valid_wrong_header_size_cannot_write(self):
        """A checksum-valid 0x31 save with header != 0x190 cannot enter a writable session."""
        payload = bytearray(0x30720)
        struct.pack_into("<I", payload, 0, 0x31)
        raw = _make_valid_container(b"\x00" * 0x100, bytes(payload))

        with self.assertRaises(UnsupportedFormatError):
            SaveSession(raw)

    def test_malformed_declared_lengths_rejected(self):
        """Container with mismatched declared data_size or out-of-bounds header_size_comp is rejected."""
        c = SaveContainer()
        c.unpack_raw(self.canonical_bytes, strict_crc=True)
        # Tamper data_size in metadata while keeping valid outer CRC
        from core.crypto import aes_decrypt, aes_encrypt
        packed = c.pack_raw(compress=True, encrypt=True)
        dec = bytearray(aes_decrypt(packed[0x20:], c.file_iv))
        # data_size is at offset 4..8 in decrypted block (0x24..0x28 in full file)
        struct.pack_into("<I", dec, 4, 0x1234)
        enc = aes_encrypt(bytes(dec), c.file_iv)
        tampered = bytearray(packed[:0x20] + enc)
        struct.pack_into("<I", tampered, 4, calc_crc(tampered[0x8:]))

        with self.assertRaises(SaveValidationError):
            verify_save_bytes(bytes(tampered), strict_crc=True)

    def test_decompression_bomb_rejected(self):
        """A zlib stream expanding beyond MAX_DATA_DECOMPRESSED_BYTES is rejected."""
        huge = b"\x00" * (MAX_DATA_DECOMPRESSED_BYTES + 4096)
        raw = _make_valid_container(b"\x00" * 0x190, huge, compress=True)
        with self.assertRaises(SaveValidationError):
            verify_save_bytes(raw, strict_crc=True)

    def test_bounded_file_and_base64_limits(self):
        with tempfile.TemporaryDirectory() as td:
            big_file = Path(td) / "big.dat"
            big_file.write_bytes(b"DATA" + b"\x00" * (MAX_SAVE_FILE_BYTES + 16))
            with self.assertRaises(ValueError):
                read_bounded_file(big_file)

        with self.assertRaises(ValueError):
            decode_bounded_base64("not!valid!base64!!!")

        oversized_b64 = base64.b64encode(b"A" * (MAX_SAVE_FILE_BYTES + 16)).decode("ascii")
        with self.assertRaises(ValueError):
            decode_bounded_base64(oversized_b64)


class TestLane1HTTPHandler(unittest.TestCase):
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

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": self.base_url,
                "Host": f"127.0.0.1:{self.port}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_valid_path_and_upload_create_separate_sessions(self):
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            copy_path = Path(td) / "DATA.DAT"
            copy_path.write_bytes(canonical)

            code1, r1 = self._post("/api/load", {"path": str(copy_path)})
            self.assertEqual(code1, 200, r1)
            self.assertIn("session_id", r1)
            self.assertIn("token", r1)

            b64 = base64.b64encode(canonical).decode("ascii")
            code2, r2 = self._post("/api/load-upload", {"data": b64, "filename": "UPLOADED.DAT"})
            self.assertEqual(code2, 200, r2)
            self.assertIn("session_id", r2)
            self.assertIn("token", r2)
            self.assertNotEqual(r1["session_id"], r2["session_id"])
            self.assertNotEqual(r1["token"], r2["token"])

    def test_unsupported_format_distinguished_from_corrupt_and_internal_error(self):
        payload = bytearray(0x30720)
        struct.pack_into("<I", payload, 0, 0x07)  # e.g. SYSTEM.DAT version
        raw = _make_valid_container(b"\x00" * 0x190, bytes(payload))

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "SYSTEM.DAT"
            p.write_bytes(raw)
            code, resp = self._post("/api/load", {"path": str(p)})
            self.assertEqual(code, 400)
            self.assertTrue(resp.get("unsupported_format"))
            self.assertFalse(resp.get("corrupt"))

        # Corrupt save -> corrupt: True
        corrupt = bytearray(Path("tests/fixtures/canonical_save.dat").read_bytes())
        corrupt[4] ^= 0xFF
        b64_corrupt = base64.b64encode(bytes(corrupt)).decode("ascii")
        code_c, resp_c = self._post("/api/load-upload", {"data": b64_corrupt, "filename": "BAD.DAT"})
        self.assertEqual(code_c, 400)
        self.assertTrue(resp_c.get("corrupt"))

        # Internal failure -> 500 internal_error, NOT corrupt
        canonical = Path("tests/fixtures/canonical_save.dat").read_bytes()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "DATA.DAT"
            p.write_bytes(canonical)
            with patch.object(web_server.SESSION_MANAGER, "create_session", side_effect=RuntimeError("boom")):
                code_i, resp_i = self._post("/api/load", {"path": str(p)})
                self.assertEqual(code_i, 500)
                self.assertTrue(resp_i.get("internal_error"))
                self.assertNotIn("corrupt", resp_i)


if __name__ == "__main__":
    unittest.main()
