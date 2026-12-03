"""
Lane 4 Gate Tests: Atomic replacement, per-target serialization, missing target conflict,
retry-loop baseline re-check, non-truncating recovery, game-running restore, and bad backup rejection.
"""

import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from core.atomic_writer import (
    ConcurrencyConflictError,
    PostReplacementError,
    SaveValidationError,
    atomic_restore_backup,
    atomic_write_save,
    compute_sha256,
)
from core.editor import SaveEditor
from core.session import SaveSession


class TestLane4AtomicReplacementAndRestore(unittest.TestCase):
    def setUp(self):
        self.canonical_bytes = Path("tests/fixtures/canonical_save.dat").read_bytes()
        self.canonical_sha = compute_sha256(self.canonical_bytes)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.save_path = Path(self.temp_dir.name) / "DATA01" / "DATA.DAT"
        self.save_path.parent.mkdir(parents=True, exist_ok=True)
        self.save_path.write_bytes(self.canonical_bytes)

        ed = SaveEditor(self.canonical_bytes, strict_crc=True)
        ed.set_money(555555)
        self.candidate_bytes = ed.save_to_bytes()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_missing_expected_target_is_conflict_not_recreated(self):
        self.save_path.unlink()
        with self.assertRaises(ConcurrencyConflictError):
            atomic_write_save(
                self.save_path,
                self.candidate_bytes,
                expected_baseline_sha256=self.canonical_sha,
            )
        self.assertFalse(self.save_path.exists())

    def test_changed_target_during_windows_lock_retry_aborts(self):
        real_replace = os.replace
        calls = [0]

        def lock_then_external_change(src, dst):
            if Path(dst).resolve() == self.save_path.resolve():
                calls[0] += 1
                if calls[0] == 1:
                    # Simulate Windows file lock on first attempt, while external process modifies target
                    ed_ext = SaveEditor(self.canonical_bytes, strict_crc=True)
                    ed_ext.set_money(999)
                    self.save_path.write_bytes(ed_ext.save_to_bytes())
                    raise PermissionError("Simulated Windows lock")
            return real_replace(src, dst)

        with patch("core.atomic_writer.os.replace", side_effect=lock_then_external_change):
            with self.assertRaises(ConcurrencyConflictError):
                atomic_write_save(
                    self.save_path,
                    self.candidate_bytes,
                    expected_baseline_sha256=self.canonical_sha,
                    retry_delay_s=0.001,
                )

    def test_external_replacement_during_recovery_leaves_newer_copy_intact(self):
        ed_ext = SaveEditor(self.canonical_bytes, strict_crc=True)
        ed_ext.set_money(777)
        external_bytes = ed_ext.save_to_bytes()

        real_verify = __import__("core.atomic_writer", fromlist=["verify_save_bytes"]).verify_save_bytes
        count = [0]

        def fail_post_readback(buf, strict_crc=True):
            count[0] += 1
            if count[0] >= 3:
                # Simulate external writer replacing target right as Phase 6 fails
                self.save_path.write_bytes(external_bytes)
                raise SaveValidationError("Simulated readback failure")
            return real_verify(buf, strict_crc=strict_crc)

        with patch("core.atomic_writer.verify_save_bytes", side_effect=fail_post_readback):
            with self.assertRaises(PostReplacementError) as ctx:
                atomic_write_save(
                    self.save_path,
                    self.candidate_bytes,
                    expected_baseline_sha256=self.canonical_sha,
                )
        self.assertEqual(ctx.exception.recovery_status, "aborted_external_replacement_detected")
        self.assertIsNotNone(ctx.exception.backup_path)
        self.assertEqual(self.save_path.read_bytes(), external_bytes)

    def test_newer_save_present_on_first_readback_is_preserved(self):
        newer = SaveEditor(self.canonical_bytes, strict_crc=True)
        newer.set_money(777)
        newer_bytes = newer.save_to_bytes()
        real_replace = os.replace

        def replace_then_simulate_newer_save(src, dst):
            real_replace(src, dst)
            if Path(dst) == self.save_path and ".coh_tmp_" in Path(src).name:
                self.save_path.write_bytes(newer_bytes)

        with patch("core.atomic_writer.os.replace", side_effect=replace_then_simulate_newer_save):
            with self.assertRaises(PostReplacementError) as ctx:
                atomic_write_save(
                    self.save_path,
                    self.candidate_bytes,
                    expected_baseline_sha256=self.canonical_sha,
                )
        self.assertEqual(ctx.exception.recovery_status, "aborted_external_replacement_detected")
        self.assertTrue(Path(ctx.exception.backup_path).is_file())
        self.assertEqual(self.save_path.read_bytes(), newer_bytes)

    def test_game_running_restore_and_bad_backup_fail_safely(self):
        session = SaveSession(self.canonical_bytes, file_path=str(self.save_path))
        session.commit_transaction({"header": {"money": 222222}}, mode="in_place")
        backups_dir = self.save_path.parent / "backups"
        backup_zips = list(backups_dir.glob("DATA_backup_*.zip"))
        self.assertTrue(backup_zips)
        bname = backup_zips[0].name

        # 1. Game running -> blocked
        with patch("core.session.check_running_processes", return_value=(True, False)):
            with self.assertRaises(ConcurrencyConflictError):
                session.restore_from_backup(bname)

        # 2. Bad backup (corrupt CRC inside zip) -> rejected
        bad_zip = backups_dir / "DATA_backup_bad.zip"
        corrupt = bytearray(self.canonical_bytes)
        corrupt[4] ^= 0xFF
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("DATA.DAT", bytes(corrupt))
        with patch("core.session.check_running_processes", return_value=(False, False)):
            with self.assertRaises(SaveValidationError):
                session.restore_from_backup("DATA_backup_bad.zip")

        # 3. Normal save + restore reopens with intended backup, hash, revision, integrity
        with patch("core.session.check_running_processes", return_value=(False, False)):
            res = session.restore_from_backup(bname)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["revision"], 3)
        self.assertEqual(res["sha256"], self.canonical_sha)
        self.assertTrue(res["integrity"]["ok"])
        self.assertEqual(self.save_path.read_bytes(), self.canonical_bytes)


if __name__ == "__main__":
    unittest.main()
