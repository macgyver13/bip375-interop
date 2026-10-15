"""Device adapters exposed by the interoperability harness."""

from bip375_interop.adapters.base import (
    AdapterCapabilities,
    CommandPlan,
    CoordinatorAdapter,
    CommandResult,
    SignerAdapter,
    SignerIdentity,
)
from bip375_interop.adapters.bitsaga import BitSagaAdapter
from bip375_interop.adapters.btclib import BtclibAdapter, BtclibCoordinatorAdapter
from bip375_interop.adapters.caravan import CaravanAdapter, CaravanCoordinatorAdapter
from bip375_interop.adapters.coldcard import ColdcardAdapter
from bip375_interop.adapters.jade import JadeAdapter
from bip375_interop.adapters.seedsigner import SeedSignerAdapter
from bip375_interop.adapters.spdk import SpdkAdapter, SpdkCoordinatorAdapter
from bip375_interop.adapters.sparrow import SparrowCoordinatorAdapter, SparrowCoordinatorError

__all__ = [
    "AdapterCapabilities",
    "BitSagaAdapter",
    "BtclibAdapter",
    "BtclibCoordinatorAdapter",
    "CaravanAdapter",
    "CaravanCoordinatorAdapter",
    "CoordinatorAdapter",
    "ColdcardAdapter",
    "CommandPlan",
    "CommandResult",
    "JadeAdapter",
    "SeedSignerAdapter",
    "SignerAdapter",
    "SignerIdentity",
    "SpdkAdapter",
    "SpdkCoordinatorAdapter",
    "SparrowCoordinatorAdapter",
    "SparrowCoordinatorError",
]
