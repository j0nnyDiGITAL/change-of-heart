"""
Environment, Safety, and Steam Auto-Discovery Manager for P5R Save Editor
"""

import os
import shutil
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple


def get_appdata_dir() -> Path:
    """Get Windows %APPDATA% directory."""
    appdata = os.getenv("APPDATA")
    if appdata:
        return Path(appdata)
    return Path.home() / "AppData" / "Roaming"


def discover_steam_save_dirs() -> List[Path]:
    """Auto-discover Steam and PC P5R save directories across all known locations."""
    found_dirs = []

    # 1. Standard Steam AppData/Roaming SEGA/P5R/Steam/<id>/savedata
    roaming_base = get_appdata_dir() / "SEGA" / "P5R" / "Steam"
    if roaming_base.exists():
        for item in roaming_base.iterdir():
            if item.is_dir():
                savedata = item / "savedata"
                if savedata.exists() and savedata.is_dir():
                    found_dirs.append(savedata)
                else:
                    found_dirs.append(item)

    # 2. LocalAppData / SEGA / P5R / Steam
    local_appdata = os.getenv("LOCALAPPDATA")
    if local_appdata:
        local_base = Path(local_appdata) / "SEGA" / "P5R" / "Steam"
        if local_base.exists():
            for item in local_base.iterdir():
                if item.is_dir():
                    savedata = item / "savedata"
                    if savedata.exists() and savedata.is_dir():
                        found_dirs.append(savedata)
                    else:
                        found_dirs.append(item)

    # 3. Steam userdata directories (AppID 1687950)
    for steam_base in [
        Path("C:/Program Files (x86)/Steam/userdata"),
        Path("C:/Program Files/Steam/userdata"),
        Path("D:/Steam/userdata"),
        Path("E:/Steam/userdata"),
    ]:
        if steam_base.exists() and steam_base.is_dir():
            for user_id in steam_base.iterdir():
                if user_id.is_dir():
                    p5r_remote = user_id / "1687950" / "remote"
                    if p5r_remote.exists() and p5r_remote.is_dir():
                        sd = p5r_remote / "savedata"
                        found_dirs.append(sd if sd.exists() else p5r_remote)

    # Deduplicate while preserving order
    unique_dirs = []
    seen = set()
    for d in found_dirs:
        try:
            res = str(d.resolve())
            if res not in seen and d.exists():
                seen.add(res)
                unique_dirs.append(d)
        except Exception:
            pass

    return unique_dirs


def list_save_files(steam_dir: Path) -> List[Path]:
    """List all DATA*.BIN, DATA*.DAT, and SYSTEM*.DAT files in the save directory."""
    if not steam_dir.exists():
        return []

    saves = []
    # Check top-level directory and 1-level subdirectories (e.g. DATA01/DATA.DAT)
    for p in [steam_dir] + [d for d in steam_dir.iterdir() if d.is_dir()]:
        for ext in ("*.BIN", "*.DAT", "*.bin", "*.dat"):
            for f in p.glob(ext):
                if f.is_file() and not f.name.endswith(".vdf"):
                    saves.append(f)

    # Sort with slot names prioritizing DATA01..DATA16 then SYSTEM
    return sorted(list(set(saves)), key=lambda x: (x.parent.name if x.parent != steam_dir else x.stem, x.name))


def check_running_processes() -> Tuple[bool, bool]:
    """
    Check if P5R.exe or steam.exe are currently running.
    Returns (p5r_running, steam_running).
    """
    p5r_running = False
    steam_running = False

    try:
        import psutil
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if "p5r.exe" in name:
                p5r_running = True
            elif "steam.exe" in name:
                steam_running = True
    except ImportError:
        # Fallback to Windows tasklist command
        try:
            output = subprocess.check_output("tasklist", text=True, stderr=subprocess.DEVNULL).lower()
            if "p5r.exe" in output:
                p5r_running = True
            if "steam.exe" in output:
                steam_running = True
        except Exception:
            pass

    return p5r_running, steam_running


