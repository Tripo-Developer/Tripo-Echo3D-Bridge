"""Ed25519 signatures for the Windows update manifest."""

import base64
import binascii
import json
from pathlib import Path
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def public_key_from_hex(value):
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value or ""):
        raise ValueError("An Ed25519 update public key must be 64 hexadecimal characters")
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(value))


def embedded_public_key():
    return public_key_from_hex(Path(__file__).with_name("update_public_key.hex").read_text(encoding="ascii").strip())


def manifest_bytes(manifest):
    return json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def verify_manifest(signed_manifest, public_key):
    if not isinstance(signed_manifest, dict) or not isinstance(signed_manifest.get("signature"), str):
        raise ValueError("Missing update manifest signature")
    manifest = signed_manifest.copy()
    try:
        signature = base64.b64decode(manifest.pop("signature"), validate=True)
        public_key.verify(signature, manifest_bytes(manifest))
    except (binascii.Error, InvalidSignature) as exc:
        raise ValueError("Invalid update manifest signature") from exc
    return manifest


def load_manifest(raw):
    def unique_fields(pairs):
        fields = {}
        for name, value in pairs:
            if name in fields:
                raise ValueError("Duplicate update manifest field")
            fields[name] = value
        return fields

    return json.loads(raw, object_pairs_hook=unique_fields)
