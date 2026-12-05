"""
Transactional Save Session Manager for Persona 5 Royal Save Studio.

Replaces unsafe global mutable state with isolated, capability-secured sessions:
1. Each loaded save receives a unique session_id and process-local capability_token.
2. Immutable baseline bytes and baseline SHA-256 protect against race conditions and external overwrites.
3. Revision counter increments only on successful verified disk commit.
4. Two-phase candidate application: all edits are staged and validated against a disposable
   SaveEditor clone. The active session editor is updated ONLY after physical verification succeeds.
5. Concurrency protection: detects external modifications and prevents last-write-wins collisions (HTTP 409).
"""

import base64
import copy
import hashlib
import os
import json
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .atomic_writer import (
    ConcurrencyConflictError,
    PostReplacementError,
    PreReplacementError,
    SaveValidationError,
    UnsupportedFormatError,
    atomic_restore_backup,
    atomic_write_save,
    compute_sha256,
    verify_save_bytes,
)
from .crypto import MAX_SAVE_FILE_BYTES, read_bounded_file
from .editor import CONFIDANT_ARCANA_MAP, ROMANCEABLE_CONFIDANTS, SaveEditor
from .environment import check_running_processes, create_memory_backup_zip
from .binary_oracle import verify_operation_byte_diffs


def _as_strict_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise SaveValidationError(f"{field_name}: expected integer, got {type(val).__name__}")
    return val


class AuthoritativeTransaction:
    """Represents a validated, reviewed, and confirmed stage transaction."""

    def __init__(
        self,
        stage_token: str,
        session_id: str,
        baseline_revision: int,
        baseline_sha256: str,
        patch_set: Dict[str, Any],
        patch_digest: str,
        summary: List[Dict[str, Any]],
        candidate_bytes: bytes = b"",
        candidate_sha256: str = "",
        operations: Optional[List[str]] = None,
    ):
        self.stage_token: str = stage_token
        self.session_id: str = session_id
        self.baseline_revision: int = baseline_revision
        self.baseline_sha256: str = baseline_sha256
        self.patch_set: Dict[str, Any] = patch_set
        self.patch_digest: str = patch_digest
        self.summary: List[Dict[str, Any]] = summary
        self.candidate_bytes: bytes = candidate_bytes
        self.candidate_sha256: str = candidate_sha256
        self.operations: List[str] = operations or []
        self.confirmed: bool = False
        self.confirmed_at: Optional[float] = None
        self.committed: bool = False
        self.committed_at: Optional[float] = None
        self.created_at: float = time.time()


