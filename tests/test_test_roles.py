# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0.

"""The test role configuration and the seeds and facts derived from it."""

from spi import test_roles
from spi.test_roles import ROLE_NAME_RE, TEST_ROLES, role_seeds


def test_every_role_name_and_reference_is_one_a_descriptor_can_bind():
    for roles in TEST_ROLES.values():
        for name, spec in roles.items():
            assert ROLE_NAME_RE.match(name)
            assert set(spec.distinct_from) <= set(roles) - {name}
            assert not set(spec.groups) & set(spec.forbidden)


def test_seeds_cover_deploy_and_only_the_role_identities_that_exist():
    seeds = role_seeds("spi-stack-dev", "deploy-id", {"spi-stack-dev-secret-admin": "admin-id"})

    assert seeds == [
        "admin-id=service.entitlements.user",
        "admin-id=service.secret.admin",
        "admin-id=users",
        "deploy-id=service.secret.editor",
    ]
    assert role_seeds("spi-stack-dev", "", {}) == []


def test_client_ids_round_trip_and_ignore_a_corrupt_value():
    ids = {"b": "2", "a": "1"}

    assert test_roles.decode_client_ids(test_roles.encode_client_ids(ids)) == ids
    assert test_roles.decode_client_ids("not json") == {}
