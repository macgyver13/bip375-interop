"""Silent Payment receiver wallets with private scan keys, from published test seeds.

The private keys here are public test material. ``recipient-a`` and ``recipient-b``
are the old harness's pubkey-only recipients: still valid outputs, but nobody can
scan for them.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.core.invariants import recipient_keys

SCAN_PATH = "m/352'/1'/0'/1'/0"
SPEND_PATH = "m/352'/1'/0'/0'/0"
_SEEDS = {"rcpt-1": "test-c", "rcpt-2": "jade-single"}
_LEGACY = ("recipient-a", "recipient-b")
MAX_LABEL = 0xFFFFFFFF


@dataclass(frozen=True)
class Recipient:
    id: str
    scan_sk: bytes | None
    scan_pk: bytes
    spend_pk: bytes

    @property
    def scannable(self) -> bool:
        return self.scan_sk is not None


def known_recipient_ids() -> tuple[str, ...]:
    return (*_SEEDS, *_LEGACY)


def recipient_seed_id(recipient_id: str) -> str:
    """The published test seed whose wallet is ``recipient_id`` (its spend key owner)."""

    if recipient_id not in _SEEDS:
        raise ConfigurationError(f"recipient {recipient_id!r} has no wallet seed to spend from")
    return _SEEDS[recipient_id]


@lru_cache(maxsize=None)
def recipient(recipient_id: str) -> Recipient:
    if recipient_id in _LEGACY:
        scan, spend = recipient_keys(recipient_id)
        return Recipient(recipient_id, None, scan, spend)
    seed_id = _SEEDS.get(recipient_id)
    if seed_id is None:
        raise ConfigurationError(f"unknown recipient {recipient_id!r}")

    from embit import bip32, bip39

    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for(seed_id)))
    scan = root.derive(SCAN_PATH)
    spend = root.derive(SPEND_PATH)
    return Recipient(recipient_id, scan.key.secret, scan.get_public_key().sec(),
                     spend.get_public_key().sec())


def labeled_spend_pk(recipient_id: str, label: int | None) -> bytes:
    """The spend key a sender pays to: B_spend, or B_m for BIP-352 label ``m``."""

    item = recipient(recipient_id)
    if label is None:
        return item.spend_pk
    if not item.scannable:
        raise ConfigurationError(f"recipient {recipient_id!r} has no scan key, so it cannot be labeled")
    if not isinstance(label, int) or isinstance(label, bool) or not 0 <= label <= MAX_LABEL:
        raise ConfigurationError(f"label must be an integer in [0, {MAX_LABEL}]")

    from embit import ec
    from embit.silent_payments.sp import apply_label

    return apply_label(ec.PublicKey.parse(item.spend_pk), ec.PrivateKey(item.scan_sk), label).sec()


def sp_info(recipient_id: str, label: int | None = None) -> bytes:
    """66-byte scan || spend key pair a Silent Payment output carries."""

    return recipient(recipient_id).scan_pk + labeled_spend_pk(recipient_id, label)
