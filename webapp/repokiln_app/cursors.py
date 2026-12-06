import base64
import hashlib
import hmac
import json
from fastapi import HTTPException


def encode(secret, scope, actor, filters, last):
    data = json.dumps(
        {"scope": scope, "actor": actor, "filters": filters, "last": last},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(
        secret.encode(), b"repokiln-cursor-v1" + data, hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(signature + data).decode().rstrip("=")


def decode(secret, cursor, scope, actor, filters):
    try:
        if len(cursor) > 4096:
            raise ValueError()
        value = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        signature, data = value[:32], value[32:]
        expected = hmac.new(
            secret.encode(), b"repokiln-cursor-v1" + data, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        result = json.loads(data)
        if (
            result["scope"] != scope
            or result["actor"] != actor
            or result["filters"] != filters
        ):
            raise ValueError()
        return result["last"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, "Invalid or incompatible pagination cursor") from None
