"""Warm provider pool: one started process per provider id, reused across cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from sp_interop.core.errors import InteropError

from .contract import ProviderClient, Result
from .manifest import Registry, missing_roles


class ProviderStartError(InteropError):
    """A provider is not installed, or its process did not answer ``hello``."""


class Pool:
    def __init__(self, registry: Registry, log_dir: Path | None = None) -> None:
        self.registry = registry
        self.log_dir = log_dir
        self._clients: dict[str, ProviderClient] = {}
        # Kept after a client stops so the report can still name what answered hello.
        self.capabilities: dict[str, Mapping[str, Any]] = {}
        self.implementations: dict[str, Mapping[str, Any] | None] = {}
        self.missing_roles: dict[str, tuple[str, ...]] = {}

    def get(self, provider_id: str) -> ProviderClient:
        """The provider's running client, started (again, after a crash) on demand."""

        client = self._clients.get(provider_id)
        if client is not None and client.running:
            return client
        entry = self.registry.get(provider_id)
        if not entry.installed:
            raise ProviderStartError(f"provider {provider_id} is not installed: {entry.reason}")
        argv, cwd, env = self.registry.launch_argv_env(entry.manifest)
        log = None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log = self.log_dir / f"{provider_id}.stderr.log"
        client = ProviderClient(argv, cwd, env, stderr_log=log)
        result = client.start()
        if not result.ok:
            error = result.error or {}
            raise ProviderStartError(
                f"provider {provider_id} did not start: {result.status}: {error.get('message')}")
        self._clients[provider_id] = client
        self.capabilities[provider_id] = client.capabilities
        self.implementations[provider_id] = client.implementation
        self.missing_roles[provider_id] = tuple(
            role.value for role in missing_roles(entry.manifest, client.capabilities))
        return client

    def claims(self, provider_id: str, operation: str) -> bool:
        """Whether the provider's ``hello`` lists ``operation``; False when it cannot start."""

        try:
            operations = self.get(provider_id).capabilities.get("operations", [])
        except ProviderStartError:
            return False
        return operation in operations

    def call(self, provider_id: str, operation: str, payload: Mapping[str, Any]) -> Result:
        """Like ``ProviderClient.call``; a provider that cannot start is a crashed result."""

        try:
            client = self.get(provider_id)
        except ProviderStartError as exc:
            return Result("crashed", error={"class": "start-failed", "message": str(exc)})
        return client.call(operation, payload)

    def reset(self, provider_id: str, mnemonic: str, network: str = "regtest") -> Result:
        return self.call(provider_id, "reset", {"mnemonic": mnemonic, "network": network})

    def started(self) -> tuple[str, ...]:
        """Every provider that answered hello at some point, in start order."""

        return tuple(self.capabilities)

    def close_all(self) -> None:
        clients, self._clients = self._clients, {}
        for client in clients.values():
            client.stop()