class SaveSession:
    """Encapsulates a single active save editing session with transactional guarantees."""

    def __init__(
        self,
        raw_bytes: bytes,
        file_path: Optional[str] = None,
        is_uploaded: bool = False,
        read_only_diagnostics: bool = False,
    ):
        self.session_id: str = secrets.token_hex(16)
        self.capability_token: str = secrets.token_hex(24)
        self.file_path: Optional[str] = file_path
        self.is_uploaded: bool = is_uploaded

        # Immutable baseline
        self.baseline_bytes: bytes = bytes(raw_bytes)
        self.baseline_sha256: str = compute_sha256(self.baseline_bytes)
        self.is_read_only: bool = False
        self.diagnostic_error: Optional[str] = None

        # Strict validation of source bytes before establishing writable session
        try:
            verify_save_bytes(self.baseline_bytes, strict_crc=True, require_writable_pc=True)
            self.editor: SaveEditor = SaveEditor(self.baseline_bytes, strict_crc=True)
        except UnsupportedFormatError as ufe:
            if not read_only_diagnostics:
                raise
            self.is_read_only = True
            self.diagnostic_error = str(ufe)
            self.editor = SaveEditor(self.baseline_bytes, strict_crc=False)
        except Exception as e:
            if not read_only_diagnostics:
                raise SaveValidationError(
                    f"Cannot create writable session: source save corrupted or invalid ({e})"
                ) from e
            self.is_read_only = True
            self.diagnostic_error = str(e)
            self.editor = SaveEditor(self.baseline_bytes, strict_crc=False)

        # Revision and state tracking
        self.revision: int = 1
        self.staged_changes: Dict[str, Any] = {}
        self.current_transaction: Optional[AuthoritativeTransaction] = None
        self.pending_transfer: Optional[Dict[str, Any]] = None
        self.created_at: float = time.time()
        self.last_saved_at: Optional[float] = None
        self.last_saved_sha256: Optional[str] = None

        self.lock = threading.RLock()
        self.committed_stage_tokens: set = set()

    def _check_writable(self):
        if self.is_read_only:
            raise SaveValidationError(
                f"Cannot mutate save: session is in read-only diagnostic mode ({self.diagnostic_error})."
            )

    def stage_field_change(self, category: str, key: str, new_val: Any, old_val: Any = None):
        """Stage a single typed modification in the pending change ledger."""
        self._check_writable()
        with self.lock:
            # Modifying staged changes invalidates any previously confirmed transaction
            if self.current_transaction and self.current_transaction.confirmed:
                self.current_transaction = None

            if category not in self.staged_changes:
                self.staged_changes[category] = {}
            self.staged_changes[category][key] = {
                "new": new_val,
                "old": old_val,
                "timestamp": time.time(),
            }

    def clear_staged_changes(self):
        """Discard all pending staged changes without touching baseline."""
        with self.lock:
            self.staged_changes.clear()
            self.current_transaction = None

    def get_staged_summary(self) -> List[Dict[str, Any]]:
        """Return a structured list of pending staged changes for Before/After review."""
        with self.lock:
            summary = []
            for cat in sorted(self.staged_changes.keys()):
                items = self.staged_changes[cat]
                for key in sorted(items.keys()):
                    val = items[key]
                    summary.append({
                        "category": cat,
                        "field": key,
                        "old_value": val.get("old"),
                        "new_value": val.get("new"),
                        "timestamp": val.get("timestamp"),
                    })
            return summary

    def build_staged_patch_set(self) -> Dict[str, Any]:
        """Convert staged field changes into a structured patch dictionary."""
        patch: Dict[str, Any] = {}
        with self.lock:
            for cat, items in self.staged_changes.items():
                if cat == "header":
                    patch["header"] = {k: v.get("new") for k, v in items.items()}
                elif cat == "social_stats":
                    patch["social_stats"] = {k: v.get("new") for k, v in items.items()}
                elif cat == "confidants":
                    patch["confidants"] = {k: v.get("new") for k, v in items.items()}
                elif cat == "inventory":
                    norm = patch.setdefault("inventory_normalized", {"stacks": {}, "owned_gear": {}})
                    for k, entry in items.items():
                        val = entry.get("new")
                        if k in ("stacks", "owned_gear") and isinstance(val, dict):
                            norm[k].update(val)
                        else:
                            try:
                                iid = int(str(k), 0)
                            except ValueError as e:
                                raise SaveValidationError(f"inventory.{k}: invalid item id") from e
                            if (iid & 0xF000) in (0x1000, 0x7000, 0xA000):
                                norm["owned_gear"][str(iid)] = bool(val)
                            else:
                                norm["stacks"][str(iid)] = val
                elif cat == "compendium":
                    for k, entry in items.items():
                        if k in ("unlock_compendium", "unlock_all"):
                            if entry.get("new"):
                                patch["unlock_compendium"] = True
                        else:
                            patch.setdefault("compendium", {})[k] = entry.get("new")
                elif cat == "party":
                    party_list = []
                    for k, entry in items.items():
                        val = entry.get("new")
                        if isinstance(val, dict):
                            m = dict(val)
                            if "slot" not in m:
                                m["slot"] = int(str(k).replace("slot_", ""))
                            party_list.append(m)
                    patch["party"] = party_list
                elif cat == "joker_stock":
                    stock_list = []
                    for k, entry in items.items():
                        val = entry.get("new")
                        if isinstance(val, dict):
                            s = dict(val)
                            if "slot" not in s:
                                s["slot"] = int(str(k).replace("slot_", ""))
                            stock_list.append(s)
                    patch["joker_stock"] = stock_list
                else:
                    raise SaveValidationError(f"Unknown staged category: {cat}")
        return patch

    def prepare_staged_transaction(self) -> Dict[str, Any]:
        """
        Creates or updates an authoritative transaction from currently staged changes.
        Builds and validates the candidate against the current baseline, returning
        stage_token, deterministic patch_digest, revision, and actual before/after receipt.
        """
        self._check_writable()
        with self.lock:
            patch_set = self.build_staged_patch_set()
            _, candidate_bytes, ops, actual_receipt = self.build_candidate(patch_set, strict_verification=True)
            patch_bytes = json.dumps(patch_set, sort_keys=True, ensure_ascii=True).encode("utf-8")
            patch_digest = hashlib.sha256(patch_bytes).hexdigest()
            candidate_sha256 = compute_sha256(candidate_bytes)
            stage_token = secrets.token_hex(16)

            self.current_transaction = AuthoritativeTransaction(
                stage_token=stage_token,
                session_id=self.session_id,
                baseline_revision=self.revision,
                baseline_sha256=self.baseline_sha256,
                patch_set=patch_set,
                patch_digest=patch_digest,
                summary=actual_receipt,
                candidate_bytes=candidate_bytes,
                candidate_sha256=candidate_sha256,
                operations=sorted(ops),
            )

            return {
                "stage_token": stage_token,
                "patch_digest": patch_digest,
                "candidate_sha256": candidate_sha256,
                "revision": self.revision,
                "staged_changes": actual_receipt,
            }

    def build_candidate(
        self,
        patch_set: Dict[str, Any],
        strict_verification: bool = True,
    ) -> Tuple[SaveEditor, bytes, set, List[Dict[str, Any]]]:
        """
        Validate edits, apply to a disposable SaveEditor clone, pack, verify
        per-operation byte allowlists, and compute the actual before/after receipt.
        """
        candidate_editor = SaveEditor(self.baseline_bytes, strict_crc=strict_verification)
        ops = self.apply_modifications_to_editor(candidate_editor, patch_set)
        if not ops:
            return candidate_editor, self.baseline_bytes, ops, []

        candidate_bytes = candidate_editor.save_to_bytes()
        if strict_verification:
            verify_save_bytes(candidate_bytes, strict_crc=True, require_writable_pc=True)
            try:
                verify_operation_byte_diffs(self.baseline_bytes, candidate_bytes, ops)
            except ValueError as e:
                raise SaveValidationError(f"Candidate byte verification failed: {e}") from e

        receipt = self._compute_actual_receipt(self.editor, candidate_editor, patch_set)
        return candidate_editor, candidate_bytes, ops, receipt

    def _compute_actual_receipt(
        self,
        before_ed: SaveEditor,
        after_ed: SaveEditor,
        patch_set: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Compute actual before/after values from baseline vs candidate editors."""
        receipt: List[Dict[str, Any]] = []
        hdr = patch_set.get("header") or {}
        if "money" in hdr:
            receipt.append({
                "category": "header",
                "field": "money",
                "old_value": before_ed.get_money(),
                "new_value": after_ed.get_money(),
            })
        for nf, attr in (("fname", "fname"), ("lname", "lname")):
            if nf in hdr:
                receipt.append({
                    "category": "header",
                    "field": nf,
                    "old_value": getattr(before_ed.parser.header, attr),
                    "new_value": getattr(after_ed.parser.header, attr),
                })
        if "group_name" in hdr:
            receipt.append({
                "category": "header",
                "field": "group_name",
                "old_value": before_ed.parser.player_names.group_name_utf8,
                "new_value": after_ed.parser.player_names.group_name_utf8,
            })

        soc = patch_set.get("social_stats") or {}
        if soc:
            b_soc = before_ed.get_social_stats()
            a_soc = after_ed.get_social_stats()
            for k in sorted(soc.keys()):
                receipt.append({
                    "category": "social_stats",
                    "field": k,
                    "old_value": b_soc.get(k, {}).get("rank"),
                    "new_value": a_soc.get(k, {}).get("rank"),
                })

        conf = patch_set.get("confidants") or {}
        if conf:
            b_conf = before_ed.get_confidant_ranks()
            a_conf = after_ed.get_confidant_ranks()
            for k in sorted(conf.keys()):
                receipt.append({
                    "category": "confidants",
                    "field": k,
                    "old_value": b_conf.get(k),
                    "new_value": a_conf.get(k),
                })

        party = patch_set.get("party") or []
        if party:
            b_party = {m["slot"]: m for m in before_ed.get_party_stats()}
            a_party = {m["slot"]: m for m in after_ed.get_party_stats()}
            items = party.values() if isinstance(party, dict) else party
            for m in items:
                s = m.get("slot")
                if s is not None:
                    receipt.append({
                        "category": "party",
                        "field": f"slot_{s}",
                        "old_value": b_party.get(s),
                        "new_value": a_party.get(s),
                    })

        joker_stock = patch_set.get("joker_stock") or []
        if joker_stock:
            b_stock = before_ed.get_persona_stock(0)
            a_stock = after_ed.get_persona_stock(0)
            items = joker_stock.values() if isinstance(joker_stock, dict) else joker_stock
            for entry in items:
                s = entry.get("slot") if isinstance(entry, dict) else None
                if s is not None and 0 <= int(s) < 12:
                    si = int(s)
                    receipt.append({
                        "category": "joker_stock",
                        "field": f"slot_{si}",
                        "old_value": b_stock[si] if si < len(b_stock) else None,
                        "new_value": a_stock[si] if si < len(a_stock) else None,
                    })

        norm = patch_set.get("inventory_normalized") or {}
        if norm:
            b_inv = before_ed.get_normalized_inventory()
            a_inv = after_ed.get_normalized_inventory()
            for iid_raw in sorted((norm.get("stacks") or {}).keys(), key=lambda x: int(x)):
                iid = int(iid_raw)
                receipt.append({
                    "category": "inventory",
                    "field": f"0x{iid:04X}",
                    "old_value": b_inv.get("stacks", {}).get(iid, 0),
                    "new_value": a_inv.get("stacks", {}).get(iid, 0),
                })
            for iid_raw in sorted((norm.get("owned_gear") or {}).keys(), key=lambda x: int(x)):
                iid = int(iid_raw)
                receipt.append({
                    "category": "inventory",
                    "field": f"0x{iid:04X}",
                    "old_value": bool(b_inv.get("owned_gear", {}).get(iid, False)),
                    "new_value": bool(a_inv.get("owned_gear", {}).get(iid, False)),
                })

        if patch_set.get("unlock_compendium") or patch_set.get("compendium"):
            receipt.append({
                "category": "compendium",
                "field": "registered_count",
                "old_value": before_ed.get_compendium().get("count"),
                "new_value": after_ed.get_compendium().get("count"),
            })

        return receipt

    def confirm_staged_transaction(
        self,
        stage_token: str,
        patch_digest: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Explicitly confirms a prepared stage transaction.
        Approval is strictly bound to the exact patch digest and baseline revision.
        """
        self._check_writable()
        with self.lock:
            if not self.current_transaction or self.current_transaction.stage_token != stage_token:
                raise SaveValidationError("Invalid or non-existent stage transaction token.")

            if self.current_transaction.baseline_revision != self.revision:
                self.current_transaction = None
                raise ConcurrencyConflictError(
                    f"Staged transaction baseline revision {self.current_transaction.baseline_revision} "
                    f"does not match current session revision {self.revision}."
                )

            if self.current_transaction.baseline_sha256 != self.baseline_sha256:
                self.current_transaction = None
                raise ConcurrencyConflictError("Staged transaction baseline hash does not match current session baseline.")

            if patch_digest and patch_digest != self.current_transaction.patch_digest:
                raise SaveValidationError("Patch digest mismatch: staged changes were modified after review.")

            self.current_transaction.confirmed = True
            self.current_transaction.confirmed_at = time.time()

            return {
                "status": "confirmed",
                "stage_token": stage_token,
                "patch_digest": self.current_transaction.patch_digest,
                "revision": self.revision,
            }

    def apply_modifications_to_editor(self, target_editor: SaveEditor, data: Dict[str, Any]) -> set:
        """
        Applies a strictly validated dictionary of typed modifications to a target SaveEditor.
        - Omitted fields mean unchanged (never maxed, cleared, or defaulted).
        - Explicit 0 and False survive.
        - Unknown keys, forbidden edits, or refused setter outcomes raise SaveValidationError
          and abort the entire batch before any write or revision advance.
        Returns the set of operation categories mutated (for byte-allowlist verification).
        """
        if not isinstance(data, dict):
            raise SaveValidationError("Modification payload must be a JSON object.")

        allowed_top = {
            "header", "social_stats", "confidants", "party", "joker_stock",
            "inventory_normalized", "compendium", "unlock_compendium",
        }
        unknown_top = set(data.keys()) - allowed_top
        if unknown_top:
            raise SaveValidationError(f"Unknown or unsupported edit categories: {', '.join(sorted(unknown_top))}")

        ops: set = set()

        # 1. Player & Thieves Names and Money
        hdr_in = data.get("header")
        if hdr_in is not None:
            if not isinstance(hdr_in, dict):
                raise SaveValidationError("header: expected object.")
            allowed_hdr = {"fname", "lname", "group_name", "money"}
            bad_hdr = set(hdr_in.keys()) - allowed_hdr
            if bad_hdr:
                raise SaveValidationError(f"header: unknown field(s) {', '.join(sorted(bad_hdr))}")

            if any(k in hdr_in for k in ("fname", "lname", "group_name")):
                cur_fname = target_editor.parser.header.fname
                cur_lname = target_editor.parser.header.lname
                cur_group = target_editor.parser.player_names.group_name_utf8
                in_fname = str(hdr_in["fname"]).strip() if "fname" in hdr_in and hdr_in["fname"] is not None else cur_fname
                in_lname = str(hdr_in["lname"]).strip() if "lname" in hdr_in and hdr_in["lname"] is not None else cur_lname
                in_group = str(hdr_in["group_name"]).strip() if "group_name" in hdr_in and hdr_in["group_name"] is not None else cur_group
                if not in_fname or not in_lname or not in_group:
                    raise SaveValidationError("header.names: player and group names cannot be empty.")
                if in_fname != cur_fname or in_lname != cur_lname or in_group != cur_group:
                    res = target_editor.set_player_names(in_fname, in_lname, in_group)
                    if res.get("status") not in ("ok", "success"):
                        raise SaveValidationError(f"header.names: {res.get('message', 'name edit refused')}")
                    ops.add("names")

            if "money" in hdr_in and hdr_in["money"] is not None:
                m_val = _as_strict_int(hdr_in["money"], "header.money")
                if not (0 <= m_val <= 9999999):
                    raise SaveValidationError(f"header.money: {m_val} out of range 0..9999999.")
                res = target_editor.set_money(m_val)
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"header.money: {res.get('message', 'money edit refused')}")
                ops.add("money")

        # 2. Social Stats (omitted stats preserve current rank & surplus points)
        soc_in = data.get("social_stats")
        if soc_in is not None:
            if not isinstance(soc_in, dict):
                raise SaveValidationError("social_stats: expected object.")
            stat_names = ("Knowledge", "Charm", "Proficiency", "Kindness", "Guts")
            bad_soc = set(soc_in.keys()) - set(stat_names)
            if bad_soc:
                raise SaveValidationError(f"social_stats: unknown stat(s) {', '.join(sorted(bad_soc))}")
            if soc_in:
                cur_stats = target_editor.get_social_stats()
                resolved: Dict[str, int] = {}
                for sname in stat_names:
                    if sname in soc_in and soc_in[sname] is not None:
                        raw_v = soc_in[sname]
                        r_val = raw_v.get("rank") if isinstance(raw_v, dict) else raw_v
                        r_int = _as_strict_int(r_val, f"social_stats.{sname}")
                        if not (1 <= r_int <= 5):
                            raise SaveValidationError(f"social_stats.{sname}: rank {r_int} out of range 1..5.")
                        resolved[sname] = r_int
                    else:
                        resolved[sname] = int(cur_stats.get(sname, {}).get("rank", 1))
                res = target_editor.set_social_stats(
                    resolved["Knowledge"],
                    resolved["Charm"],
                    resolved["Proficiency"],
                    resolved["Kindness"],
                    resolved["Guts"],
                )
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"social_stats: {res.get('message', 'social stats edit refused')}")
                ops.add("social_stats")

        # 3. Confidants (omitted confidants/fields preserved)
        conf_in = data.get("confidants")
        if conf_in is not None:
            if not isinstance(conf_in, dict):
                raise SaveValidationError("confidants: expected object.")
            cur_confs = target_editor.get_confidant_ranks()
            for cname, cdata in conf_in.items():
                if cname not in CONFIDANT_ARCANA_MAP:
                    raise SaveValidationError(f"confidants.{cname}: unknown confidant.")
                arc_id = CONFIDANT_ARCANA_MAP[cname]
                cur_c = cur_confs.get(cname, {})
                if isinstance(cdata, dict):
                    allowed_ckeys = {"rank", "romance"}
                    bad_ckeys = set(cdata.keys()) - allowed_ckeys
                    if bad_ckeys:
                        raise SaveValidationError(f"confidants.{cname}: unknown field(s) {', '.join(sorted(bad_ckeys))}")
                    if "rank" in cdata and cdata["rank"] is not None:
                        rank = _as_strict_int(cdata["rank"], f"confidants.{cname}.rank")
                    else:
                        rank = int(cur_c.get("rank", 0))
                    romance = bool(cdata["romance"]) if "romance" in cdata and cdata["romance"] is not None else None
                else:
                    rank = _as_strict_int(cdata, f"confidants.{cname}")
                    romance = None

                if not (0 <= rank <= 10):
                    raise SaveValidationError(f"confidants.{cname}.rank: {rank} out of range 0..10.")
                if romance is True and arc_id not in ROMANCEABLE_CONFIDANTS:
                    raise SaveValidationError(f"confidants.{cname}.romance: {cname} is not a romanceable confidant.")

                res = target_editor.set_confidant_rank(arc_id, rank, romance=romance, auto_unlock=True)
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"confidants.{cname}: {res.get('message', 'confidant edit refused')}")
                ops.add("confidants")

        # 4. Party Stats & Equipped Persona
        party_in = data.get("party")
        if party_in is not None:
            if isinstance(party_in, dict):
                party_items = []
                for k, v in party_in.items():
                    if not isinstance(v, dict):
                        raise SaveValidationError(f"party.{k}: expected object.")
                    entry = dict(v)
                    if "slot" not in entry:
                        entry["slot"] = int(str(k).replace("slot_", ""))
                    party_items.append(entry)
            elif isinstance(party_in, list):
                party_items = party_in
            else:
                raise SaveValidationError("party: expected list or object.")

            for member in party_items:
                if not isinstance(member, dict) or "slot" not in member:
                    raise SaveValidationError("party: each entry must include integer 'slot'.")
                slot = _as_strict_int(member["slot"], "party.slot")
                if not (0 <= slot < 10):
                    raise SaveValidationError(f"party[{slot}]: slot out of range 0..9.")

                allowed_mkeys = {"slot", "level", "hp", "sp", "max_hp", "max_sp", "persona"}
                bad_mkeys = set(member.keys()) - allowed_mkeys
                if bad_mkeys:
                    raise SaveValidationError(f"party[{slot}]: unknown field(s) {', '.join(sorted(bad_mkeys))}")

                if "max_hp" in member or "max_sp" in member:
                    raise SaveValidationError(f"party[{slot}]: max_hp/max_sp are unmapped and cannot be written.")

                lv = _as_strict_int(member["level"], f"party[{slot}].level") if "level" in member and member["level"] is not None else None
                hp = _as_strict_int(member["hp"], f"party[{slot}].hp") if "hp" in member and member["hp"] is not None else None
                sp = _as_strict_int(member["sp"], f"party[{slot}].sp") if "sp" in member and member["sp"] is not None else None
                if lv is not None and not (1 <= lv <= 99):
                    raise SaveValidationError(f"party[{slot}].level: {lv} out of range 1..99.")
                if hp is not None and not (0 <= hp <= 999):
                    raise SaveValidationError(f"party[{slot}].hp: {hp} out of range 0..999.")
                if sp is not None and not (0 <= sp <= 999):
                    raise SaveValidationError(f"party[{slot}].sp: {sp} out of range 0..999.")

                if lv is not None or hp is not None or sp is not None:
                    res = target_editor.set_party_stat(slot, level=lv, hp=hp, sp=sp)
                    if res.get("status") not in ("ok", "success"):
                        raise SaveValidationError(f"party[{slot}]: {res.get('message', 'party edit refused')}")
                    ops.add("party")

                pers = member.get("persona")
                if pers is not None:
                    if not isinstance(pers, dict):
                        raise SaveValidationError(f"party[{slot}].persona: expected object.")
                    cur_p = target_editor.get_equipped_persona(slot)
                    p_args = self._resolve_persona_patch_args(pers, cur_p, f"party[{slot}].persona")
                    res = target_editor.set_equipped_persona(slot, **p_args)
                    if res.get("status") not in ("ok", "success"):
                        raise SaveValidationError(f"party[{slot}].persona: {res.get('message', 'persona edit refused')}")
                    ops.add("party")

        # 5. Joker Persona Stock (12 slots)
        stock_in = data.get("joker_stock")
        if stock_in is not None:
            if isinstance(stock_in, dict):
                stock_items = []
                for k, v in stock_in.items():
                    if not isinstance(v, dict):
                        raise SaveValidationError(f"joker_stock.{k}: expected object.")
                    entry = dict(v)
                    if "slot" not in entry:
                        entry["slot"] = int(str(k).replace("slot_", ""))
                    stock_items.append(entry)
            elif isinstance(stock_in, list):
                stock_items = stock_in
            else:
                raise SaveValidationError("joker_stock: expected list or object.")

            cur_stock = target_editor.get_persona_stock(0)
            for s_entry in stock_items:
                if not isinstance(s_entry, dict) or "slot" not in s_entry:
                    raise SaveValidationError("joker_stock: each entry must include integer 'slot'.")
                s_slot = _as_strict_int(s_entry["slot"], "joker_stock.slot")
                if not (0 <= s_slot < 12):
                    raise SaveValidationError(f"joker_stock[{s_slot}]: slot out of range 0..11.")
                cur_s = cur_stock[s_slot] if s_slot < len(cur_stock) else {}
                p_args = self._resolve_persona_patch_args(s_entry, cur_s, f"joker_stock[{s_slot}]", is_stock=True)
                pid = p_args.get("persona_id")
                if pid is None:
                    pid = int(cur_s.get("persona_id", 0))
                same_persona = pid != 0 and pid == cur_s.get("persona_id")
                res = target_editor.set_persona_stock_slot(
                    member_slot=0,
                    stock_k=s_slot,
                    persona_id=pid,
                    level=p_args["level"] if p_args["level"] is not None else int(cur_s.get("level", 1)),
                    trait_id=p_args["trait_id"] if p_args["trait_id"] is not None else int(cur_s.get("trait_id", 0)),
                    exp=p_args["exp"] if p_args["exp"] is not None else int(cur_s.get("exp", 0)),
                    skills=cur_s.get("skills") if same_persona and p_args["skills"] is None else p_args["skills"],
                    stats=cur_s.get("stats") if same_persona and p_args["stats"] is None else p_args["stats"],
                    flags=p_args["flags"] if p_args["flags"] is not None else int(cur_s.get("flags", 1)),
                )
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"joker_stock[{s_slot}]: {res.get('message', 'stock edit refused')}")
                ops.add("party")

        # 6. Active Inventory Items (normalized only)
        norm_in = data.get("inventory_normalized")
        if norm_in is not None:
            if not isinstance(norm_in, dict):
                raise SaveValidationError("inventory_normalized: expected object.")
            bad_inv_keys = set(norm_in.keys()) - {"stacks", "owned_gear"}
            if bad_inv_keys:
                raise SaveValidationError(f"inventory_normalized: unknown key(s) {', '.join(sorted(bad_inv_keys))}")

            for raw_id, qty in (norm_in.get("stacks") or {}).items():
                try:
                    iid = int(str(raw_id), 0)
                except ValueError as e:
                    raise SaveValidationError(f"inventory.stacks.{raw_id}: invalid item id") from e
                q_int = _as_strict_int(qty, f"inventory.0x{iid:04X}")
                if not (0 <= q_int <= 99):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: quantity {q_int} out of range 0..99.")
                if (iid & 0xF000) in (0x1000, 0x7000, 0xA000):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: gear item cannot be written as stack.")
                res = target_editor.set_item_quantity(iid, q_int)
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: {res.get('message', 'item edit refused')}")
                ops.add("inventory")

            for raw_id, owned in (norm_in.get("owned_gear") or {}).items():
                try:
                    iid = int(str(raw_id), 0)
                except ValueError as e:
                    raise SaveValidationError(f"inventory.owned_gear.{raw_id}: invalid item id") from e
                if (iid & 0xF000) == 0xA000:
                    raise SaveValidationError(f"inventory.0x{iid:04X}: Outfits (0xA000) are frozen and read-only.")
                if (iid & 0xF000) not in (0x1000, 0x7000):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: item is not gear.")
                if not isinstance(owned, bool):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: expected boolean owned flag.")
                res = target_editor.set_item_quantity(iid, 1 if owned else 0)
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"inventory.0x{iid:04X}: {res.get('message', 'gear edit refused')}")
                ops.add("inventory")

        # 7. Compendium Registration
        if data.get("unlock_compendium"):
            res = target_editor.unlock_compendium_100()
            if res.get("status") not in ("ok", "success"):
                raise SaveValidationError(f"compendium.unlock_compendium: {res.get('message', 'unlock refused')}")
            ops.add("compendium")
        elif "compendium" in data and data["compendium"] is not None:
            comp = data["compendium"]
            if not isinstance(comp, dict):
                raise SaveValidationError("compendium: expected object.")
            if "registered" in comp:
                registered_list = set(comp.get("registered", []))
                current_reg = set(target_editor.get_compendium().get("registered", []))
                changed_pids = sorted(registered_list ^ current_reg)
                for pid in changed_pids:
                    res = target_editor.set_compendium_registration(int(pid), pid in registered_list)
                    if res.get("status") not in ("ok", "success"):
                        raise SaveValidationError(f"compendium.0x{int(pid):03X}: {res.get('message', 'edit refused')}")
                    ops.add("compendium")
            for k, v in comp.items():
                if k in ("registered", "supported", "count", "total"):
                    continue
                try:
                    pid = int(str(k), 0)
                except ValueError as e:
                    raise SaveValidationError(f"compendium.{k}: invalid persona id") from e
                if not isinstance(v, bool):
                    raise SaveValidationError(f"compendium.{k}: expected boolean registration state")
                res = target_editor.set_compendium_registration(pid, v)
                if res.get("status") not in ("ok", "success"):
                    raise SaveValidationError(f"compendium.0x{pid:03X}: {res.get('message', 'edit refused')}")
                ops.add("compendium")

        return ops

    def _resolve_persona_patch_args(
        self,
        patch_p: Dict[str, Any],
        cur_p: Dict[str, Any],
        prefix: str,
        is_stock: bool = False,
    ) -> Dict[str, Any]:
        """Resolve typed persona/stock patch fields without clobbering omitted fields."""
        allowed = {"persona_id", "level", "trait_id", "exp", "skills", "stats", "flags"}
        if is_stock:
            allowed.add("slot")
        bad = set(patch_p.keys()) - allowed
        if bad:
            raise SaveValidationError(f"{prefix}: unknown field(s) {', '.join(sorted(bad))}")

        pid = _as_strict_int(patch_p["persona_id"], f"{prefix}.persona_id") if "persona_id" in patch_p and patch_p["persona_id"] is not None else None
        lvl = _as_strict_int(patch_p["level"], f"{prefix}.level") if "level" in patch_p and patch_p["level"] is not None else None
        if lvl is not None and not (1 <= lvl <= 99):
            raise SaveValidationError(f"{prefix}.level: {lvl} out of range 1..99.")
        trait_id = _as_strict_int(patch_p["trait_id"], f"{prefix}.trait_id") if "trait_id" in patch_p and patch_p["trait_id"] is not None else None
        exp = _as_strict_int(patch_p["exp"], f"{prefix}.exp") if "exp" in patch_p and patch_p["exp"] is not None else None
        if exp is not None and exp < 0:
            raise SaveValidationError(f"{prefix}.exp: cannot be negative.")
        flags = _as_strict_int(patch_p["flags"], f"{prefix}.flags") if "flags" in patch_p and patch_p["flags"] is not None else None

        # Skills: omit -> None (keep existing); list or dict -> merge over existing
        parsed_skills = None
        if "skills" in patch_p and patch_p["skills"] is not None:
            cur_skills = [int(s["id"]) if isinstance(s, dict) else int(s or 0) for s in (cur_p.get("skills") or [0] * 8)]
            while len(cur_skills) < 8:
                cur_skills.append(0)
            raw_sk = patch_p["skills"]
            if isinstance(raw_sk, dict):
                for idx_k, sv in raw_sk.items():
                    idx = int(idx_k)
                    if not (0 <= idx < 8):
                        raise SaveValidationError(f"{prefix}.skills[{idx}]: index out of range 0..7.")
                    sid = sv.get("id", 0) if isinstance(sv, dict) else sv
                    cur_skills[idx] = _as_strict_int(sid, f"{prefix}.skills[{idx}]")
            elif isinstance(raw_sk, list):
                if len(raw_sk) > 8:
                    raise SaveValidationError(f"{prefix}.skills: maximum 8 skill slots.")
                for idx, sv in enumerate(raw_sk):
                    if sv is not None:
                        sid = sv.get("id", 0) if isinstance(sv, dict) else sv
                        cur_skills[idx] = _as_strict_int(sid, f"{prefix}.skills[{idx}]")
            else:
                raise SaveValidationError(f"{prefix}.skills: expected list or object.")
            parsed_skills = cur_skills

        # Stats: omit -> None (keep existing); dict {st, ma, en, ag, lu} or list -> merge over existing
        parsed_stats = None
        if "stats" in patch_p and patch_p["stats"] is not None:
            cur_st_raw = cur_p.get("stats") or [10, 10, 10, 10, 10]
            if isinstance(cur_st_raw, dict):
                cur_st = [int(cur_st_raw.get(k, 10)) for k in ("st", "ma", "en", "ag", "lu")]
            else:
                cur_st = [int(x) for x in list(cur_st_raw)[:5]]
            while len(cur_st) < 5:
                cur_st.append(10)

            raw_st = patch_p["stats"]
            stat_keys = ("st", "ma", "en", "ag", "lu")
            if isinstance(raw_st, dict):
                bad_sk = set(raw_st.keys()) - set(stat_keys)
                if bad_sk:
                    raise SaveValidationError(f"{prefix}.stats: unknown stat(s) {', '.join(sorted(bad_sk))}")
                for idx, k in enumerate(stat_keys):
                    if k in raw_st and raw_st[k] is not None:
                        sv = _as_strict_int(raw_st[k], f"{prefix}.stats.{k}")
                        if not (1 <= sv <= 99):
                            raise SaveValidationError(f"{prefix}.stats.{k}: {sv} out of range 1..99.")
                        cur_st[idx] = sv
            elif isinstance(raw_st, list):
                if len(raw_st) > 5:
                    raise SaveValidationError(f"{prefix}.stats: expected at most 5 stats.")
                for idx, sv in enumerate(raw_st):
                    if sv is not None:
                        si = _as_strict_int(sv, f"{prefix}.stats[{idx}]")
                        if not (1 <= si <= 99):
                            raise SaveValidationError(f"{prefix}.stats[{idx}]: {si} out of range 1..99.")
                        cur_st[idx] = si
            else:
                raise SaveValidationError(f"{prefix}.stats: expected object or list.")
            parsed_stats = cur_st

        return {
            "persona_id": pid,
            "level": lvl,
            "trait_id": trait_id,
            "exp": exp,
            "skills": parsed_skills,
            "stats": parsed_stats,
            "flags": flags,
        }

    def commit_transaction(
        self,
        data: Optional[Dict[str, Any]] = None,
        stage_token: Optional[str] = None,
        strict_verification: bool = True,
        mode: str = "in_place",
    ) -> Dict[str, Any]:
        """
        Executes an authoritative two-phase transactional commit:
        - Strictly verifies stage token, patch digest, baseline revision, and approval.
        - Builds and validates candidate via build_candidate() (including byte allowlists).
        - Supports mode="copy" (Save a Copy — default for UI/export, never modifies source on disk)
          and mode="in_place" (explicit in-place replacement with verified backup).
        - Empty in-place save returns no_change with no write, backup, or revision bump.
        - Empty copy returns original baseline bytes with no write or revision bump.
        """
        self._check_writable()
        if mode not in ("in_place", "copy"):
            raise SaveValidationError(f"Invalid save mode: {mode!r} (expected 'copy' or 'in_place').")

        with self.lock:
            if mode == "in_place" and not self.is_uploaded:
                p5r_run, _ = check_running_processes()
                if p5r_run:
                    raise RuntimeError("P5R.exe is currently running! Please close the game before saving.")

            patch_to_apply: Dict[str, Any] = {}
            pre_built_tx: Optional[AuthoritativeTransaction] = None

            if stage_token:
                if stage_token in self.committed_stage_tokens:
                    raise SaveValidationError("Transaction already committed (duplicate commit prevented).")
                if not self.current_transaction or self.current_transaction.stage_token != stage_token:
                    raise SaveValidationError("Invalid or unknown stage token.")
                if not self.current_transaction.confirmed:
                    raise SaveValidationError("Transaction has not been confirmed. Explicit review confirmation required.")
                if self.current_transaction.committed:
                    raise SaveValidationError("Transaction already committed (duplicate commit prevented).")
                if self.current_transaction.baseline_revision != self.revision:
                    raise ConcurrencyConflictError("Transaction baseline revision mismatch.")
                if self.current_transaction.baseline_sha256 != self.baseline_sha256:
                    raise ConcurrencyConflictError("Transaction baseline hash mismatch.")

                patch_to_apply = self.current_transaction.patch_set
                pre_built_tx = self.current_transaction
            elif data and isinstance(data, dict):
                if self.staged_changes and self.current_transaction and not self.current_transaction.confirmed:
                    raise SaveValidationError(
                        "Pending unconfirmed staged edits exist. Please review and confirm staged transaction before commit."
                    )
                patch_to_apply = data
            elif self.current_transaction and self.current_transaction.confirmed:
                patch_to_apply = self.current_transaction.patch_set
                pre_built_tx = self.current_transaction
            else:
                patch_to_apply = {}

            # Phase 1 & 2: Use pre-built reviewed candidate when available, else build & validate
            if pre_built_tx and pre_built_tx.candidate_bytes:
                expected_patch_digest = hashlib.sha256(
                    json.dumps(patch_to_apply, sort_keys=True, ensure_ascii=True).encode("utf-8")
                ).hexdigest()
                if expected_patch_digest != pre_built_tx.patch_digest:
                    raise SaveValidationError("Reviewed patch digest mismatch; re-review required.")
                if compute_sha256(pre_built_tx.candidate_bytes) != pre_built_tx.candidate_sha256:
                    raise SaveValidationError("Reviewed candidate digest mismatch; re-review required.")
                candidate_bytes = pre_built_tx.candidate_bytes
                candidate_editor = SaveEditor(candidate_bytes, strict_crc=strict_verification)
                ops = set(pre_built_tx.operations)
            else:
                candidate_editor, candidate_bytes, ops, _ = self.build_candidate(
                    patch_to_apply, strict_verification=strict_verification
                )

            # Empty save (no operations mutated) -> no write, no backup, no revision bump
            if not ops:
                integrity = self.editor.integrity_report()
                return {
                    "status": "no_change",
                    "mode": mode,
                    "revision": self.revision,
                    "session_id": self.session_id,
                    "sha256": self.baseline_sha256,
                    "backup": None,
                    "backup_zip_name": None,
                    "backup_zip_data": None,
                    "integrity": integrity,
                    "download_data": base64.b64encode(self.baseline_bytes).decode("ascii") if (mode == "copy" or self.is_uploaded) else None,
                    "message": "No changes to save; original bytes preserved." if mode == "copy" else "No changes staged; file untouched.",
                }

            # Copy / Export mode: do NOT mutate loaded disk file or session baseline
            if mode == "copy" or self.is_uploaded:
                save_name = (self.file_path or "DATA.DAT").replace("Uploaded (", "").replace(")", "").strip() or "DATA.DAT"
                save_name = Path(save_name).name or "DATA.DAT"
                zip_bytes = create_memory_backup_zip(self.baseline_bytes, filename=save_name)
                backup_zip_b64 = base64.b64encode(zip_bytes).decode("ascii")
                stem = Path(save_name).stem
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup_zip_filename = f"{stem}_backup_{timestamp}.zip"

                if self.current_transaction:
                    self.current_transaction.committed = True
                    self.current_transaction.committed_at = time.time()
                    self.current_transaction = None
                if stage_token:
                    self.committed_stage_tokens.add(stage_token)

                integrity = candidate_editor.integrity_report()
                return {
                    "status": "success",
                    "mode": "copy",
                    "revision": self.revision,
                    "session_id": self.session_id,
                    "sha256": compute_sha256(candidate_bytes),
                    "backup": backup_zip_filename,
                    "backup_zip_name": backup_zip_filename,
                    "backup_zip_data": backup_zip_b64,
                    "integrity": integrity,
                    "download_data": base64.b64encode(candidate_bytes).decode("ascii"),
                    "message": "Export copy verified and re-signed! Loaded source remains unchanged.",
                }

            # In-place mode: atomic write with verified backup
            backup_path_name = "N/A"
            backup_path = None
            if self.file_path:
                write_result = atomic_write_save(
                    target_path=self.file_path,
                    candidate_bytes=candidate_bytes,
                    expected_baseline_sha256=self.baseline_sha256,
                    create_backup=True,
                    strict_verification=strict_verification,
                )
                backup_path = write_result.get("backup_path")
                if backup_path:
                    backup_path_name = Path(backup_path).name

            # Phase 4: State commit — authoritative switch
            self.baseline_bytes = candidate_bytes
            self.baseline_sha256 = compute_sha256(candidate_bytes)
            self.editor = candidate_editor
            self.revision += 1
            self.staged_changes.clear()
            if self.current_transaction:
                self.current_transaction.committed = True
                self.current_transaction.committed_at = time.time()
                self.current_transaction = None
            if stage_token:
                self.committed_stage_tokens.add(stage_token)
            self.last_saved_at = time.time()
            self.last_saved_sha256 = self.baseline_sha256

            integrity = self.editor.integrity_report()

            return {
                "status": "success",
                "mode": "in_place",
                "revision": self.revision,
                "session_id": self.session_id,
                "sha256": self.baseline_sha256,
                "backup": backup_path_name,
                "backup_path": backup_path,
                "backup_zip_name": None,
                "backup_zip_data": None,
                "integrity": integrity,
                "download_data": None,
                "message": "Save file successfully verified, re-signed, and committed!",
            }

    ALLOWED_TRANSFER_CATEGORIES = {"money", "social_stats", "inventory", "compendium", "personas"}
    EXCLUDED_TRANSFER_CATEGORIES = {
        "outfits": "Outfits / Costumes (0xA000+) are frozen and excluded from transfer.",
        "identity": "Protagonist & Phantom Thief Group names are identity-bound and excluded.",
        "calendar": "Calendar Day / Date is story-locked and excluded.",
        "event_flags": "Event Flag Matrix (0x2F200-0x30700) is story-locked and excluded.",
        "confidants": "Confidant blocks are story-event paired and excluded from transfer.",
    }

    def build_transfer_preview(self, donor_save_bytes: bytes, categories: List[str]) -> Dict[str, Any]:
        """
        Builds a safe, typed semantic transfer candidate from a validated PC 0x31 donor save.
        Filters unsupported/excluded categories on the server before candidate construction,
        validates the resulting candidate, and returns exact old/new changes plus bound token.
        """
        self._check_writable()
        with self.lock:
            verify_save_bytes(donor_save_bytes, strict_crc=True, require_writable_pc=True)
            donor_editor = SaveEditor(donor_save_bytes, strict_crc=True)

            if not isinstance(categories, list) or not categories:
                raise SaveValidationError("At least one transfer category must be selected.")

            refused_changes: List[Dict[str, str]] = []
            active_categories: List[str] = []
            for cat in categories:
                if cat in self.EXCLUDED_TRANSFER_CATEGORIES:
                    refused_changes.append({"category": cat, "reason": self.EXCLUDED_TRANSFER_CATEGORIES[cat]})
                elif cat not in self.ALLOWED_TRANSFER_CATEGORIES:
                    refused_changes.append({"category": str(cat), "reason": f"Category {cat!r} is not verified for transfer."})
                elif cat not in active_categories:
                    active_categories.append(cat)

            if not active_categories:
                raise SaveValidationError(
                    "No transferable categories selected: "
                    + "; ".join(r["reason"] for r in refused_changes)
                )

            transfer_patch: Dict[str, Any] = {}
            warnings: List[str] = []

            exclusions = [
                "Protagonist Name (Identity-bound)",
                "Phantom Thief Group Name (Identity-bound)",
                "Calendar Day / Date (Story progression lock)",
                "Event Flag Matrix (3rd Semester & Palace flags)",
                "Outfits / Costumes (0xA000+ frozen read-only)",
                "Key Items (0x9000+ story progression items)",
            ]

            if "money" in active_categories:
                src_money = donor_editor.get_money()
                transfer_patch["header"] = {"money": src_money}

            if "social_stats" in active_categories:
                src_stats = donor_editor.get_social_stats()
                transfer_patch["social_stats"] = {
                    k: int(v.get("rank", 1)) if isinstance(v, dict) else int(v)
                    for k, v in src_stats.items()
                }

            if "inventory" in active_categories:
                src_inv = donor_editor.get_normalized_inventory()
                filtered_stacks: Dict[str, int] = {}
                filtered_gear: Dict[str, bool] = {}
                for iid, qty in (src_inv.get("stacks") or {}).items():
                    iid_int = int(iid)
                    if (iid_int & 0xF000) == 0x9000:
                        refused_changes.append({
                            "category": "inventory",
                            "reason": f"Key item 0x{iid_int:04X} excluded from transfer.",
                        })
                        continue
                    filtered_stacks[str(iid_int)] = int(qty)
                for iid, owned in (src_inv.get("owned_gear") or {}).items():
                    iid_int = int(iid)
                    if (iid_int & 0xF000) == 0xA000:
                        refused_changes.append({
                            "category": "inventory",
                            "reason": f"Outfit 0x{iid_int:04X} excluded from transfer (frozen).",
                        })
                        continue
                    if (iid_int & 0xF000) in (0x1000, 0x7000):
                        filtered_gear[str(iid_int)] = bool(owned)
                transfer_patch["inventory_normalized"] = {
                    "stacks": filtered_stacks,
                    "owned_gear": filtered_gear,
                }
                warnings.append("Destination verified stacks & weapons will be updated from donor (outfits & key items excluded).")

            if "compendium" in active_categories:
                src_comp = set(donor_editor.get_compendium().get("registered", []))
                cur_comp = set(self.editor.get_compendium().get("registered", []))
                merged = sorted(list(src_comp | cur_comp))
                transfer_patch["compendium"] = {"supported": True, "registered": merged}

            if "personas" in active_categories:
                src_stock = donor_editor.get_persona_stock(0)
                typed_stock: List[Dict[str, Any]] = []
                for idx, entry in enumerate(src_stock):
                    pid = int(entry.get("persona_id", 0))
                    if pid == 0:
                        typed_stock.append({"slot": idx, "persona_id": 0})
                    else:
                        raw_skills = [
                            int(s["id"]) if isinstance(s, dict) else int(s or 0)
                            for s in (entry.get("skills") or [0] * 8)
                        ]
                        raw_stats = entry.get("stats") or [10, 10, 10, 10, 10]
                        typed_stock.append({
                            "slot": idx,
                            "persona_id": pid,
                            "level": int(entry.get("level", 1)),
                            "trait_id": int(entry.get("trait_id", 0)),
                            "exp": int(entry.get("exp", 0)),
                            "skills": raw_skills,
                            "stats": raw_stats,
                            "flags": int(entry.get("flags", 1)),
                        })
                transfer_patch["joker_stock"] = typed_stock
                warnings.append("Joker active persona stock slots will be replaced by donor stock.")

            # Build and validate the actual candidate now; if it fails its gate, disable transfer
            _, candidate_bytes, ops, actual_receipt = self.build_candidate(transfer_patch, strict_verification=True)
            candidate_sha256 = compute_sha256(candidate_bytes)
            transfer_token = secrets.token_hex(16)
            donor_sha256 = compute_sha256(donor_save_bytes)

            self.pending_transfer = {
                "transfer_token": transfer_token,
                "dest_revision": self.revision,
                "dest_sha256": self.baseline_sha256,
                "source_sha256": donor_sha256,
                "categories": sorted(active_categories),
                "transfer_patch": transfer_patch,
                "candidate_bytes": candidate_bytes,
                "candidate_sha256": candidate_sha256,
                "operations": sorted(ops),
                "expires_at": time.time() + 300,
            }

            return {
                "status": "preview",
                "transfer_enabled": True,
                "transfer_token": transfer_token,
                "source_sha256": donor_sha256,
                "dest_sha256": self.baseline_sha256,
                "dest_revision": self.revision,
                "candidate_sha256": candidate_sha256,
                "is_uploaded_destination": self.is_uploaded,
                "preview_diff": actual_receipt,
                "refused_changes": refused_changes,
                "warnings": warnings,
                "exclusions": exclusions,
            }

    def confirm_and_commit_transfer(
        self,
        transfer_token: str,
        donor_save_bytes: bytes,
        mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Confirms and commits a previously previewed transfer.
        Enforces token validity, non-expiration, destination revision/hash immutability,
        donor SHA-256 integrity, and JSON-safe result serialization.
        """
        self._check_writable()
        with self.lock:
            if not self.pending_transfer or self.pending_transfer.get("transfer_token") != transfer_token:
                raise SaveValidationError("Invalid or missing transfer confirmation token.")

            pending = self.pending_transfer
            if time.time() > pending["expires_at"]:
                self.pending_transfer = None
                raise SaveValidationError("Transfer confirmation expired (TTL 300s). Please preview again.")

            if self.revision != pending["dest_revision"]:
                self.pending_transfer = None
                raise ConcurrencyConflictError("Destination save changed revision after transfer preview was generated.")

            if self.baseline_sha256 != pending["dest_sha256"]:
                self.pending_transfer = None
                raise ConcurrencyConflictError("Destination save baseline hash changed after transfer preview was generated.")

            if compute_sha256(donor_save_bytes) != pending["source_sha256"]:
                self.pending_transfer = None
                raise ConcurrencyConflictError("Source donor save file was modified on disk after transfer preview was generated.")

            patch = pending["transfer_patch"]
            self.pending_transfer = None  # Single-use token: consume immediately

            resolved_mode = mode if mode in ("copy", "in_place") else ("copy" if self.is_uploaded else "in_place")
            res = self.commit_transaction(patch, strict_verification=True, mode=resolved_mode)
            res["transferred_categories"] = list(patch.keys())
            res["destination_written_to_disk"] = (resolved_mode == "in_place" and not self.is_uploaded)
            if self.is_uploaded or resolved_mode == "copy":
                res["message"] = "Transfer verified and exported as downloadable copy (destination not written to disk)."
            return res

    def restore_from_backup(self, backup_name: str) -> Dict[str, Any]:
        """
        Restore the session's target save from a verified backup ZIP belonging
        to this exact session and save slot. Invalidates any pending reviews.
        """
        self._check_writable()
        if self.is_uploaded or not self.file_path:
            raise SaveValidationError("Backup restore is only available for disk-backed save files.")

        with self.lock:
            p5r_run, _ = check_running_processes()
            if p5r_run:
                raise ConcurrencyConflictError("P5R.exe is currently running! Please close the game before restoring.")

            import re as _re
            if not backup_name or not _re.fullmatch(r"[A-Za-z0-9_.\-]+", backup_name):
                raise SaveValidationError("Invalid backup filename.")

            p = Path(self.file_path).resolve()
            # Scope backup strictly to this save's stem
            if not (backup_name.startswith(f"{p.stem}_backup_") or backup_name == f"{p.stem}_initial_original.zip"):
                raise SaveValidationError(f"Backup {backup_name} does not belong to save slot {p.name}.")

            backups_dir = (p.parent / "backups").resolve()
            backup_zip = (backups_dir / backup_name).resolve()
            if backup_zip.parent != backups_dir or not backup_zip.is_file():
                raise SaveValidationError(f"Backup archive not found: {backup_name}")

            restore_res = atomic_restore_backup(
                target_path=p,
                backup_zip=backup_zip,
                expected_baseline_sha256=self.baseline_sha256,
                strict_verification=True,
            )
            restored_bytes = read_bounded_file(p, MAX_SAVE_FILE_BYTES)
            restored_sha = compute_sha256(restored_bytes)
            if restored_sha != restore_res["sha256"]:
                raise PostReplacementError(
                    "Post-restore readback hash mismatch.",
                    backup_path=restore_res.get("backup_path"),
                )

            self.baseline_bytes = restored_bytes
            self.baseline_sha256 = restored_sha
            self.editor = SaveEditor(restored_bytes, strict_crc=True)
            self.revision += 1
            self.staged_changes.clear()
            self.current_transaction = None
            self.pending_transfer = None
            self.last_saved_at = time.time()
            self.last_saved_sha256 = restored_sha

            safety_name = Path(restore_res["backup_path"]).name if restore_res.get("backup_path") else "pre_restore_backup.zip"
            return {
                "status": "success",
                "revision": self.revision,
                "sha256": self.baseline_sha256,
                "safety_backup": safety_name,
                "integrity": self.editor.integrity_report(),
            }


class SessionManager:
    """Thread-safe manager for save editing sessions with bounded TTL and revocation."""

    SESSION_TTL_SECONDS = 12 * 3600

    def __init__(self, ttl_seconds: Optional[float] = None):
        self._sessions: Dict[str, SaveSession] = {}
        self._tokens: Dict[str, str] = {}  # token -> session_id
        self._active_session_id: Optional[str] = None
        self._lock = threading.RLock()
        self.ttl_seconds = float(ttl_seconds) if ttl_seconds is not None else float(self.SESSION_TTL_SECONDS)

    def create_session(
        self,
        raw_bytes: bytes,
        file_path: Optional[str] = None,
        is_uploaded: bool = False,
        read_only_diagnostics: bool = False,
    ) -> SaveSession:
        with self._lock:
            session = SaveSession(
                raw_bytes,
                file_path=file_path,
                is_uploaded=is_uploaded,
                read_only_diagnostics=read_only_diagnostics,
            )
            self._sessions[session.session_id] = session
            self._tokens[session.capability_token] = session.session_id
            self._active_session_id = session.session_id
            return session

    def get_session(self, session_id: Optional[str] = None) -> Optional[SaveSession]:
        with self._lock:
            if session_id:
                return self._sessions.get(session_id)
            if self._active_session_id:
                return self._sessions.get(self._active_session_id)
            return None

    def get_session_by_token(self, token: Optional[str]) -> Optional[SaveSession]:
        with self._lock:
            if not token:
                return None
            sess_id = self._tokens.get(token)
            if not sess_id:
                return None
            session = self._sessions.get(sess_id)
            if not session:
                self._tokens.pop(token, None)
                return None
            if (time.time() - session.created_at) > self.ttl_seconds:
                self.revoke_token(token)
                return None
            return session

    def validate_capability(self, token: Optional[str], session_id: Optional[str] = None) -> bool:
        """Validates that the provided capability token grants access to the session."""
        with self._lock:
            if not token:
                return False
            bound_id = self._tokens.get(token)
            if not bound_id:
                return False
            if session_id and bound_id != session_id:
                return False
            return True

    def revoke_session(self, session_id: str) -> bool:
        """Revokes and invalidates a session and its capability tokens."""
        with self._lock:
            if session_id in self._sessions:
                s = self._sessions.pop(session_id)
                self._tokens.pop(s.capability_token, None)
                if self._active_session_id == session_id:
                    self._active_session_id = next(iter(self._sessions.keys()), None)
                return True
            return False

    def revoke_token(self, token: str) -> bool:
        """Revokes a specific capability token."""
        with self._lock:
            sess_id = self._tokens.pop(token, None)
            if sess_id:
                self._sessions.pop(sess_id, None)
                if self._active_session_id == sess_id:
                    self._active_session_id = next(iter(self._sessions.keys()), None)
                return True
            return False


# Global default session manager for server instance
SESSION_MANAGER = SessionManager()
