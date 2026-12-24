"""Hardware-accelerated OpenSSL (libcrypto) AES-256-CTR seekable stream cipher and AES-256-GCM key wrapping."""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import hmac
import secrets
import struct
from collections.abc import Iterator
from pathlib import Path

def _load_libcrypto() -> ctypes.CDLL:
    """Load OpenSSL libcrypto across Alpine musl, Debian/Ubuntu glibc, macOS and BSD without ldconfig."""
    candidates: list[str] = [
        "libcrypto.so.3",
        "/lib/libcrypto.so.3",
        "/usr/lib/libcrypto.so.3",
        "libcrypto.so.1.1",
        "libcrypto.so",
    ]
    discovered = ctypes.util.find_library("crypto")
    if discovered and discovered not in candidates:
        candidates.append(discovered)
    for name in candidates:
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise RuntimeError("OpenSSL libcrypto shared library not found on system")


_libcrypto = _load_libcrypto()

_libcrypto.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
_libcrypto.EVP_CIPHER_CTX_new.argtypes = []
_libcrypto.EVP_CIPHER_CTX_free.restype = None
_libcrypto.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]

_libcrypto.EVP_aes_256_ctr.restype = ctypes.c_void_p
_libcrypto.EVP_aes_256_ctr.argtypes = []
_libcrypto.EVP_aes_256_gcm.restype = ctypes.c_void_p
_libcrypto.EVP_aes_256_gcm.argtypes = []

_libcrypto.EVP_CipherInit_ex.restype = ctypes.c_int
_libcrypto.EVP_CipherInit_ex.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_int,
]
_libcrypto.EVP_CipherUpdate.restype = ctypes.c_int
_libcrypto.EVP_CipherUpdate.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_int),
    ctypes.c_char_p,
    ctypes.c_int,
]
_libcrypto.EVP_CipherFinal_ex.restype = ctypes.c_int
_libcrypto.EVP_CipherFinal_ex.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_int),
]
_libcrypto.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
_libcrypto.EVP_CIPHER_CTX_ctrl.argtypes = [
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_void_p,
]

EVP_CTRL_GCM_SET_IVLEN = 0x09
EVP_CTRL_GCM_GET_TAG = 0x10
EVP_CTRL_GCM_SET_TAG = 0x11

AES_BLOCK_BYTES = 16
GCM_NONCE_BYTES = 12
GCM_TAG_BYTES = 16


