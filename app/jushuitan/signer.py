"""Jushuitan Open API request signing utilities."""

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any


def sign_params(params: Mapping[str, Any], app_secret: str) -> str:
    """Compute the Jushuitan MD5 signature for a parameter mapping.

    Algorithm:
    1. Exclude the ``sign`` key and any entries whose value is ``None``.
    2. Sort remaining keys in ASCII ascending order.
    3. Concatenate ``f"{key}{value}"`` without separators or URL-encoding.
    4. Prepend ``app_secret`` at the head only and return lowercase 32-char hex MD5.
    """
    filtered = {
        key: value
        for key, value in params.items()
        if key != "sign" and value is not None
    }
    sorted_parts = "".join(f"{key}{filtered[key]}" for key in sorted(filtered))
    raw = f"{app_secret}{sorted_parts}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def verify_signature(
    params: Mapping[str, Any],
    app_secret: str,
    expected_sign: str,
) -> bool:
    """Verify a Jushuitan signature using constant-time comparison."""
    computed = sign_params(params, app_secret)
    return hmac.compare_digest(computed, expected_sign)
