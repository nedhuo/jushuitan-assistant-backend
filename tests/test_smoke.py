"""Smoke test verifying package importability prior to M1 implementation."""

import app


def test_package_importable() -> None:
    assert app.__doc__ is not None