class VaultCryptoError(Exception):
    """Raised when OpenSSL cipher initialization or GCM authentication fails."""


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 key derivation."""
    prk = hmac.new(salt if salt else b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return bytes(okm[:length])


def derive_blob_cek_and_iv_prefix(master_secret: str, delivery_sha256: str) -> tuple[bytes, bytes]:
    """Derive a deterministic 32-byte Content Encryption Key and 8-byte CTR IV prefix for an AudioBlob."""
    ikm = master_secret.encode("utf-8")
    salt = bytes.fromhex(delivery_sha256)
    cek = hkdf_sha256(ikm, salt, b"bsh-vault-cek-v1", length=32)
    iv_prefix = hkdf_sha256(ikm, salt, b"bsh-vault-iv-v1", length=8)
    return cek, iv_prefix


def derive_device_wrapping_key(
    master_secret: str,
    device_id: str,
    device_salt_hex: str,
    user_id: str,
) -> bytes:
    """Derive a unique 32-byte Device Wrapping Key (DWK) bound to a registered mobile device."""
    ikm = master_secret.encode("utf-8")
    salt = bytes.fromhex(device_salt_hex)
    info = f"bsh-device-dwk-v1:{user_id}:{device_id}".encode("utf-8")
    return hkdf_sha256(ikm, salt, info, length=32)


def compute_opaque_vault_filename(device_wrapping_key: bytes, delivery_sha256: str) -> str:
    """Compute a 32-hex extensionless opaque filename unrecognizable by file scanners on Android."""
    return hmac.new(device_wrapping_key, delivery_sha256.encode("ascii"), hashlib.sha256).hexdigest()[:32]


def build_ctr_iv_for_offset(iv_prefix_8: bytes, byte_offset: int) -> tuple[bytes, int]:
    """Build the 16-byte big-endian counter IV for arbitrary byte_offset and return (iv_16, intra_block_skip)."""
    if len(iv_prefix_8) != 8:
        raise VaultCryptoError("CTR IV prefix must be 8 bytes")
    if byte_offset < 0:
        raise VaultCryptoError("Negative byte offset")
    block_index = byte_offset // AES_BLOCK_BYTES
    intra_skip = byte_offset % AES_BLOCK_BYTES
    return iv_prefix_8 + struct.pack(">Q", block_index), intra_skip


def aes256_ctr_transform_at_offset(
    key_32: bytes,
    iv_prefix_8: bytes,
    data: bytes,
    byte_offset: int = 0,
) -> bytes:
    """Encrypt or decrypt an in-memory buffer with AES-256-CTR starting at any arbitrary byte_offset."""
    if len(key_32) != 32:
        raise VaultCryptoError("AES-256-CTR requires a 32-byte key")
    if not data:
        return b""
    iv_16, skip = build_ctr_iv_for_offset(iv_prefix_8, byte_offset)
    ctx = _libcrypto.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultCryptoError("Failed allocating EVP_CIPHER_CTX")
    try:
        rc = _libcrypto.EVP_CipherInit_ex(ctx, _libcrypto.EVP_aes_256_ctr(), None, key_32, iv_16, 1)
        if rc != 1:
            raise VaultCryptoError("EVP_CipherInit_ex failed for AES-256-CTR")
        out_len = ctypes.c_int(0)
        if skip > 0:
            lead = ctypes.create_string_buffer(skip)
            if _libcrypto.EVP_CipherUpdate(ctx, lead, ctypes.byref(out_len), b"\x00" * skip, skip) != 1:
                raise VaultCryptoError("CTR lead-in alignment failed")
        out_buf = ctypes.create_string_buffer(len(data) + AES_BLOCK_BYTES)
        if _libcrypto.EVP_CipherUpdate(ctx, out_buf, ctypes.byref(out_len), data, len(data)) != 1:
            raise VaultCryptoError("EVP_CipherUpdate failed")
        produced = out_len.value
        tail_len = ctypes.c_int(0)
        tail_buf = ctypes.create_string_buffer(AES_BLOCK_BYTES)
        if _libcrypto.EVP_CipherFinal_ex(ctx, tail_buf, ctypes.byref(tail_len)) != 1:
            raise VaultCryptoError("EVP_CipherFinal_ex failed")
        return out_buf.raw[:produced] + tail_buf.raw[: tail_len.value]
    finally:
        _libcrypto.EVP_CIPHER_CTX_free(ctx)


def stream_encrypted_file_range(
    path: Path,
    *,
    key_32: bytes,
    iv_prefix_8: bytes,
    start_byte: int,
    end_byte: int,
    chunk_size: int = 64 * 1024,
) -> Iterator[bytes]:
    """Stream bytes [start_byte..end_byte] inclusive of a file encrypted on the fly with seekable AES-256-CTR."""
    if len(key_32) != 32:
        raise VaultCryptoError("AES-256-CTR requires a 32-byte key")
    remaining = end_byte - start_byte + 1
    if remaining <= 0:
        return

    iv_16, skip = build_ctr_iv_for_offset(iv_prefix_8, start_byte)
    ctx = _libcrypto.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultCryptoError("Failed allocating EVP_CIPHER_CTX")
    try:
        if _libcrypto.EVP_CipherInit_ex(ctx, _libcrypto.EVP_aes_256_ctr(), None, key_32, iv_16, 1) != 1:
            raise VaultCryptoError("EVP_CipherInit_ex failed")
        out_len = ctypes.c_int(0)
        if skip > 0:
            lead = ctypes.create_string_buffer(skip)
            if _libcrypto.EVP_CipherUpdate(ctx, lead, ctypes.byref(out_len), b"\x00" * skip, skip) != 1:
                raise VaultCryptoError("CTR lead-in alignment failed")

        out_buf = ctypes.create_string_buffer(chunk_size + AES_BLOCK_BYTES)
        with path.open("rb") as handle:
            handle.seek(start_byte)
            while remaining > 0:
                to_read = min(chunk_size, remaining)
                plain = handle.read(to_read)
                if not plain:
                    break
                remaining -= len(plain)
                if _libcrypto.EVP_CipherUpdate(ctx, out_buf, ctypes.byref(out_len), plain, len(plain)) != 1:
                    raise VaultCryptoError("EVP_CipherUpdate stream failed")
                yield out_buf.raw[: out_len.value]
    finally:
        _libcrypto.EVP_CIPHER_CTX_free(ctx)


def aes256_gcm_wrap(wrapping_key_32: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """Wrap key material with AES-256-GCM returning (nonce_12 || ciphertext || tag_16)."""
    if len(wrapping_key_32) != 32:
        raise VaultCryptoError("AES-256-GCM requires a 32-byte key")
    nonce = secrets.token_bytes(GCM_NONCE_BYTES)
    ctx = _libcrypto.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultCryptoError("Failed allocating EVP_CIPHER_CTX")
    try:
        if _libcrypto.EVP_CipherInit_ex(ctx, _libcrypto.EVP_aes_256_gcm(), None, None, None, 1) != 1:
            raise VaultCryptoError("GCM init failed")
        if _libcrypto.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, GCM_NONCE_BYTES, None) != 1:
            raise VaultCryptoError("GCM set IV length failed")
        if _libcrypto.EVP_CipherInit_ex(ctx, None, None, wrapping_key_32, nonce, 1) != 1:
            raise VaultCryptoError("GCM key/nonce init failed")
        out_len = ctypes.c_int(0)
        if aad:
            if _libcrypto.EVP_CipherUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad)) != 1:
                raise VaultCryptoError("GCM AAD update failed")
        out_buf = ctypes.create_string_buffer(len(plaintext) + AES_BLOCK_BYTES)
        if _libcrypto.EVP_CipherUpdate(ctx, out_buf, ctypes.byref(out_len), plaintext, len(plaintext)) != 1:
            raise VaultCryptoError("GCM encrypt failed")
        ct_len = out_len.value
        final_len = ctypes.c_int(0)
        final_buf = ctypes.create_string_buffer(AES_BLOCK_BYTES)
        if _libcrypto.EVP_CipherFinal_ex(ctx, final_buf, ctypes.byref(final_len)) != 1:
            raise VaultCryptoError("GCM finalize failed")
        tag_buf = ctypes.create_string_buffer(GCM_TAG_BYTES)
        if _libcrypto.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, GCM_TAG_BYTES, tag_buf) != 1:
            raise VaultCryptoError("GCM get tag failed")
        return nonce + out_buf.raw[:ct_len] + final_buf.raw[: final_len.value] + tag_buf.raw
    finally:
        _libcrypto.EVP_CIPHER_CTX_free(ctx)


def aes256_gcm_unwrap(wrapping_key_32: bytes, envelope: bytes, aad: bytes = b"") -> bytes:
    """Authenticate and unwrap an AES-256-GCM envelope (nonce_12 || ciphertext || tag_16)."""
    if len(wrapping_key_32) != 32:
        raise VaultCryptoError("AES-256-GCM requires a 32-byte key")
    if len(envelope) < GCM_NONCE_BYTES + GCM_TAG_BYTES:
        raise VaultCryptoError("Truncated AES-256-GCM envelope")
    nonce = envelope[:GCM_NONCE_BYTES]
    tag = envelope[-GCM_TAG_BYTES:]
    ciphertext = envelope[GCM_NONCE_BYTES:-GCM_TAG_BYTES]

    ctx = _libcrypto.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultCryptoError("Failed allocating EVP_CIPHER_CTX")
    try:
        if _libcrypto.EVP_CipherInit_ex(ctx, _libcrypto.EVP_aes_256_gcm(), None, None, None, 0) != 1:
            raise VaultCryptoError("GCM decrypt init failed")
        if _libcrypto.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, GCM_NONCE_BYTES, None) != 1:
            raise VaultCryptoError("GCM set IV length failed")
        if _libcrypto.EVP_CipherInit_ex(ctx, None, None, wrapping_key_32, nonce, 0) != 1:
            raise VaultCryptoError("GCM key/nonce decrypt init failed")
        out_len = ctypes.c_int(0)
        if aad:
            if _libcrypto.EVP_CipherUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad)) != 1:
                raise VaultCryptoError("GCM AAD verify update failed")
        out_buf = ctypes.create_string_buffer(len(ciphertext) + AES_BLOCK_BYTES)
        if ciphertext:
            if _libcrypto.EVP_CipherUpdate(ctx, out_buf, ctypes.byref(out_len), ciphertext, len(ciphertext)) != 1:
                raise VaultCryptoError("GCM decrypt update failed")
        pt_len = out_len.value
        tag_buf = ctypes.create_string_buffer(tag, GCM_TAG_BYTES)
        if _libcrypto.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, GCM_TAG_BYTES, tag_buf) != 1:
            raise VaultCryptoError("GCM set expected tag failed")
        final_len = ctypes.c_int(0)
        final_buf = ctypes.create_string_buffer(AES_BLOCK_BYTES)
        if _libcrypto.EVP_CipherFinal_ex(ctx, final_buf, ctypes.byref(final_len)) != 1:
            raise VaultCryptoError("GCM authentication tag mismatch")
        return out_buf.raw[:pt_len] + final_buf.raw[: final_len.value]
    finally:
        _libcrypto.EVP_CIPHER_CTX_free(ctx)
