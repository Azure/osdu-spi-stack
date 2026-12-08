# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test roles an acceptance suite needs beyond the deploy, member, and no-access callers.

A role is named the way the service's suite names it (``ADMIN``, ``OWNER_USER``).
It is played either by the deploy identity, with groups seeded onto it, or by a
managed identity of its own that exists only for that service's role. The
stack creates those identities, seeds their groups at deploy or upgrade, and
publishes the rules through ``spi info``; runs never change the memberships.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Mapping

DEPLOY_CALLER = "deploy"
ROLE_CALLER = "role"
# Every role identity must be known to entitlements and able to list its own groups.
ROLE_BASE_GROUPS = ("users", "service.entitlements.user")
ROLE_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,62}$")
# spi-cluster-config key holding {identity name: client id} for the role identities.
ROLE_CLIENT_IDS_KEY = "TEST_ROLE_CLIENT_IDS"


@dataclass(frozen=True)
class RoleSpec:
    caller: str
    # The identity's name segment; role callers only.
    slug: str = ""
    # Groups the stack writes: a role identity's own groups, or the seed on deploy.
    groups: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    distinct_from: tuple[str, ...] = ()


TEST_ROLES: dict[str, dict[str, RoleSpec]] = {
    "secret": {
        "PRIVILEGED_USER": RoleSpec(
            DEPLOY_CALLER,
            groups=("service.secret.editor",),
            forbidden=("service.secret.admin",),
        ),
        "ADMIN": RoleSpec(ROLE_CALLER, "admin", groups=("service.secret.admin",)),
        "OWNER_USER": RoleSpec(
            ROLE_CALLER,
            "owner",
            groups=("service.secret.editor",),
            forbidden=("service.secret.admin",),
            distinct_from=("PRIVILEGED_USER",),
        ),
        "VIEWER": RoleSpec(
            ROLE_CALLER,
            "viewer",
            groups=("service.secret.viewer",),
            forbidden=("service.secret.editor", "service.secret.admin"),
        ),
    },
}


@dataclass(frozen=True)
class RoleIdentity:
    """One managed identity that plays one service's role."""

    service: str
    role: str
    name: str
    service_account: str
    groups: tuple[str, ...]


def role_identities(cluster_name: str) -> tuple[RoleIdentity, ...]:
    """Every role identity an environment holds, in a stable order."""

    return tuple(
        RoleIdentity(
            service,
            role,
            f"{cluster_name}-{service}-{spec.slug}",
            f"spi-{service}-{spec.slug}",
            ROLE_BASE_GROUPS + spec.groups,
        )
        for service, roles in sorted(TEST_ROLES.items())
        for role, spec in sorted(roles.items())
        if spec.caller == ROLE_CALLER
    )


def find_role_identity(cluster_name: str, service: str, role: str) -> RoleIdentity | None:
    return next(
        (r for r in role_identities(cluster_name) if (r.service, r.role) == (service, role)),
        None,
    )


def deploy_seed_groups() -> tuple[str, ...]:
    """Groups seeded onto the deploy identity for the roles it plays."""

    return tuple(
        sorted(
            {
                group
                for roles in TEST_ROLES.values()
                for spec in roles.values()
                if spec.caller == DEPLOY_CALLER
                for group in spec.groups
            }
        )
    )


def role_seeds(
    cluster_name: str, deploy_client_id: str, client_ids: Mapping[str, str]
) -> list[str]:
    """``<client id>=<group>`` pairs the members Job adds, skipping identities not yet created."""

    pairs = {f"{deploy_client_id}={g}" for g in deploy_seed_groups()} if deploy_client_id else set()
    for identity in role_identities(cluster_name):
        client_id = client_ids.get(identity.name, "")
        if client_id:
            pairs.update(f"{client_id}={g}" for g in identity.groups)
    return sorted(pairs)


def decode_client_ids(raw: str) -> dict[str, str]:
    """The ``TEST_ROLE_CLIENT_IDS`` value; empty when absent or unreadable."""

    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if isinstance(v, str) and v}


def encode_client_ids(client_ids: Mapping[str, str]) -> str:
    return json.dumps(dict(sorted(client_ids.items())), separators=(",", ":"))


def published_roles(
    cluster_name: str, deploy_client_id: str, client_ids: Mapping[str, str]
) -> dict[str, dict[str, dict]]:
    """``spi info``'s ``test_roles``: each service's roles, who plays them, and their rules.

    ``client_id`` is empty for an identity the environment has not created yet.
    """

    identities = {(r.service, r.role): r for r in role_identities(cluster_name)}
    published: dict[str, dict[str, dict]] = {}
    for service, roles in sorted(TEST_ROLES.items()):
        entries: dict[str, dict] = {}
        for role, spec in sorted(roles.items()):
            entry: dict = {"caller": spec.caller}
            if spec.caller == ROLE_CALLER:
                identity = identities[(service, role)]
                entry["identity"] = identity.name
                entry["client_id"] = client_ids.get(identity.name, "")
                entry["groups"] = list(identity.groups)
            else:
                entry["client_id"] = deploy_client_id
                entry["groups"] = list(spec.groups)
            entry["forbidden"] = list(spec.forbidden)
            entry["distinct_from"] = list(spec.distinct_from)
            entries[role] = entry
        published[service] = entries
    return published
