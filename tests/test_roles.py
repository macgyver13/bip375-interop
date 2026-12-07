from sp_interop.roles import Role, operation_for, role_for, roles_from_operations


def test_mapping():
    assert operation_for(Role.CREATE) == "sp-create"
    assert operation_for("receive") == "scan"
    assert operation_for(Role.SPEND) == "sp-spend"
    assert operation_for(Role.FINALIZE) == "finalize"
    assert role_for("sp-resolve") is Role.RESOLVE
    assert role_for("hello") is None
    for role in Role:
        assert role_for(operation_for(role)) is role


def test_roles_from_operations():
    assert roles_from_operations(["hello", "reset", "judge", "sp-sign", "scan"]) == (
        Role.SIGN, Role.JUDGE, Role.RECEIVE,
    )
