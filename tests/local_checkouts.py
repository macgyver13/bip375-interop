from __future__ import annotations

from pathlib import Path

from sp_interop.core.config import load_config

_CONFIG = Path(__file__).resolve().parents[1] / "interop.yaml"


def local_checkout(name: str) -> Path | None:
    """The path interop.yaml gives checkout ``name``, or None when it has none."""

    if not _CONFIG.is_file():
        return None
    checkout = load_config(_CONFIG).checkouts.get(name)
    return checkout.path if checkout else None
