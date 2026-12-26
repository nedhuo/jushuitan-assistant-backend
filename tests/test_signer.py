"""Unit tests for Jushuitan request signing and async token bucket rate limiting."""

import asyncio
import hashlib
import time
from urllib.parse import quote

import pytest

from app.jushuitan import AsyncTokenBucket, sign_params, verify_signature

OFFICIAL_APP_SECRET = "e9c5ca33fecb404b8e6cdbd0ef4a6d25"
OFFICIAL_EXPECTED_SIGN = "395f5a78b446be465ac03a02491296c7"
OFFICIAL_PARAMS = {
    "app_key": "5b53060f23d84ddf9703056e84fa5a2d",
    "access_token": "d7b01bf0842a4742a9450e21ffd95f60",
    "timestamp": "1639128407",
    "version": "2",
    "charset": "utf-8",
    "biz": '{"page_index":"1","page_size":"100","nicks":["老板"]}',
}


def test_sign_params_matches_official_vector() -> None:
    sign = sign_params(OFFICIAL_PARAMS, OFFICIAL_APP_SECRET)
    assert sign == OFFICIAL_EXPECTED_SIGN
    assert len(sign) == 32
    assert sign == sign.lower()


def test_sign_params_ignores_existing_sign_and_none_values() -> None:
    params = {
        **OFFICIAL_PARAMS,
        "sign": "should_be_ignored",
        "optional_field": None,
    }
    original_snapshot = dict(params)

    assert sign_params(params, OFFICIAL_APP_SECRET) == OFFICIAL_EXPECTED_SIGN
    assert params == original_snapshot


def test_verify_signature_true_and_false_cases() -> None:
    assert verify_signature(OFFICIAL_PARAMS, OFFICIAL_APP_SECRET, OFFICIAL_EXPECTED_SIGN) is True
    assert (
        verify_signature(
            {**OFFICIAL_PARAMS, "sign": "stale_sign"},
            OFFICIAL_APP_SECRET,
            OFFICIAL_EXPECTED_SIGN,
        )
        is True
    )
    assert verify_signature(OFFICIAL_PARAMS, OFFICIAL_APP_SECRET, "0" * 32) is False
    assert (
        verify_signature(OFFICIAL_PARAMS, OFFICIAL_APP_SECRET, OFFICIAL_EXPECTED_SIGN.upper())
        is False
    )
    assert verify_signature(OFFICIAL_PARAMS, "wrong_secret", OFFICIAL_EXPECTED_SIGN) is False
    assert (
        verify_signature(
            {**OFFICIAL_PARAMS, "timestamp": "1639128408"},
            OFFICIAL_APP_SECRET,
            OFFICIAL_EXPECTED_SIGN,
        )
        is False
    )


def test_sign_params_keeps_raw_utf8_chinese_without_url_encoding() -> None:
    params = {
        "charset": "utf-8",
        "biz": '{"remark":"加急发货，不要延迟！"}',
        "app_key": "demo_key",
    }
    secret = "demo_secret"

    expected_raw = (
        f'{secret}app_keydemo_keybiz{{"remark":"加急发货，不要延迟！"}}charsetutf-8'
    )
    expected_sign = hashlib.md5(expected_raw.encode("utf-8")).hexdigest()

    url_encoded_raw = (
        f"{secret}app_keydemo_keybiz{quote(params['biz'], safe='')}charsetutf-8"
    )
    url_encoded_sign = hashlib.md5(url_encoded_raw.encode("utf-8")).hexdigest()

    actual_sign = sign_params(params, secret)
    assert actual_sign == expected_sign
    assert actual_sign != url_encoded_sign


def test_token_bucket_validation_and_default_capacity() -> None:
    default_bucket = AsyncTokenBucket()
    assert default_bucket.rate_per_second == 4.0
    assert default_bucket.capacity == 4.0

    low_rate_bucket = AsyncTokenBucket(rate_per_second=0.5)
    assert low_rate_bucket.capacity == 1.0

    with pytest.raises(ValueError):
        AsyncTokenBucket(rate_per_second=0)
    with pytest.raises(ValueError):
        AsyncTokenBucket(rate_per_second=-2.0)
    with pytest.raises(ValueError):
        AsyncTokenBucket(rate_per_second=4.0, capacity=0)


async def test_token_bucket_acquire_validation() -> None:
    bucket = AsyncTokenBucket(rate_per_second=10.0, capacity=2.0)

    with pytest.raises(ValueError):
        await bucket.acquire(0)
    with pytest.raises(ValueError):
        await bucket.acquire(-1.0)
    with pytest.raises(ValueError):
        await bucket.acquire(3.0)


async def test_token_bucket_burst_and_concurrent_throttling() -> None:
    # Capacity 2 allows 2 immediate burst tokens; 3 more tokens at 50 req/s need >= 0.06s.
    bucket = AsyncTokenBucket(rate_per_second=50.0, capacity=2.0)

    start = time.monotonic()
    completion_times: list[float] = []

    async def worker() -> None:
        await bucket.acquire()
        completion_times.append(time.monotonic() - start)

    await asyncio.gather(*(worker() for _ in range(5)))
    completion_times.sort()

    # First 2 acquisitions should come from the initial burst almost immediately.
    assert completion_times[0] < 0.02
    assert completion_times[1] < 0.02

    # Subsequent 3 acquisitions must be paced by rate_per_second (3 / 50 = 0.06s).
    assert completion_times[-1] >= 0.055
    assert completion_times[-1] < 0.3
