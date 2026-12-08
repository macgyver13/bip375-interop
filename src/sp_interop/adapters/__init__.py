"""Device and coordinator adapters exposed by sp_interop."""

from __future__ import annotations

from .base import (
    AdapterCapabilities,
    CommandPlan,
    CommandResult,
    CoordinatorAdapter,
    SignerAdapter,
    SignerIdentity,
)
from .btclib import BtclibAdapter, BtclibCoordinatorAdapter
from .caravan import CaravanAdapter, CaravanCoordinatorAdapter
from .coldcard import ColdcardAdapter
from .jade import JadeAdapter
from .seedsigner import SeedSignerAdapter
from .sparrow import SparrowCoordinatorAdapter, SparrowCoordinatorError
from .spdk import SpdkAdapter, SpdkCoordinatorAdapter

__all__ = [
    "AdapterCapabilities",
    "BtclibAdapter",
    "BtclibCoordinatorAdapter",
    "CaravanAdapter",
    "CaravanCoordinatorAdapter",
    "ColdcardAdapter",
    "CommandPlan",
    "CommandResult",
    "CoordinatorAdapter",
    "JadeAdapter",
    "SeedSignerAdapter",
    "SignerAdapter",
    "SignerIdentity",
    "SparrowCoordinatorAdapter",
    "SparrowCoordinatorError",
    "SpdkAdapter",
    "SpdkCoordinatorAdapter",
]
