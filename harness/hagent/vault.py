"""The vault — the service-secrets store (§3.7).

Exchange keys are NOT here: they live entirely in hummingbot's own
conf/keystore (``hbot connect``); the operator sets ``HBOT_PASSWORD`` in the
environment/.env and the session prefix symlinks the repo's conf. What the
vault keeps is service-level data-API secrets only (e.g. the Loris key).

Storage is the ``"_services"`` block of ``store/venues.json``, with secret
fields sealed:

- **Sealing:** secret fields are stored as ``enc:v1:<base64(nonce||ct)>``
  tokens (AES-256-GCM). The master key resolves non-interactively —
  harness-launched backends can't answer prompts — from
  ``HAGENT_SECRETS_KEY`` (base64 of 32 bytes) or a locally generated
  ``store/.secrets_key`` (0600).
- Read via :func:`venue_config`, written sealed via :func:`save_service`.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_STORE_DIR = Path(__file__).resolve().parents[1] / "store"
_VENUES_PATH = _STORE_DIR / "venues.json"
_KEYFILE = _STORE_DIR / ".secrets_key"

# Sealed fields for service-level config under "_services".
_SERVICE_SECRET_FIELDS: dict[str, set[str]] = {
    "loris": {"api_key"},
}

# ---------------------------------------------------------------------------
# Sealing
# ---------------------------------------------------------------------------

_PREFIX = "enc:v1:"


def _master_key() -> bytes:
    env = os.environ.get("HAGENT_SECRETS_KEY")
    if env:
        key = base64.b64decode(env)
        if len(key) != 32:
            raise ValueError("HAGENT_SECRETS_KEY must be base64 of exactly 32 bytes")
        return key
    if _KEYFILE.exists():
        key = base64.b64decode(_KEYFILE.read_text().strip())
        if len(key) != 32:
            raise ValueError(f"corrupt secrets keyfile {_KEYFILE} (expected 32 bytes)")
        return key
    # First run: generate + persist a fresh key, readable only by this user.
    key = AESGCM.generate_key(bit_length=256)
    _KEYFILE.parent.mkdir(parents=True, exist_ok=True)
    _KEYFILE.write_text(base64.b64encode(key).decode())
    os.chmod(_KEYFILE, 0o600)
    return key


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(_PREFIX)


def encrypt_secret(plaintext: str) -> str:
    """Seal a plaintext secret to an ``enc:v1:`` token."""
    nonce = os.urandom(12)
    ct = AESGCM(_master_key()).encrypt(nonce, plaintext.encode(), None)
    return _PREFIX + base64.b64encode(nonce + ct).decode()


def decrypt_secret(token: str) -> str:
    """Open a sealed token; a plaintext (untagged) value is returned unchanged."""
    if not is_encrypted(token):
        return token
    raw = base64.b64decode(token[len(_PREFIX):])
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_master_key()).decrypt(nonce, ct, None).decode()


# ---------------------------------------------------------------------------
# Store access (service-level config only)
# ---------------------------------------------------------------------------

# Serialized atomic writer for store/venues.json (tmp+rename+fsync).
_WRITE_LOCK = threading.RLock()


def _load_store() -> dict:
    """Read ``store/venues.json``; missing file → empty store."""
    if not _VENUES_PATH.exists():
        return {}
    raw = json.loads(_VENUES_PATH.read_text() or "{}")
    if not isinstance(raw, dict):
        raise ValueError("venues.json root must be an object")
    return raw


def _save_store(data: dict) -> None:
    """Atomically persist the store (tmp+rename+fsync, 0700 dir / 0600 file)."""
    _VENUES_PATH.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(_VENUES_PATH.parent, 0o700)
    tmp = _VENUES_PATH.with_name(
        f".{_VENUES_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _VENUES_PATH)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _decrypted(fields: dict) -> dict:
    return {k: (decrypt_secret(v) if is_encrypted(v) else v) for k, v in fields.items()}


def venue_config(name: str) -> dict:
    """Service-level config with sealed fields decrypted; ``{}`` when absent.

    Reads the reserved ``"_services"`` block (e.g. ``venue_config("loris")``
    → the Loris data-API key). Exchange credentials are hummingbot's
    keystore concern, not the vault's.
    """
    services = _load_store().get("_services", {})
    return _decrypted(dict(services.get(name, {})))


def save_service(name: str, fields: dict) -> dict:
    """Write service-level config under ``"_services"``, sealing its secret
    fields. Returns the stored (sealed) entry."""
    if name not in _SERVICE_SECRET_FIELDS:
        raise ValueError(
            f"unknown service {name!r} (known: {sorted(_SERVICE_SECRET_FIELDS)})"
        )
    with _WRITE_LOCK:
        data = _load_store()
        entry = dict(data.get("_services", {}).get(name, {}))
        secret_fields = _SERVICE_SECRET_FIELDS[name]
        for k, v in fields.items():
            if v is None:
                continue
            entry[k] = (
                encrypt_secret(str(v))
                if (k in secret_fields and not is_encrypted(v))
                else v
            )
        data.setdefault("_services", {})[name] = entry
        _save_store(data)
    return entry
