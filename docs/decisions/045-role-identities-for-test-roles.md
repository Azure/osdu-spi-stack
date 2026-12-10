# ADR-045: Role Identities for Test Roles the Three Callers Cannot Play

## Context

Acceptance suites name their callers by role and read one token per role. The environment provides three standing test callers (ADR-032): `deploy`, `member`, and `no-access`. Most suites map onto them, with `deploy` as the privileged user and `member` as a known caller lacking the role or access a test checks.

Secret's suite cannot. It protects each secret with an access list that `deploy` builds before every test, placing `deploy` on every list. Three distinct non-`deploy` identities are required, and `member` can fill at most one slot:

- **`ADMIN`.** Must pass without being on the access list.
- **`OWNER_USER`.** Must be refused by an access list it is not on.
- **`VIEWER`.** Must be refused a write because it holds no editor role.

Entitlements keys every membership by client ID, and a managed identity's client ID exists only once Azure creates it.

## Decision

A service test role that the three standing callers cannot play gets a managed identity of its own, created and seeded by the stack. `src/spi/test_roles.py` holds the configuration: per service, each role the suite names, who plays it, the groups the stack writes, the groups it must not hold, and the roles it must differ from.

- **One identity per role, per service.** `infra/modules/identity.bicep` creates `<cluster>-<service>-<role>` for each role whose caller is `role`, with a federated credential for the `spi-test/spi-<service>-<role>` ServiceAccount. `spi token --role <service>:<ROLE>` mints its bearer the same way `--member` does. Secret defines three: `admin`, `owner`, and `viewer`.
- **Groups set at deploy or upgrade.** `spi up` writes `entitlementsRoleSeeds` as `<client id>=<group>` pairs into `spi-init-values`. The members Job adds each identity to `users`, `service.entitlements.user`, and its role's groups, and adds any groups needed by a `deploy`-played role to `deploy` (`service.secret.editor` for secret's `PRIVILEGED_USER`). The Job only adds: a group dropped from configuration stays until removed manually. Test runs never alter these memberships.
- **Roles published by `spi info --json`.** `test_roles.<service>.<ROLE>` carries the caller, the identity and its client ID (empty until provisioned), and the required, forbidden, and distinct-from rules. Each run therefore reads the rules of the stack version deployed in the environment.
- **Trust scoped to the owning service's fork.** `spi onboard` and the declared reconcile write a role identity's GitHub federated credential for its own service's fork alone, and revoke it with that fork. Another fork's lane cannot mint a secret role's token.
- **Refused by `spi users`.** `spi users` refuses the role identities and the no-access identity, matching the other seeded callers.

### Rejected alternatives

- **Rejected: grant a run's groups at start and clear them after.** Keeps no standing memberships, but adds a write, an entitlements propagation wait, and cleanup that a killed run skips. No run needs a different group set, and overlapping runs would see each other's grants.
- **Rejected: play every role with `deploy` and `member`.** Avoids extra managed identities, but `deploy` builds each test's access lists, so as `OWNER_USER` it is never refused and as `ADMIN` it passes without proving the bypass.

## Consequences

- Adding a role for a suite takes one entry in `TEST_ROLES` in a stack release; the identity, ServiceAccount, groups, and fork trust follow on the next `spi up`.
- `deploy`'s `service.secret.editor` group is visible to every fork that can mint `deploy`'s token. `deploy` already holds the root groups and `users.datalake.ops`, which can add any ID to any group. Role identities keep memberships tidy at rest rather than serving as a boundary against a fork holding `deploy`'s token.
- The members Job budgets for up to twelve role seeds; its deadline is `3240` seconds (ADR-015).
- Each role identity holds two federated credentials, the cluster's and its fork's, well under Azure's limit of twenty.
