"""Backward-compatible shim for ``app.cli.dev_seed``."""

from __future__ import annotations

from app.cli.dev_seed import main, seed_dev_data

__all__ = ["main", "seed_dev_data"]

if __name__ == "__main__":
    raise SystemExit(main())
