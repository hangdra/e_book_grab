"""Explicit experimental ESB1 validation receipts (no default trust key).

SHA from the same HTTP endpoint alone is not authentication. A verifying
receiver must be configured independently with the same secret >=32 bytes.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
from urllib.parse import urlsplit
import re

PROTOCOL="reader-pool-shard-proof-v1"
_FIELDS=("protocol","book_id","book_md5","revision","variant","package_id","bytes","sha256",
         "pack_ids","missing","selected")
_SCHEMA={"application_id":0x45534231,"user_version":1,"page_size":4096}
_SHA=re.compile(r"[0-9a-f]{64}")


def validate_key(key):
    if not isinstance(key,bytes) or len(key)<32:
        raise ValueError("experimental shard proof requires independently configured >=32 byte key")


def _payload(prepared,manifest_sha256):
    if not isinstance(manifest_sha256,str) or not _SHA.fullmatch(manifest_sha256):
        raise ValueError("invalid shard proof manifest SHA")
    if not isinstance(prepared,dict) or prepared.get("protocol")!="reader-pool-shard-v1":
        raise ValueError("invalid shard proof receipt")
    fields={field:prepared[field] for field in _FIELDS}
    fields["shard_protocol"]=fields.pop("protocol")
    if "catalog_sha256" in prepared:fields["catalog_sha256"]=prepared["catalog_sha256"]
    return dict(fields,protocol=PROTOCOL,manifest_sha256=manifest_sha256,**_SCHEMA)


def _signature(payload,key):
    validate_key(key)
    raw=json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    return hmac.new(key,raw,hashlib.sha256).hexdigest()


def sign_receipt(prepared,manifest_sha256,key):
    payload=_payload(prepared,manifest_sha256)
    return {"payload":payload,"hmac_sha256":_signature(payload,key)}


def verify_receipt(prepared,key):
    validate_key(key)
    proof=prepared.get("proof") if isinstance(prepared,dict) else None
    if not isinstance(proof,dict) or set(proof)!={"payload","hmac_sha256"}:
        raise ValueError("missing or malformed shard validation proof")
    payload=proof["payload"];signature=proof["hmac_sha256"]
    if not isinstance(payload,dict) or not isinstance(signature,str) or not _SHA.fullmatch(signature):
        raise ValueError("malformed shard validation proof")
    try:expected=_payload(prepared,payload.get("manifest_sha256"))
    except (KeyError,TypeError) as exc:raise ValueError("incomplete shard validation receipt") from exc
    if payload!=expected or not hmac.compare_digest(signature,_signature(expected,key)):
        raise ValueError("shard validation proof authentication or binding failed")
    return expected


def _key_hex(value):
    if not isinstance(value,str) or not _SHA.fullmatch(value):
        raise ValueError("invalid configured shard key (expected 64 lowercase hex characters)")
    return bytes.fromhex(value)


def source_key():
    """An explicitly provisioned local signing key, never a request field."""
    value=os.environ.get("EBOOK_POOL_SHARD_SIGNING_KEY_HEX")
    return _key_hex(value) if value else None


def _origin(base):
    u=urlsplit(str(base))
    if (u.scheme not in ("http","https") or not u.hostname or u.username or u.password
            or u.query or u.fragment or u.path not in ("","/")):
        raise ValueError("invalid trusted shard origin")
    host=u.hostname.lower()
    if ":" in host:host="["+host+"]"
    return f"{u.scheme}://{host}:{u.port or (443 if u.scheme=='https' else 80)}"


def trusted_key(base):
    """Trust is explicitly keyed to the exact scheme/host/port, not global."""
    value=os.environ.get("EBOOK_POOL_SHARD_TRUST_JSON")
    if not value:return None
    try:data=json.loads(value)
    except ValueError as exc:raise ValueError("invalid shard trust configuration") from exc
    if not isinstance(data,dict):raise ValueError("invalid shard trust configuration")
    keys={}
    for origin,raw in data.items():
        canonical=_origin(origin)
        if canonical in keys:raise ValueError("duplicate shard trust origin")
        keys[canonical]=_key_hex(raw)
    return keys.get(_origin(base))
