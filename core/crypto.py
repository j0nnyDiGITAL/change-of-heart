"""
Cryptographic Container Manager for Persona 5 Royal (P5R) Save Files
Handles AES-256-CBC encryption/decryption, zlib compression, and CRC validation.
"""

import base64
import secrets
import struct
import zlib
from typing import Tuple, Optional

from .crc import calc_crc

# Fallback crypto imports
try:
    from Crypto.Cipher import AES
    from Crypto.Random import get_random_bytes
    HAS_PYCRYPTODOME = True
except ImportError:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.backends import default_backend
        HAS_PYCRYPTODOME = False
        HAS_CRYPTOGRAPHY = True
    except ImportError:
        HAS_PYCRYPTODOME = False
        HAS_CRYPTOGRAPHY = False

# Hardcoded Atlus PC AES-256-CBC key
P5R_CRYPT_KEY_B64 = b"3lOZS0kYSoOOtkC4c7IDfvNXnxIprUPTlUGVC3yBJF0="
P5R_CRYPT_KEY = base64.b64decode(P5R_CRYPT_KEY_B64)  # Exactly 32 bytes (256 bits)

# Shared size/decompression bounds across local, upload, compare, donor, and restore paths
MAX_SAVE_FILE_BYTES = 5 * 1024 * 1024          # 5 MB raw save container limit
MAX_HEADER_DECOMPRESSED_BYTES = 64 * 1024      # 64 KB decompressed header limit (real: 0x190 = 400 B)
MAX_DATA_DECOMPRESSED_BYTES = 2 * 1024 * 1024  # 2 MB decompressed payload limit (real PC 0x31: 0x30720 = 198,432 B)
MAX_BASE64_UPLOAD_CHARS = ((MAX_SAVE_FILE_BYTES + 2) // 3) * 4 + 4096


def _decompress_bounded(data: bytes, max_bytes: int, label: str) -> bytes:
    """Decompress a zlib stream with an explicit upper bound to prevent decompression bombs."""
    decomp = zlib.decompressobj()
    out = decomp.decompress(data, max_bytes + 1)
    if len(out) > max_bytes:
        raise ValueError(f"{label} decompressed size exceeds {max_bytes} byte limit")
    tail = decomp.flush()
    if len(out) + len(tail) > max_bytes:
        raise ValueError(f"{label} decompressed size exceeds {max_bytes} byte limit")
    if not decomp.eof:
        raise ValueError(f"{label} zlib stream is truncated or incomplete")
    return out + tail


def read_bounded_file(path, max_bytes: int = MAX_SAVE_FILE_BYTES) -> bytes:
    """Read a file up to max_bytes, rejecting oversized files before reading unboundedly."""
    from pathlib import Path
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Save file not found: {p}")
    size = p.stat().st_size
    if size > max_bytes:
        raise ValueError(f"Save file exceeds {max_bytes // (1024 * 1024)}MB limit ({size} bytes).")
    with open(p, "rb") as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Save file exceeds {max_bytes // (1024 * 1024)}MB limit.")
    return data


def decode_bounded_base64(b64_str: str, max_bytes: int = MAX_SAVE_FILE_BYTES) -> bytes:
    """Decode Base64 upload payload with strict length and character validation."""
    if not isinstance(b64_str, str) or not b64_str:
        raise ValueError("No file content uploaded.")
    stripped = "".join(b64_str.split())
    max_chars = ((max_bytes + 2) // 3) * 4
    if len(stripped) > max_chars:
        raise ValueError(f"Uploaded save exceeds {max_bytes // (1024 * 1024)}MB limit.")
    try:
        raw_bytes = base64.b64decode(stripped, validate=True)
    except Exception as e:
        raise ValueError(f"Invalid Base64 upload payload: {e}") from e
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"Uploaded save exceeds {max_bytes // (1024 * 1024)}MB limit.")
    return raw_bytes


def align_offset(offset: int, alignment: int = 16) -> int:
    """Align offset to nearest multiple of alignment."""
    return (offset + (alignment - 1)) & ~(alignment - 1)


def aes_decrypt(ciphertext: bytes, iv: bytes, key: bytes = P5R_CRYPT_KEY) -> bytes:
    """Decrypt buffer using AES-256-CBC."""
    if HAS_PYCRYPTODOME:
        cipher = AES.new(key, AES.MODE_CBC, iv)
        return cipher.decrypt(ciphertext)
    elif HAS_CRYPTOGRAPHY:
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        return decryptor.update(ciphertext) + decryptor.finalize()
    else:
        raise RuntimeError("Missing AES library. Install pycryptodome (`pip install pycryptodome`) or cryptography.")


def aes_encrypt(plaintext: bytes, iv: bytes, key: bytes = P5R_CRYPT_KEY) -> bytes:
    """Encrypt buffer using AES-256-CBC with 16-byte PKCS#7 / zero padding."""
    pad_len = 16 - (len(plaintext) % 16)
    if pad_len != 16:
        plaintext += b"\x00" * pad_len

    if HAS_PYCRYPTODOME:
        cipher = AES.new(key, AES.MODE_CBC, iv)
        return cipher.encrypt(plaintext)
    elif HAS_CRYPTOGRAPHY:
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        encryptor = cipher.encryptor()
        return encryptor.update(plaintext) + encryptor.finalize()
    else:
        raise RuntimeError("Missing AES library. Install pycryptodome (`pip install pycryptodome`) or cryptography.")


class SaveContainer:
    """
    Represents the binary container layer of a P5R PC save file.
    Magic: 'DATA' (4 bytes)
    File CRC: u32
    Timestamp: u32
    Flags: u32 (Bit 31 set if AES encrypted)
    IV: 16 bytes
    Header/Data block sizes, flags, and inner CRC
    """

    def __init__(self):
        self.file_magic = b"DATA"
        self.file_crc = 0
        self.file_timestamp = 0
        self.file_flags = 0x80000000  # Default: AES encrypted flag set
        self.file_iv = b"\x00" * 16

        self.header_size = 0x1D0
        self.header_size_comp = 0
        self.data_size = 0x30720
        self.data_size_comp = 0
        self.save_flags = 0x02110600

        self.data_crc = 0

        self.header_bytes = b""
        self.data_bytes = b""

    def unpack_raw(self, buffer: bytes, strict_crc: bool = False) -> bool:
        """Unpack, decrypt, and decompress raw save bytes.
        
        If strict_crc is True, raises ValueError immediately on outer or inner CRC
        mismatch or corrupt length boundaries rather than only logging warnings.
        """
        if len(buffer) > MAX_SAVE_FILE_BYTES:
            raise ValueError(f"Save file buffer exceeds {MAX_SAVE_FILE_BYTES} byte limit (got {len(buffer)})")
        if len(buffer) < 0x34:
            raise ValueError(f"Save file buffer too small (< 0x34 bytes: got {len(buffer)})")

        self.file_magic, self.file_crc, self.file_timestamp, self.file_flags = struct.unpack("<4s3I", buffer[:0x10])
        self.file_iv = buffer[0x10:0x20]

        if self.file_magic != b"DATA":
            raise ValueError(f"Invalid save magic header: {self.file_magic} (expected b'DATA')")

        # Validate outer file CRC
        computed_file_crc = calc_crc(buffer[0x8:])
        if computed_file_crc != self.file_crc:
            msg = f"Outer File CRC mismatch: Header 0x{self.file_crc:08X} vs Calculated 0x{computed_file_crc:08X}"
            if strict_crc:
                raise ValueError(msg)
            print(f"[Warning] {msg}")

        buffer_dec = buffer
        if self.file_flags & (1 << 31):
            encrypted_payload = buffer[0x20:]
            if len(encrypted_payload) % 16 != 0:
                raise ValueError(f"Encrypted payload length {len(encrypted_payload)} is not 16-byte aligned")
            decrypted_payload = aes_decrypt(encrypted_payload, self.file_iv)
            buffer_dec = buffer[:0x20] + decrypted_payload

        if len(buffer_dec) < 0x40:
            raise ValueError(f"Decrypted save container too small (< 0x40 bytes: got {len(buffer_dec)})")

        (
            self.header_size,
            self.header_size_comp,
            self.data_size,
            self.data_size_comp,
            self.save_flags,
            self.data_crc,
        ) = struct.unpack("<HHIIII", buffer_dec[0x20:0x34])

        # Header extraction with declared-length and bounds validation
        if self.save_flags & 1:
            if self.header_size_comp <= 0x40 or self.header_size_comp > len(buffer_dec):
                raise ValueError(
                    f"Malformed compressed header bounds: header_size_comp=0x{self.header_size_comp:X}, container=0x{len(buffer_dec):X}"
                )
            raw_header = buffer_dec[0x40:self.header_size_comp]
            self.header_bytes = _decompress_bounded(raw_header, MAX_HEADER_DECOMPRESSED_BYTES, "Header")
            if self.header_size != 0x40 + len(self.header_bytes):
                raise ValueError(
                    f"Declared header_size (0x{self.header_size:X}) does not match decompressed length (0x{0x40 + len(self.header_bytes):X})"
                )
            data_offset = self.header_size_comp
        else:
            if self.header_size < 0x40 or self.header_size > len(buffer_dec):
                raise ValueError(
                    f"Malformed uncompressed header bounds: header_size=0x{self.header_size:X}, container=0x{len(buffer_dec):X}"
                )
            self.header_bytes = buffer_dec[0x40:self.header_size]
            data_offset = self.header_size

        data_offset = align_offset(data_offset, 16)

        # Data block extraction with declared-length and bounds validation
        if self.save_flags & 2:
            if self.data_size_comp == 0 or data_offset + self.data_size_comp > len(buffer_dec):
                raise ValueError(
                    f"Malformed compressed data bounds: offset=0x{data_offset:X}, size_comp=0x{self.data_size_comp:X}, container=0x{len(buffer_dec):X}"
                )
            raw_data = buffer_dec[data_offset:data_offset + self.data_size_comp]
            self.data_bytes = _decompress_bounded(raw_data, MAX_DATA_DECOMPRESSED_BYTES, "Data")
            if len(self.data_bytes) != self.data_size:
                raise ValueError(
                    f"Declared data_size (0x{self.data_size:X}) does not match decompressed length (0x{len(self.data_bytes):X})"
                )
        else:
            if data_offset + self.data_size > len(buffer_dec):
                raise ValueError(
                    f"Malformed uncompressed data bounds: offset=0x{data_offset:X}, data_size=0x{self.data_size:X}, container=0x{len(buffer_dec):X}"
                )
            self.data_bytes = buffer_dec[data_offset:data_offset + self.data_size]

        # Inner Data CRC Check
        computed_data_crc = calc_crc(self.data_bytes)
        if computed_data_crc != self.data_crc:
            msg = f"Inner Data CRC mismatch: Header 0x{self.data_crc:08X} vs Calculated 0x{computed_data_crc:08X}"
            if strict_crc:
                raise ValueError(msg)
            print(f"[Warning] {msg}")

        return True

    def pack_raw(self, compress: bool = True, encrypt: bool = True) -> bytes:
        """Pack, compress, encrypt, and resign save file bytes."""
        if not self.data_bytes:
            raise ValueError("Cannot pack save container with empty data_bytes")

        # 1. Compute Inner Data CRC
        self.data_crc = calc_crc(self.data_bytes)

        # 2. Header processing & zlib compression
        header_payload = self.header_bytes
        self.header_size = 0x40 + len(header_payload)
        self.header_size_comp = 0
        hs = self.header_size

        save_flags = self.save_flags
        if compress:
            compressed_header = zlib.compress(header_payload, 9)
            save_flags |= 1
            self.header_size_comp = 0x40 + len(compressed_header)
            hs = self.header_size_comp
            header_payload = compressed_header
        else:
            save_flags &= ~1

        # 3. Data processing & zlib compression
        data_payload = self.data_bytes
        self.data_size = len(data_payload)
        self.data_size_comp = 0
        ds = self.data_size

        if compress:
            compressed_data = zlib.compress(data_payload, 9)
            save_flags |= 2
            self.data_size_comp = len(compressed_data)
            ds = self.data_size_comp
            data_payload = compressed_data
        else:
            save_flags &= ~2

        # 4. Construct unencrypted payload buffer
        meta_block = struct.pack(
            "<HHIIII 12x",
            self.header_size,
            self.header_size_comp,
            self.data_size,
            self.data_size_comp,
            save_flags,
            self.data_crc,
        )

        header_aligned_len = align_offset(hs, 16) - 0x40
        data_aligned_len = align_offset(ds, 16)

        unencrypted_body = meta_block + header_payload.ljust(header_aligned_len, b"\x00") + data_payload.ljust(data_aligned_len, b"\x00")

        # 5. Encryption & IV generation
        flags = self.file_flags
        iv = b"\x00" * 16
        if encrypt:
            flags |= 1 << 31
            iv = secrets.token_bytes(16)
            encrypted_body = aes_encrypt(unencrypted_body, iv)
        else:
            flags &= ~(1 << 31)
            encrypted_body = unencrypted_body

        timestamp = self.file_timestamp if self.file_timestamp > 0 else 1700000000
        header_block = struct.pack("<II16s", timestamp, flags, iv)

        # 6. Compute Outer File CRC
        full_payload_for_crc = header_block + encrypted_body
        self.file_crc = calc_crc(full_payload_for_crc)

        return struct.pack("<4sI", self.file_magic, self.file_crc) + full_payload_for_crc
