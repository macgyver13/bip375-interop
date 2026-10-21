"""Input keys and scripts for participant seeds.

Mirrors ``bip375_interop.coordinator.prepare_manifest``: BIP84 for p2wpkh, BIP86 for
p2tr, coin type 1, account 0, external chain, index = input position in the case.
"""

from __future__ import annotations

from dataclasses import dataclass

from bip375_interop.errors import ConfigurationError
from bip375_interop.test_seeds import mnemonic_for

_PURPOSE = {"p2wpkh": 84, "p2tr-keypath": 86}
_HARDENED = 0x80000000


@dataclass(frozen=True)
class InputKey:
    pubkey: bytes                      # 33-byte compressed
    fingerprint: bytes                 # master fingerprint of the seed
    path: tuple[int, ...]


def input_key(seed_id: str, script_type: str, index: int) -> InputKey:
    from embit import bip32, bip39

    purpose = _PURPOSE.get(script_type)
    if purpose is None:
        raise ConfigurationError(f"unsupported input type {script_type!r}")
    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for(seed_id)))
    path = (purpose | _HARDENED, 1 | _HARDENED, _HARDENED, 0, index)
    pubkey = root.derive(list(path)).get_public_key().sec()
    return InputKey(pubkey, root.my_fingerprint, path)


def input_script(seed_id: str, script_type: str, index: int) -> bytes:
    from embit import ec, script

    pubkey = ec.PublicKey.parse(input_key(seed_id, script_type, index).pubkey)
    if script_type == "p2wpkh":
        return script.p2wpkh(pubkey).data
    return script.p2tr(pubkey).data
