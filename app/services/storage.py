"""Encrypted-at-rest file storage for uploads (Fernet / AES-128-CBC + HMAC).

Reads auto-detect the encryption marker, so toggling the setting never corrupts
or orphans existing files. The key comes from config (env var or protected
keyfile in the data dir).

Documented in: docs/architecture/secrets-and-crypto.md
"""

from cryptography.fernet import Fernet, InvalidToken

from app import config
from app.services import settings

_MAGIC = b"LSENC1:"
# #1142: the envelope a blob store writes. The plaintext inside the Fernet token starts with
# the blob key it was written under (2-byte length + key), so a storage principal without
# ENCRYPTION_KEY cannot copy one tenant's ciphertext over another's object.
_MAGIC2 = b"LSENC2:"


def _fernet() -> Fernet:
    return Fernet(config.ENCRYPTION_KEY.encode())


def enabled() -> bool:
    return settings.get("encrypt_uploads") == "1"


def _bind(key: str) -> bytes:
    raw = key.encode("utf-8")
    return len(raw).to_bytes(2, "big") + raw


def encode_at_rest(data: bytes, key: str | None = None) -> bytes:
    """The at-rest envelope: Fernet ciphertext when encrypt_uploads=1, raw bytes otherwise.
    With the blob `key` (both blob store adapters pass it) the envelope is LSENC2, bound to
    that key (#1142); without one it is the path-free LSENC1. The single source of the
    write-path transform, shared byte-for-byte by the disk adapter (via write_upload) and the
    S3 adapter (SPEC-s3-blobstore §4.1): the key is the logical blob key, never a path or an
    object prefix, so a blob still moves between the adapters unchanged."""
    if enabled():
        if key is not None:
            return _MAGIC2 + _fernet().encrypt(_bind(key) + data)
        return _MAGIC + _fernet().encrypt(data)
    return data


def decode_at_rest(data: bytes, key: str | None = None) -> bytes:
    """The read-path auto-detect: decrypt LSENC2/LSENC1-prefixed bytes, pass others through.
    Never orphans a toggled file (the auto-detect invariant). An LSENC2 blob read under a
    `key` other than the one it was written under raises InvalidToken, like tampered
    ciphertext (#1142). Shared by the disk adapter (via read_upload) and the S3 adapter."""
    if data.startswith(_MAGIC2):
        plain = _fernet().decrypt(data[len(_MAGIC2) :])
        n = int.from_bytes(plain[:2], "big")
        if key is not None and plain[2 : 2 + n] != key.encode("utf-8"):
            raise InvalidToken
        return plain[2 + n :]
    if data.startswith(_MAGIC):
        return _fernet().decrypt(data[len(_MAGIC) :])
    return data


def write_upload(path, data: bytes, key: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_at_rest(data, key))


def read_upload(path, key: str | None = None) -> bytes:
    return decode_at_rest(path.read_bytes(), key)