def create_memory_backup_zip(raw_bytes: bytes, filename: str = "DATA.DAT") -> bytes:
    """
    Creates an in-memory timestamped ZIP archive from raw save bytes.
    Used for uploaded/custom saves where no permanent server disk path exists.
    """
    import io
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, raw_bytes)
    return bio.getvalue()


def _write_verified_zip_atomic(zip_path: Path, arcname: str, payload: bytes) -> None:
    """Write a backup ZIP via temp file + fsync + verify + exclusive move (never clobbers)."""
    tmp_path = zip_path.parent / f".{zip_path.name}.{os.getpid()}.tmp"
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(arcname, payload)
        # Verify the written ZIP is readable and matches payload
        with zipfile.ZipFile(tmp_path, "r") as zf_check:
            extracted = zf_check.read(arcname)
            if extracted != payload:
                raise IOError(f"Backup ZIP verification failed for {zip_path.name}")
        if zip_path.exists():
            raise FileExistsError(f"Backup target already exists: {zip_path}")
        os.replace(tmp_path, zip_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def create_timestamped_backup(
    save_file: Path,
    backup_dir: Optional[Path] = None,
    source_bytes: Optional[bytes] = None,
) -> Path:
    """
    Creates an automatic timestamped ZIP backup of the target save file from
    validated source_bytes (or reading save_file if source_bytes is None).
    Also creates '<stem>_initial_original.zip' the very first time without clobbering.
    Verifies every created ZIP before returning.
    """
    if backup_dir is None:
        backup_dir = save_file.parent / "backups"

    backup_dir.mkdir(parents=True, exist_ok=True)
    payload = source_bytes if source_bytes is not None else save_file.read_bytes()

    # 1. Immutable Pristine Initial Baseline (Never overwritten once created)
    initial_zip = backup_dir / f"{save_file.stem}_initial_original.zip"
    if not initial_zip.exists():
        try:
            _write_verified_zip_atomic(initial_zip, save_file.name, payload)
        except FileExistsError:
            pass

    # 2. Timestamped Incremental Backup (never clobbers earlier backups)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for counter in range(0, 1000):
        suffix = f"_{counter}" if counter > 0 else ""
        zip_path = backup_dir / f"{save_file.stem}_backup_{timestamp}{suffix}.zip"
        if not zip_path.exists():
            try:
                _write_verified_zip_atomic(zip_path, save_file.name, payload)
                return zip_path
            except FileExistsError:
                continue
    raise IOError(f"Could not allocate unique backup filename in {backup_dir}")


def list_backups(save_file: Path, backup_dir: Optional[Path] = None) -> List[Path]:
    """
    List timestamped backup ZIPs for the given save file, newest first.
    Always includes the permanent '<stem>_initial_original.zip' if present.
    """
    if backup_dir is None:
        backup_dir = save_file.parent / "backups"
    if not backup_dir.exists():
        return []
    pattern = f"{save_file.stem}_backup_*.zip"
    backups = sorted(backup_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    initial = backup_dir / f"{save_file.stem}_initial_original.zip"
    if initial.exists() and initial not in backups:
        backups.append(initial)
    return backups


def restore_backup(save_file: Path, backup_zip: Path) -> Path:
    """
    Restore a save file from one of its backup ZIPs using two-phase atomic write
    and bounded decompression.

    Before overwriting, a fresh timestamped backup of the CURRENT state is
    created (so the restore itself is reversible). Returns the path of the
    pre-restore backup.
    """
    from .atomic_writer import atomic_restore_backup
    res = atomic_restore_backup(target_path=save_file, backup_zip=backup_zip, strict_verification=True)
    backup_path = res.get("backup_path")
    return Path(backup_path) if backup_path else (save_file.parent / "backups" / "pre_restore_backup.zip")
