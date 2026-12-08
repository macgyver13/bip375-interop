"""Protocol roles and the provider operation that plays each one."""

from __future__ import annotations

from enum import Enum
from typing import Iterable


class Role(str, Enum):
    CREATE = "create"
    CONTRIBUTE = "contribute"
    RESOLVE = "resolve"
    SIGN = "sign"
    FINALIZE = "finalize"
    EXTRACT = "extract"
    JUDGE = "judge"
    RECEIVE = "receive"
    SPEND = "spend"


_OPERATIONS = {
    Role.CREATE: "sp-create",
    Role.CONTRIBUTE: "sp-contribute",
    Role.RESOLVE: "sp-resolve",
    Role.SIGN: "sp-sign",
    Role.FINALIZE: "finalize",
    Role.EXTRACT: "extract",
    Role.JUDGE: "judge",
    Role.RECEIVE: "scan",
    Role.SPEND: "sp-spend",
}
_ROLES = {operation: role for role, operation in _OPERATIONS.items()}


def operation_for(role: Role | str) -> str:
    return _OPERATIONS[Role(role)]


def role_for(operation: str) -> Role | None:
    """The role an operation plays, or None for ``hello``, ``reset`` and the like."""

    return _ROLES.get(operation)


def roles_from_operations(operations: Iterable[str]) -> tuple[Role, ...]:
    """Roles a provider plays: those whose operation its ``hello`` lists."""

    played = {role_for(operation) for operation in operations}
    return tuple(role for role in Role if role in played)
